"""把多路筛选结果合成一张候选表，并回答「这一条是靠什么接触的」。

**为什么单独一层**：`dock` 只回一条最佳，`score_affinity` 只回一条 pK 表。要看
「哪几个分子在两路证据里都靠前」，模型只能把两个产物目录 `read` 进来自己心算——
那正是纪律 7（要算数就用代码算）要挡的动作，而且两个产物的行序本来就不是一回事。

**分数方向写死在模块里**：`dock` 是 kcal/mol（越低越好），`score_affinity` 是 pK
（越高越好）。方向由来源的 `meta.kind` 决定，**schema 里没有让模型填方向的参数**：
同一份产物两次调用得出相反的排名，排查起来比算错还费劲。

**为什么取平均秩而不是 z-score**：两路来源时标准差没有意义（样本量 2），z-score 会把
两路之间那点分差放大成假信号。秩只依赖顺序，对量纲免疫。

**缺一路的分子不补 0**：0 比任何真实秩都靠前，补 0 等于把「只出现在一路里」的分子
直接推到第一。这里按「已有几路」取平均，再用覆盖路数打破平局——证据多的优先。

**`analyze_pose` / `pick_controls` 是这里声明 `context_argument="ledger"` 的只读工具**
（纪律 2 的例外，另一处是 `assess_structure`）。它们必须沿 handle 找到产物——坐标只在
登记表里，候选表也一样；但**一个字节都不写、不登记任何东西**，所以模型不会因此
以为手上多了一个 handle。理由写在这里，是因为「只读却挂了登记表」看着像违规。
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import math
import statistics
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core.agent.state.ledger import (
    ArtifactHandle,
    LedgerError,
    LigandSetHandle,
    ReceptorHandle,
    SessionLedger,
    expect_handle,
    fingerprint_parts,
    fingerprint_path,
    fingerprint_text,
)
from .constants import CANDIDATE_OBJECTIVES
from vsagent.core.paths import config_home
from ..tools import Tool, ToolError, ToolResult, ToolSpec
from . import (
    affinity,
    align,
    computation_quality,
    docking,
    export,
    pdbtext,
    pharmacophore,
    pose_compare,
    pose_resolver,
    products,
    screen,
)

__all__ = [
    "AlternativePosesTool",
    "AnalyzeHydrophobicTool",
    "AnalyzePoseTool",
    "AnnotateCandidatesTool",
    "CandidateRow",
    "CompareComputationsTool",
    "ContactMapTool",
    "EfficiencyProfileTool",
    "InteractionKnowledgeTool",
    "ParetoFrontTool",
    "PickControlsTool",
    "RankCandidatesTool",
    "candidates_dir",
    "computations_dir",
    "domain_tools",
    "knowledge_dir",
    "read_candidates",
]

CANDIDATES_FILE = "candidates.json"
CANDIDATES_CSV = "candidates.csv"
PARETO_FILE = "pareto.json"
PARAMS_FILE = products.PARAMS_FILE

DEFAULT_TOP = 20
MAX_TOP = 200
DEFAULT_CUTOFFS = (5.0, 20.0)
MIN_TOP = 1

TIER_HIGH = "high"
TIER_MEDIUM = "medium"
TIER_LOW = "low"
TIER_BELOW = "below_cutoff"
TIERS = (TIER_HIGH, TIER_MEDIUM, TIER_LOW, TIER_BELOW)
TIER_ORDER = {TIER_HIGH: 0, TIER_MEDIUM: 1, TIER_LOW: 2}

# 并列组的分数宽度（kcal/mol）。Vina 打分函数的标准误差约 2.5 kcal/mol，1.0 以内的
# 差别读不出活性高低；按百分位切档会把这种差别切进不同的档，看上去像有先后。
TIE_DELTA = 1.0

# artifact 的 meta.kind -> (列名, 是否越高越好)。
# 只认这里列出来的 kind：来源认不出来时不猜方向，直接拒绝——猜错方向得到的是
# 一张完全合理但顺序反了的表，没有任何迹象说明它错了。
SOURCE_KINDS: dict[str, tuple[str, bool]] = {
    "docking": ("dock", False),
    "affinity": ("affinity", True),
}

# 有阈值的门禁项：值超过上限算不通过。布尔门禁为 True 即不通过（如 pains）。
GATE_LIMITS: dict[str, float] = {"redock_rmsd": 2.0}


@dataclass
class CandidateRow:
    """候选表里的一行。`scores` / `ranks` 缺的那一路是 `None`，不是 0。"""

    id: str
    name: str
    smiles: str
    scores: dict[str, float] = field(default_factory=dict)
    ranks: dict[str, float] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)
    gates: dict[str, Any] = field(default_factory=dict)
    consensus: float = 0.0
    tier: str = TIER_LOW
    tie: str = ""
    purpose: list[str] = field(default_factory=list)
    hypothesis_refs: list[str] = field(default_factory=list)
    expected_readout: str = ""
    global_rank: int = 0
    batch_percentiles: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "smiles": self.smiles,
            "scores": {k: v for k, v in self.scores.items()},
            "ranks": {k: v for k, v in self.ranks.items()},
            "batch_percentiles": {k: v for k, v in self.batch_percentiles.items()},
            "consensus_rank": self.consensus,
            "global_rank": self.global_rank,
            "tier": self.tier,
            "tie": self.tie,
            "gates": self.gates,
            "sources": list(self.sources),
            "purpose": list(self.purpose),
            "hypothesis_refs": list(self.hypothesis_refs),
            "expected_readout": self.expected_readout,
        }


def candidates_dir() -> Path:
    """候选表的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / "candidates"


# ---------------------------------------------------------------------------
# 读来源
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _Source:
    handle: str
    kind: str
    label: str
    higher_is_better: bool
    records: tuple[dict[str, Any], ...]
    note: str = ""
    """这一路的细节，用在表头上：对接来源会写 `vina:ad4`。

    **力场必须露出来**：Vina 引擎能跑 vina / vinardo / ad4 三种力场，三者的分数
    互不可比。两份不同力场的产物并排时（今天是拒绝的，将来未必），没有这一行就
    只剩一个 `dock`，看起来像是同一个尺度。
    """


def _read_manifest(entry: Any, filename: str) -> dict[str, Any]:
    path = Path(str(entry.path)) / filename
    try:
        payload = products.read_json(path)
    except OSError as error:
        raise ToolError(f"{entry.handle} 的产物读不出来（{path}）：{error}") from error
    except Exception as error:  # JSONDecodeError
        raise ToolError(f"{entry.handle} 的 {filename} 不是合法 JSON：{error}") from error
    if not isinstance(payload, dict):
        raise ToolError(f"{entry.handle} 的 {filename} 不是一个对象")
    return payload


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _validation_gates(ledger: SessionLedger, docking_handle: str) -> dict[str, float]:
    """同一份对接产物上的重对接 RMSD，按分子 id 取出来当门禁。"""
    gates: dict[str, float] = {}
    for entry in ledger.find(kind="artifact", include_archived=True):
        meta = dict(entry.meta or {})
        if str(meta.get("kind") or "") != "validation":
            continue
        if str(meta.get("docking") or "") != docking_handle:
            continue
        for row in meta.get("results") or []:
            rmsd = _number(row.get("rmsd"))
            if rmsd is not None:
                gates[str(row.get("id") or "")] = rmsd
    return gates


BATCH_PARAM_KEYS = ("scoring", "exhaustiveness", "num_modes", "seed", "energy_range")
"""跨批次合并时要求一致的对接参数。

并发数、超时与分页只影响调度和取哪一段，不改变每个分子算出来的分数，不参与比较。
"""

COMBINE_CHOICES = ("best", "mean", "latest")
"""同一分子在多个批次里出现时，按哪一条参与综合排名。

`best` 取批内秩最好的一条，`mean` 取各批秩的平均，`latest` 取最后一批。
**不做静默平均**：用哪条必须写进产物参数。
"""


def _batch_condition(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """一次对接的可比条件：引擎、设备、CNN 模式、力场、受体、盒子与评分参数。"""
    engine = manifest.get("engine") or {}
    execution = manifest.get("execution") or {}
    scoring_block = manifest.get("scoring") or {}
    receptor = manifest.get("receptor") or {}
    box = receptor.get("box") or {}
    params = manifest.get("params") or {}
    return {
        "engine": [
            str(engine.get("name") or ""),
            str(engine.get("version") or ""),
            str(engine.get("scoring") or ""),
        ],
        "backend": str(execution.get("backend") or engine.get("name") or "vina"),
        "device": str(execution.get("device") or "cpu"),
        "cnn_scoring": str(
            scoring_block.get("cnn_scoring_mode")
            or engine.get("cnn_scoring")
            or "none"
        ),
        "receptor": str(receptor.get("fingerprint") or ""),
        "box": [box.get("center") or [], box.get("size") or []],
        "params": {key: params.get(key) for key in BATCH_PARAM_KEYS},
        "maps": bool(engine.get("maps")),
    }


def _condition_diff(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> list[str]:
    return [
        key
        for key in left
        if left.get(key) != right.get(key)
    ]


def _batch_records(manifest: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """一份对接产物里的分子与分数；同批重复 id 只留第一条。"""
    seen: set[str] = set()
    records: list[dict[str, Any]] = []
    for item in manifest.get("results") or []:
        if not isinstance(item, Mapping):
            continue
        identity = str(item.get("id") or "")
        score = _number(item.get("score"))
        if score is None or (identity and identity in seen):
            continue
        if identity:
            seen.add(identity)
        records.append(
            {
                "id": identity,
                "name": str(item.get("name") or ""),
                "smiles": str(item.get("smiles") or ""),
                "score": score,
                "gates": {},
            }
        )
    return tuple(records)


def _records_of(
    entry: Any, ledger: SessionLedger | None = None
) -> tuple[str, tuple[dict[str, Any], ...], bool, str]:
    """按 `meta.kind` 取这张表里「分子 → 分数」的那一列。

    返回 `(列名, 行, 是否越高越好, 表头补注)`。补注只对对接来源有值——Vina 引擎能跑
    三种力场，三种的分数互不可比，表头不写就会看着像同一个尺度。
    """
    kind = str((entry.meta or {}).get("kind") or "")
    if kind == "candidates":
        # 筛选通道（相似度 / 形状）写出来的也是候选表。列名与方向记在 meta 里，
        # 这里照着读——不去猜「0.87 是相似度还是形状分」。
        column = str((entry.meta or {}).get("score_column") or "")
        if not column:
            raise ToolError(
                f"{entry.handle} 是**合并后**的候选表（没有单一分数列），不能再当来源。"
                "它已经排好序了，直接看它的 rows 即可。"
            )
        higher = bool((entry.meta or {}).get("higher_is_better", True))
        payload = _read_manifest(entry, "candidates.json")
        rows = payload.get("rows") or []
        records = [
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "smiles": str(item.get("smiles") or ""),
                "score": _number((item.get("scores") or {}).get(column)),
                "gates": dict(item.get("gates") or {}),
            }
            for item in rows
        ]
        kept = tuple(item for item in records if item["score"] is not None)
        if not kept:
            raise ToolError(f"{entry.handle} 里没有一行可用的 {column} 分数。")
        return column, kept, higher, ""

    if kind not in SOURCE_KINDS:
        raise ToolError(
            f"{entry.handle} 是 {kind or '未知类型'}，没法当候选来源。"
            f"能合并的只有：{', '.join(sorted(SOURCE_KINDS))}，以及筛选通道产出的候选表。"
        )
    label, higher = SOURCE_KINDS[kind]
    note = ""

    if kind == "docking":
        manifest = _read_manifest(entry, docking.MANIFEST_FILE)
        results = manifest.get("results") or []
        engine = manifest.get("engine") or {}
        note = f"{engine.get('name') or 'vina'}:{engine.get('scoring') or 'vina'}"
        # 重对接是**协议质量**的证据，不是每个分子的分数。它按 id 挂在 gates 上，
        # 只有那条真的是共晶配体本人才会有值——其余分子这里是空的。
        gates = _validation_gates(ledger, str(entry.handle)) if ledger is not None else {}
        records = [
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "smiles": str(item.get("smiles") or ""),
                "score": _number(item.get("score")),
                "gates": (
                    {"redock_rmsd": gates[str(item.get("id") or "")]}
                    if str(item.get("id") or "") in gates
                    else {}
                ),
            }
            for item in results
        ]
    else:
        manifest = _read_manifest(entry, affinity.MANIFEST_FILE)
        results = manifest.get("results") or []
        records = [
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("id") or ""),
                "smiles": str(item.get("smiles") or ""),
                "score": _number(item.get("pk")),
                "gates": {},
            }
            for item in results
        ]

    # 分数不是有限数的行跳过：留着它只会得到一个「秩未知」的坑位。
    kept = tuple(item for item in records if item["score"] is not None)
    if not kept:
        raise ToolError(f"{entry.handle} 里没有一行可用的 {label} 分数。")
    return label, kept, higher, note if kind == "docking" else ""


# ---------------------------------------------------------------------------
# 对齐
# ---------------------------------------------------------------------------
def _molecule_key(smiles: str) -> str:
    """结构相同的两条算同一个分子。装不了 rdkit 时退回原始 SMILES 串。

    退回不是等价物（写法不同就认不出来），但比「一律对不上」强，而且只影响
    缺 id 的那部分行——正常情况下 id 是第一对齐键。
    """
    text = str(smiles).strip()
    if not text:
        return ""
    try:
        from rdkit import Chem

        mol = Chem.MolFromSmiles(text)
        if mol is not None:
            inchikey = Chem.MolToInchiKey(mol)
            if inchikey:
                return f"inchikey:{inchikey}"
    except Exception:
        pass
    return f"smiles:{text}"


def _merge(sources: Sequence[_Source]) -> tuple[list[CandidateRow], int]:
    """按「先 id、后结构键」把各路对齐成行；返回 (行, 对不上的行数)。"""
    rows: list[CandidateRow] = []
    by_id: dict[str, CandidateRow] = {}
    by_key: dict[str, CandidateRow] = {}
    unmatched = 0

    for index, source in enumerate(sources):
        for record in source.records:
            identity = record["id"]
            key = _molecule_key(record["smiles"])
            row = by_id.get(identity) if identity else None
            if row is None and key:
                row = by_key.get(key)
            if row is None:
                row = CandidateRow(id=identity, name=record["name"], smiles=record["smiles"])
                rows.append(row)
                if index > 0:
                    unmatched += 1
            if identity:
                by_id.setdefault(identity, row)
            if key:
                by_key.setdefault(key, row)
            # 同一路里同一个分子出现两次时留第一个：后出现的那条多半是重复行。
            if source.label in row.scores:
                continue
            row.scores[source.label] = float(record["score"])
            row.sources.append(source.handle)
            if record["gates"]:
                row.gates.update(record["gates"])
            if not row.name:
                row.name = record["name"]
            if not row.smiles:
                row.smiles = record["smiles"]
    return rows, unmatched


def _average_ranks(values: list[tuple[str, float]], *, higher_is_better: bool) -> dict[str, float]:
    """按分数排秩，并列取平均秩。键是行的下标（同一路里 id 可能重复）。"""
    ordered = sorted(values, key=lambda item: (-item[1] if higher_is_better else item[1]))
    ranks: dict[str, float] = {}
    position = 0
    while position < len(ordered):
        end = position
        while end + 1 < len(ordered) and ordered[end + 1][1] == ordered[position][1]:
            end += 1
        average = (position + 1 + end + 1) / 2
        for cursor in range(position, end + 1):
            ranks[ordered[cursor][0]] = average
        position = end + 1
    return ranks


def _gate_failures(gates: dict[str, Any]) -> list[str]:
    """门禁项里没过的那些。数值门禁比上限，布尔门禁为真即不通过。"""
    failed: list[str] = []
    for name, value in gates.items():
        if isinstance(value, bool):
            if value:
                failed.append(name)
            continue
        number = _number(value)
        limit = GATE_LIMITS.get(name)
        if number is not None and limit is not None and number > limit:
            failed.append(f"{name}={number:g}>{limit:g}")
    return failed


def _assign_tiers(
    rows: list[CandidateRow], cutoffs: Sequence[float], dock_label: str = ""
) -> dict[str, int]:
    """按名次分档：前 `cutoffs[0]`% 是 high，前 `cutoffs[1]`% 是 medium，其余 low。

    用**名次**而不是分数或百分位值：`rank / n * 100` 在小表上会把 top 5% 算成
    「0.25 个位置」，于是一个 20 条的表里没有任何一条能进 high。名次至少给高档留
    一个位置（`max(1, ...)`），20 条的表就是 1 个 high、3 个 medium。

    分完档再并**并列组**：同一来源（对接）里相邻、分数差 < `TIE_DELTA` 的分子并成
    一组，组内档位取最高的那一档。理由与 `TIE_DELTA` 的注释同一件事——百分位切在
    噪声里，切出来的先后没有意义。门禁没过的（`below_cutoff`）不参与取档：
    那是「这条不过关」，与名次高低是两件事。
    """
    counts = {tier: 0 for tier in TIERS}
    total = len(rows)
    if not total:
        return counts
    high_slots = max(1, math.ceil(total * cutoffs[0] / 100))
    medium_slots = max(high_slots, math.ceil(total * cutoffs[1] / 100))
    for position, row in enumerate(rows, start=1):
        failures = _gate_failures(row.gates)
        if failures:
            row.tier = TIER_BELOW
        elif position <= high_slots:
            row.tier = TIER_HIGH
        elif position <= medium_slots:
            row.tier = TIER_MEDIUM
        else:
            row.tier = TIER_LOW
    _merge_ties(rows, dock_label)
    for row in rows:
        counts[row.tier] += 1
    return counts


def _merge_ties(rows: Sequence[CandidateRow], dock_label: str) -> None:
    """把相邻、差 < `TIE_DELTA` 的分子并成并列组，组内取最高档。

    只在**有对接分数**时做：别的来源是相似度或 pK，量纲不是 kcal/mol，1.0 这个宽度
    对它们没有意义。没有对接来源时所有行的 `tie` 留空。
    """
    if not dock_label:
        return
    group: list[CandidateRow] = []
    groups: list[list[CandidateRow]] = []
    for row in rows:
        score = row.scores.get(dock_label)
        if score is None:
            if group:
                groups.append(group)
                group = []
            continue
        if group and abs(float(score) - float(group[-1].scores[dock_label])) >= TIE_DELTA:
            groups.append(group)
            group = []
        group.append(row)
    if group:
        groups.append(group)

    index = 0
    for members in groups:
        if len(members) < 2:
            continue
        index += 1
        label = f"T{index}"
        ranked = [row for row in members if row.tier != TIER_BELOW]
        best = min(ranked, key=lambda row: TIER_ORDER.get(row.tier, 9)) if ranked else None
        for row in members:
            row.tie = label
            if best is not None and row.tier != TIER_BELOW:
                row.tier = best.tier


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
def _number_argument(
    arguments: dict[str, Any], name: str, default: float, low: float, high: float
) -> float:
    value = arguments.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"参数 {name} 应当是数")
    number = float(value)
    if not math.isfinite(number):
        raise ToolError(f"参数 {name} 不是一个有限的数")
    if not low <= number <= high:
        raise ToolError(f"参数 {name} 要在 {low:g} 到 {high:g} 之间（现在是 {number:g}）")
    return number


def _int_argument(arguments: dict[str, Any], name: str, default: int, low: int, high: int) -> int:
    value = arguments.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"参数 {name} 应当是整数")
    if not low <= value <= high:
        raise ToolError(f"参数 {name} 要在 {low} 到 {high} 之间（现在是 {value}）")
    return value


def _cutoffs(arguments: dict[str, Any]) -> tuple[float, float]:
    raw = str(arguments.get("cutoffs") or "").strip()
    if not raw:
        return DEFAULT_CUTOFFS
    parts = [piece.strip() for piece in raw.replace("，", ",").split(",") if piece.strip()]
    if len(parts) != 2:
        raise ToolError("参数 cutoffs 要写成两个百分位，例如 5,20（第一个是 high 的上界）")
    try:
        high, medium = float(parts[0]), float(parts[1])
    except ValueError as error:
        raise ToolError(f"参数 cutoffs 里不是数：{raw}") from error
    if not (0 < high < medium <= 100):
        raise ToolError(
            f"cutoffs 要满足 0 < high < medium <= 100（现在是 {high:g},{medium:g}）"
        )
    return high, medium


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------
def _csv_text(
    rows: Sequence[CandidateRow], labels: Sequence[str], *, extended: bool = False
) -> str:
    buffer = io.StringIO()
    header = ["id", "name", "smiles", "consensus_rank", "tier", "tie"]
    for label in labels:
        header.extend([label, f"{label}_rank"])
        if extended:
            header.append(f"{label}_pct")
    header.append("sources")
    header.extend(["purpose", "hypothesis_refs", "expected_readout"])
    if extended:
        header.append("global_rank")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        line: list[Any] = [
            row.id, row.name, row.smiles, f"{row.consensus:g}", row.tier, row.tie
        ]
        for label in labels:
            line.append("" if label not in row.scores else f"{row.scores[label]:g}")
            line.append("" if label not in row.ranks else f"{row.ranks[label]:g}")
            if extended:
                pct = row.batch_percentiles.get(label)
                line.append("" if pct is None else f"{pct:g}")
        line.append(",".join(row.sources))
        line.extend(
            [
                ",".join(row.purpose),
                ",".join(row.hypothesis_refs),
                row.expected_readout,
            ]
        )
        if extended:
            line.append(row.global_rank)
        writer.writerow(line)
    return buffer.getvalue()


def _agreement(
    rows: Sequence[CandidateRow], labels: Sequence[str]
) -> list[dict[str, Any]]:
    """两路来源的名次一致性。只在两路都出现的分子上算。"""
    found: list[dict[str, Any]] = []
    for left in range(len(labels)):
        for right in range(left + 1, len(labels)):
            a, b = labels[left], labels[right]
            shared = [
                (float(row.ranks[a]), float(row.ranks[b]), row.id)
                for row in rows
                if a in row.ranks and b in row.ranks
            ]
            if len(shared) < 3:
                continue
            try:
                rho = statistics.correlation(
                    [item[0] for item in shared], [item[1] for item in shared]
                )
            except statistics.StatisticsError:
                rho = None
            count = len(shared)
            top_a = {item[2] for item in shared if item[0] <= min(10, count)}
            top_b = {item[2] for item in shared if item[1] <= min(10, count)}
            divergent = [
                item[2]
                for item in shared
                if (item[0] <= min(10, count) and item[1] > count / 2)
                or (item[1] <= min(10, count) and item[0] > count / 2)
            ][:5]
            found.append(
                {
                    "left": a,
                    "right": b,
                    "count": count,
                    "rho": None if rho is None else round(rho, 3),
                    "top_overlap": len(top_a & top_b),
                    "divergent": divergent,
                }
            )
    return found


def _quantile(values: Sequence[float], fraction: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _quantiles(
    rows: Sequence[CandidateRow], labels: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """每路来源的分数分位数与样本数；缺这一路的分子不计入。"""
    out: dict[str, dict[str, Any]] = {}
    for label in labels:
        values = [
            float(row.scores[label]) for row in rows if label in row.scores
        ]
        if not values:
            out[label] = {"n": 0}
            continue
        out[label] = {
            "q25": round(_quantile(values, 0.25), 4),
            "q50": round(_quantile(values, 0.5), 4),
            "q75": round(_quantile(values, 0.75), 4),
            "n": len(values),
        }
    return out


def _render(
    *,
    handle: str,
    reused: bool,
    rows: Sequence[CandidateRow],
    labels: Sequence[str],
    counts: dict[str, int],
    top: int,
    unmatched: int,
    sources: Sequence[_Source],
    target: Path,
    multibatch: bool = False,
) -> str:
    total = len(rows)
    distribution = "/".join(str(counts[tier]) for tier in TIERS)
    if reused:
        lines = [f"登记表里已有同一份候选表：{handle}（未重算）。"]
    else:
        lines = [f"候选表已生成，登记为 {handle}。"]
    lines.append(
        f"共 {total} 条，四档 {'/'.join(TIERS)} = {distribution}。"
    )
    tied: dict[str, int] = {}
    for row in rows:
        if row.tie:
            tied[row.tie] = tied.get(row.tie, 0) + 1
    if tied:
        lines.append(
            "并列组："
            + "、".join(f"{name} {count} 个" for name, count in sorted(tied.items()))
            + f"（同一来源内相邻、差 <{TIE_DELTA:g} kcal/mol，组内档位取最高）"
        )
    lines.append(
        "合并来源："
        + "、".join(
            f"{s.handle}（{s.label}" + (f"·{s.note}" if s.note else "") + "）"
            for s in sources
        )
        + "；方向："
        + "、".join(
            f"{s.label} {'越高' if s.higher_is_better else '越低'}越好" for s in sources
        )
        + "。"
    )
    if len(sources) == 1:
        lines.append("只有一路来源：这是单路分位数，不能当共识。")
    elif multibatch:
        lines.append(
            f"跨批次：{len(sources)} 批同条件对接；同一分子在多批里出现时按产物参数里的"
            "combine 策略参与综合排名，分位数只表示批内位置。"
        )
    else:
        lines.append(
            "秩：每路先转秩再取平均；缺一路的不补 0，按已有几路取平均，"
            "平局时覆盖路数多的在前。"
        )
        for item in _agreement(rows, [source.label for source in sources]):
            rho = "算不出（名次没有变化）" if item["rho"] is None else f"{item['rho']:+.2f}"
            line = (
                f"两路一致性：{item['left']} × {item['right']}，"
                f"ρ {rho}（{item['count']} 个共有分子），"
                f"前 10 重合 {item['top_overlap']} 个。"
            )
            if item["divergent"]:
                line += f" 背离：{'、'.join(item['divergent'])}。"
            lines.append(line)

    header = f"{'#':>3}  {'分子':<14}{'名称':<14}"
    for label in labels:
        header += f"{label:>10}{'秩':>6}"
    if multibatch:
        for label in labels:
            header += f"{label + '%':>8}"
    header += f"{'综合秩':>7}  档位"
    lines.append(header)
    for index, row in enumerate(rows[:top], start=1):
        line = f"{index:>3}  {row.id[:14]:<14}{row.name[:14]:<14}"
        for label in labels:
            score = row.scores.get(label)
            rank = row.ranks.get(label)
            line += f"{'—' if score is None else f'{score:.2f}':>10}"
            line += f"{'—' if rank is None else f'{rank:g}':>6}"
        if multibatch:
            for label in labels:
                pct = row.batch_percentiles.get(label)
                line += f"{'—' if pct is None else f'{pct:.0f}%':>8}"
        line += f"{row.global_rank or index:>7}  {row.tier}"
        if row.tie:
            line += f" 并列{row.tie}"
        failures = _gate_failures(row.gates)
        if failures:
            line += f"（门禁未过：{', '.join(failures)}）"
        lines.append(line)
    if total > top:
        lines.append(f"只列前 {top} 条，其余 {total - top} 条见 {CANDIDATES_CSV}。")

    if unmatched:
        lines.append(
            f"对齐：{unmatched} 行在后续来源里没对上（缺 id 或结构不同），按独立行保留。"
        )
    lines.append(f"产物目录：{target}")
    if rows:
        best = rows[0]
        source_handle = sources[0].handle
        lines.append(
            f"下一步：pose(action=contacts, docking={source_handle}, molecule={best.id}) "
            "看这一条是靠哪些残基接触的。"
            if sources[0].kind == "docking"
            else "下一步：用 write_run 把结果落进运行目录，或再并入一路来源重排。"
        )
    return "\n".join(lines)


def read_candidates(path: Path) -> dict[str, Any]:
    """读回一份候选表（`analyze_pose` 与后续工具用它找分子）。"""
    payload = products.read_json(Path(path) / CANDIDATES_FILE)
    if not isinstance(payload, dict):
        raise ToolError(f"{path} 的 {CANDIDATES_FILE} 不是一个对象")
    return payload


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class RankCandidatesTool(Tool):
    """把多路分数合成一张按共识排名的候选表。"""

    spec = ToolSpec(
        name="rank_candidates",
        description=(
            "这批分子按多路分数合起来该怎么排，前几名里哪几个是对照？\n"
            "输入：sources 必填，填产物 handle，逗号分隔；多份同条件的对接产物可以合并成"
            "多批次，条件不同会被拒绝；combine 选同一分子按哪批参与综合排名。"
            "with_controls=true 时再从生成的表里挑对照，可带 pocket 与 hypothesis。\n"
            "输出：一张候选表（原始分数、批内秩、批内分位、综合秩、分档、并列组），"
            "登记成 artifact；with_controls=true 时后面附三类对照与各自的理由。\n"
            "边界：只合并、不重算，某一路缺这个分子时该列留空；分位数只表示批内位置，"
            "不是绝对结合能力；平均秩没有物理单位，1 kcal/mol 以内分不出高低。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "sources": {
                    "type": "string",
                    "description": "产物 handle，逗号分隔，例如 artifact#4,artifact#5",
                },
                "cutoffs": {
                    "type": "string",
                    "description": (
                        f"两个百分位，默认 {DEFAULT_CUTOFFS[0]:g},{DEFAULT_CUTOFFS[1]:g}；"
                        "第一个是 high 的上界，第二个是 medium 的上界"
                    ),
                },
                "top": {
                    "type": "integer",
                    "description": f"返回里列几行，默认 {DEFAULT_TOP}，上限 {MAX_TOP}",
                },
                "with_controls": {
                    "type": "boolean",
                    "description": "true 时在生成的候选表里挑正向、阴性、背离三类对照",
                },
                "pocket": {
                    "type": "string",
                    "description": "with_controls 时用：这批对照对应哪处口袋；可选",
                },
                "hypothesis": {
                    "type": "string",
                    "description": "with_controls 时用：这批对照检验哪条假设，如 hyp#1；可选",
                },
                "limit": {
                    "type": "integer",
                    "description": "with_controls 时每类最多挑几个（默认 1，最多 3）",
                },
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
                "combine": {
                    "type": "string",
                    "enum": ["best", "mean", "latest"],
                    "description": (
                        "多批同一分子按哪条参与综合排名：best 取最好批内秩，"
                        "mean 取各批平均，latest 取最后一批；默认 best"
                    ),
                },
            },
            "required": ["sources"],
            "additionalProperties": False,
        },
    )
    primary_argument = "sources"
    context_argument = "ledger"
    # 挑对照时若给了 hypothesis，要按编号在任务状态里找那一条；其余时候用不到。
    task_argument = "state"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        result = await asyncio.to_thread(self._rank, arguments)
        if not arguments.get("with_controls") or result.failed:
            return result
        handle = str(result.meta.get("handle") or "")
        if not handle:
            return result
        controls = await PickControlsTool().run(
            {**arguments, "source": handle}
        )
        if controls.failed:
            return ToolResult(
                output=f"{result.output}\n\n对照没有挑出来：{controls.output}",
                meta=result.meta,
            )
        return ToolResult(
            output=f"{result.output}\n\n{controls.output}",
            meta={**result.meta, "controls": controls.meta},
        )

    def _rank(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：rank_candidates 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        raw = str(arguments.get("sources") or "").strip()
        if not raw:
            return ToolResult(
                output="缺少参数 sources。先 registry 看清有哪些打分产物。",
                failed=True,
            )
        tokens = [piece.strip() for piece in raw.replace("，", ",").split(",") if piece.strip()]
        if not tokens:
            return ToolResult(output=f"参数 sources 里没有 handle：{raw}", failed=True)
        if len(set(tokens)) != len(tokens):
            return ToolResult(
                output=f"参数 sources 里有重复的 handle：{raw}（同一路算两次会把它的权重翻倍）",
                failed=True,
            )

        entries: list[Any] = []
        for token in tokens:
            try:
                entry = ledger.get(token)
                expect_handle(entry, ArtifactHandle, "artifact")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            entries.append(entry)

        try:
            top = _int_argument(arguments, "top", DEFAULT_TOP, MIN_TOP, MAX_TOP)
            cutoffs = _cutoffs(arguments)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        combine = str(arguments.get("combine") or "best").strip().lower()
        if combine not in COMBINE_CHOICES:
            return ToolResult(
                output=(
                    f"combine 只认 {'/'.join(COMBINE_CHOICES)}："
                    "同一分子在多批里出现时，按哪一条参与综合排名。"
                ),
                failed=True,
            )

        multibatch = len(entries) > 1 and all(
            str((entry.meta or {}).get("kind") or "") == "docking" for entry in entries
        )
        signatures: list[dict[str, Any]] = []
        sources: list[_Source] = []
        if multibatch:
            manifests: list[dict[str, Any]] = []
            for entry in entries:
                try:
                    manifests.append(_read_manifest(entry, docking.MANIFEST_FILE))
                except ToolError as error:
                    return ToolResult(output=str(error), failed=True)
            signatures = [_batch_condition(manifest) for manifest in manifests]
            base = signatures[0]
            differences = {
                str(entry.handle): _condition_diff(base, signature)
                for entry, signature in zip(entries, signatures)
                if _condition_diff(base, signature)
            }
            if differences:
                detail = "；".join(
                    f"{handle} 与 {entries[0].handle} 在 {'、'.join(keys)} 上不同"
                    for handle, keys in differences.items()
                )
                return ToolResult(
                    output=(
                        f"这些对接产物的条件不一致，不能合成一张表：{detail}。"
                        "先按批次各自 rank_candidates，再分层看；"
                        "条件一致（同引擎、同力场、同受体、同盒子、同评分参数）才能合并。"
                    ),
                    failed=True,
                )
            for index, (entry, manifest) in enumerate(zip(entries, manifests), start=1):
                engine = manifest.get("engine") or {}
                sources.append(
                    _Source(
                        handle=str(entry.handle),
                        kind="docking",
                        label=f"dock#{index}",
                        higher_is_better=False,
                        records=_batch_records(manifest),
                        note=f"{engine.get('name') or 'vina'}:{engine.get('scoring') or 'vina'}",
                    )
                )
            if not any(source.records for source in sources):
                return ToolResult(
                    output="这些对接产物里没有一行可用的分数。", failed=True
                )
        else:
            for entry in entries:
                kind = str((entry.meta or {}).get("kind") or "")
                try:
                    label, records, higher, note = _records_of(entry, ledger)
                except ToolError as error:
                    return ToolResult(output=str(error), failed=True)
                if any(source.label == label for source in sources):
                    return ToolResult(
                        output=(
                            f"两路来源都是 {label}（{entry.handle}），合起来没有意义："
                            "同一列会出现两个值，秩也会被算两遍。换一路不同类型的产物。"
                        ),
                        failed=True,
                    )
                sources.append(
                    _Source(
                        handle=str(entry.handle),
                        kind=kind,
                        label=label,
                        higher_is_better=higher,
                        records=records,
                        note=note,
                    )
                )

        params = {
            "sources": [
                {"handle": source.handle, "label": source.label, "engine": source.note}
                for source in sources
            ],
            "cutoffs": [cutoffs[0], cutoffs[1]],
            "top": top,
            **({"combine": combine} if multibatch else {}),
        }
        stem = str(arguments.get("name") or "candidates")
        try:
            target, reused = products.content_dir(
                candidates_dir(), stem, params, (CANDIDATES_FILE, CANDIDATES_CSV, PARAMS_FILE)
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)

        if reused:
            try:
                payload = read_candidates(target)
            except (ToolError, OSError):
                payload = {}
            existing = ledger.find(
                kind="artifact", fingerprint=fingerprint_path(target), include_archived=True
            )
            for candidate in existing:
                if str((candidate.meta or {}).get("kind") or "") == "candidates":
                    rows = _rows_from_payload(payload)
                    counts = {tier: int((payload.get("counts") or {}).get(tier, 0)) for tier in TIERS}
                    return ToolResult(
                        output=_render(
                            handle=str(candidate.handle),
                            reused=True,
                            rows=rows,
                            labels=[source.label for source in sources],
                            counts=counts,
                            top=top,
                            unmatched=int(payload.get("alignment_warnings") or 0),
                            sources=sources,
                            target=target,
                            multibatch=bool(payload.get("multibatch")),
                        ),
                        meta={
                            "handle": str(candidate.handle),
                            "kind": "candidates",
                            "count": len(rows),
                            "counts": counts,
                            "reused": True,
                        },
                    )

        rows, unmatched = _merge(sources)
        if not rows:
            return ToolResult(output="两路来源里没有任何一行能合并成候选表。", failed=True)

        for source in sources:
            values = [(str(index), row.scores[source.label]) for index, row in enumerate(rows)
                      if source.label in row.scores]
            ranks = _average_ranks(values, higher_is_better=source.higher_is_better)
            for index, row in enumerate(rows):
                if str(index) in ranks:
                    row.ranks[source.label] = ranks[str(index)]

        for row in rows:
            available = [
                (label, row.ranks[label]) for label in row.ranks
            ]
            if not available:
                continue
            if multibatch and combine == "best":
                row.consensus = round(min(rank for _label, rank in available), 3)
            elif multibatch and combine == "latest":
                row.consensus = round(available[-1][1], 3)
            else:
                row.consensus = round(
                    sum(rank for _label, rank in available) / len(available), 3
                )
        rows.sort(key=lambda row: (row.consensus, -len(row.ranks), row.id))
        for position, row in enumerate(rows, start=1):
            row.global_rank = position
        # 分位数按批内名次算：同一个批里有多少条，这一条排在前面百分之几。
        for source in sources:
            members = sum(1 for row in rows if source.label in row.ranks)
            if not members:
                continue
            for row in rows:
                rank = row.ranks.get(source.label)
                if rank is not None:
                    row.batch_percentiles[source.label] = round(rank / members * 100, 2)
        dock_label = (
            sources[0].label
            if multibatch
            else next((source.label for source in sources if source.kind == "docking"), "")
        )
        counts = _assign_tiers(rows, cutoffs, dock_label)

        payload = {
            "kind": "candidates",
            "sources": [source.handle for source in sources],
            "directions": {
                source.label: ("max" if source.higher_is_better else "min")
                for source in sources
            },
            "tier_method": "percentile+tie",
            "tie_delta": TIE_DELTA,
            "cutoffs": [cutoffs[0], cutoffs[1]],
            **({"multibatch": True, "combine": combine} if multibatch else {}),
            "counts": counts,
            "summary": {
                "total": len(rows),
                "analyzed": len(rows),
                "excluded": int(counts.get(TIER_BELOW, 0)),
                "sources": len(sources),
            },
            "quantiles": _quantiles(rows, [source.label for source in sources]),
            "alignment_warnings": unmatched,
            "agreement": _agreement(rows, [source.label for source in sources]),
            "rows": [row.as_dict() for row in rows],
        }
        try:
            products.write_json_atomic(target / CANDIDATES_FILE, payload)
            products.write_text_atomic(
                target / CANDIDATES_CSV,
                _csv_text(rows, [source.label for source in sources], extended=multibatch),
            )
            # 最后写：缺它说明上一次写在中间崩了，不能当完整产物复用。
            products.write_json_atomic(target / PARAMS_FILE, params)
        except OSError as error:
            return ToolResult(output=f"写候选表失败：{error}", failed=True)

        fingerprint = fingerprint_path(target)
        existing = ledger.find(kind="artifact", fingerprint=fingerprint, include_archived=True)
        handle = ""
        for candidate in existing:
            if str((candidate.meta or {}).get("kind") or "") == "candidates":
                handle = str(candidate.handle)
                break
        if not handle:
            entry = ledger.add(
                "artifact",
                path=target,
                summary=f"候选表 · {len(rows)} 条 · high {counts[TIER_HIGH]}",
                fingerprint=fingerprint,
                parents=[entry.handle for entry in entries],
                meta={
                    "kind": "candidates",
                    "stage": "candidates",
                    "tool": "rank_candidates",
                    "sources": [source.handle for source in sources],
                    "tier_method": "percentile+tie",
                    "tie_delta": TIE_DELTA,
                    "counts": counts,
                    "alignment_warnings": unmatched,
                    "params": params,
                    "file": CANDIDATES_FILE,
                    "csv": CANDIDATES_CSV,
                },
            )
            handle = str(entry.handle)

        return ToolResult(
            output=_render(
                handle=handle,
                reused=False,
                rows=rows,
                labels=[source.label for source in sources],
                counts=counts,
                top=top,
                unmatched=unmatched,
                sources=sources,
                target=target,
                multibatch=multibatch,
            ),
            meta={
                "handle": handle,
                "kind": "candidates",
                "count": len(rows),
                "counts": counts,
                "reused": False,
            },
        )


def _rows_from_payload(payload: dict[str, Any]) -> list[CandidateRow]:
    rows: list[CandidateRow] = []
    for item in payload.get("rows") or []:
        if not isinstance(item, dict):
            continue
        rows.append(
            CandidateRow(
                id=str(item.get("id") or ""),
                name=str(item.get("name") or ""),
                smiles=str(item.get("smiles") or ""),
                scores={k: float(v) for k, v in (item.get("scores") or {}).items()},
                ranks={k: float(v) for k, v in (item.get("ranks") or {}).items()},
                batch_percentiles={
                    k: float(v)
                    for k, v in (item.get("batch_percentiles") or {}).items()
                },
                global_rank=int(item.get("global_rank") or 0),
                sources=[str(v) for v in (item.get("sources") or [])],
                gates=dict(item.get("gates") or {}),
                consensus=float(item.get("consensus_rank") or 0.0),
                tier=str(item.get("tier") or TIER_LOW),
                tie=str(item.get("tie") or ""),
                purpose=[str(v) for v in (item.get("purpose") or [])],
                hypothesis_refs=[str(v) for v in (item.get("hypothesis_refs") or [])],
                expected_readout=str(item.get("expected_readout") or ""),
            )
        )
    return rows


ANNOTATION_FIELDS = {"purpose", "hypothesis_refs", "expected_readout"}


def _purpose_list(value: Any, label: str) -> tuple[list[str], str]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        return [], f"{label} 应当是字符串数组"
    out: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            return [], f"{label} 里每一项都要是非空字符串"
        name = item.strip()
        if name not in CANDIDATE_OBJECTIVES:
            return [], (
                f"{label} 里有不认识的用途：{name}；"
                f"可用：{'、'.join(CANDIDATE_OBJECTIVES)}"
            )
        if name not in out:
            out.append(name)
    return out, ""


def _read_candidates_entry(
    ledger: SessionLedger, handle: str
) -> tuple[Any, dict[str, Any]]:
    entry = ledger.get(handle)
    expect_handle(entry, ArtifactHandle, "artifact")
    if str((entry.meta or {}).get("kind") or "") != "candidates":
        raise ToolError(
            f"{handle} 是 {(entry.meta or {}).get('kind') or '未知类型'}，"
            "这个工具只处理候选表（kind=candidates）"
        )
    return entry, _read_manifest(entry, CANDIDATES_FILE)


class AnnotateCandidatesTool(Tool):
    """给候选表里的分子标注用途；机制探针必须带假设与预期读出。"""

    spec = ToolSpec(
        name="annotate_candidates",
        description=(
            "候选表里的分子各自是什么用途？\n"
            "输入：source 是候选表 handle；annotations 是 {分子 id: {purpose, "
            "hypothesis_refs, expected_readout}}；purpose 取 hit_discovery、"
            "mechanism_probe、negative_control、reference。\n"
            "输出：一份新的候选表 artifact，原有分数、排名与分档不变，只多用途字段。\n"
            "边界：mechanism_probe 必须给 hypothesis_refs 与 expected_readout；"
            "没有假设的分子不要标成探针；同一分子可以有多用途。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "候选表 handle，例如 artifact#7",
                },
                "annotations": {
                    "type": "object",
                    "description": "键是候选表里的分子 id，值是该分子的用途标注",
                    "additionalProperties": {
                        "type": "object",
                        "properties": {
                            "purpose": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "enum": list(CANDIDATE_OBJECTIVES),
                                },
                            },
                            "hypothesis_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "expected_readout": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                },
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
            },
            "required": ["source", "annotations"],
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
                output="内核装配问题：annotate_candidates 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        source = str(arguments.get("source") or "").strip()
        if not source:
            return ToolResult(output="缺少参数 source。先 registry 看清候选表 handle。", failed=True)
        raw = arguments.get("annotations")
        if not isinstance(raw, dict) or not raw:
            return ToolResult(output="参数 annotations 要是非空对象，键为分子 id。", failed=True)
        try:
            entry, payload = _read_candidates_entry(ledger, source)
        except (ToolError, LedgerError) as error:
            return ToolResult(output=str(error), failed=True)

        rows = _rows_from_payload(payload)
        if not rows:
            return ToolResult(output=f"{source} 里没有候选行。", failed=True)
        by_id = {row.id: row for row in rows}
        unknown = sorted(set(raw) - set(by_id))
        if unknown:
            return ToolResult(
                output=f"这些 id 不在 {source} 里：{'、'.join(unknown)}；可用：{'、'.join(by_id)}",
                failed=True,
            )

        cleaned: dict[str, dict[str, Any]] = {}
        for molecule, item in raw.items():
            if not isinstance(item, dict):
                return ToolResult(output=f"{molecule} 的标注应当是对象。", failed=True)
            extra = sorted(set(item) - ANNOTATION_FIELDS)
            if extra:
                return ToolResult(
                    output=(
                        f"{molecule} 的标注里有不认识的字段：{'、'.join(extra)}；"
                        f"可用：{'、'.join(sorted(ANNOTATION_FIELDS))}"
                    ),
                    failed=True,
                )
            if not item:
                return ToolResult(output=f"{molecule} 的标注是空的。", failed=True)
            purpose, problem = _purpose_list(item.get("purpose", []), f"{molecule}.purpose")
            if problem:
                return ToolResult(output=problem, failed=True)
            refs_raw = item.get("hypothesis_refs", [])
            if not isinstance(refs_raw, list) or any(
                not isinstance(v, str) or not v.strip() for v in refs_raw
            ):
                return ToolResult(
                    output=f"{molecule}.hypothesis_refs 应当是非空字符串数组。",
                    failed=True,
                )
            refs = [v.strip() for v in refs_raw]
            readout = str(item.get("expected_readout") or "").strip()
            if "mechanism_probe" in purpose and (not refs or not readout):
                return ToolResult(
                    output=(
                        f"{molecule} 标了 mechanism_probe，但缺少 "
                        "hypothesis_refs 或 expected_readout；没有假设就把它标成 "
                        "hit_discovery 或先建假设。"
                    ),
                    failed=True,
                )
            cleaned[molecule] = {
                "purpose": purpose,
                "hypothesis_refs": refs,
                "expected_readout": readout,
            }

        for molecule, item in cleaned.items():
            row = by_id[molecule]
            row.purpose = item["purpose"]
            row.hypothesis_refs = item["hypothesis_refs"]
            row.expected_readout = item["expected_readout"]

        lens: list[str] = []
        for row in rows:
            for label in row.scores:
                if label not in lens:
                    lens.append(label)
        params = {
            "source": source,
            "annotations": {
                molecule: cleaned[molecule] for molecule in sorted(cleaned)
            },
        }
        stem = str(arguments.get("name") or f"{entry.path.name if entry.path else 'candidates'}-purposes")
        try:
            target, reused = products.content_dir(
                candidates_dir(), stem, params, (CANDIDATES_FILE, CANDIDATES_CSV, PARAMS_FILE)
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)

        purpose_counts: dict[str, int] = {name: 0 for name in CANDIDATE_OBJECTIVES}
        for row in rows:
            for name in row.purpose:
                purpose_counts[name] += 1
        if not reused:
            payload = {
                **payload,
                "rows": [row.as_dict() for row in rows],
                "purpose_counts": purpose_counts,
                "annotated_from": source,
            }
            try:
                products.write_json_atomic(target / CANDIDATES_FILE, payload)
                products.write_text_atomic(target / CANDIDATES_CSV, _csv_text(rows, lens))
                products.write_json_atomic(target / PARAMS_FILE, params)
            except OSError as error:
                return ToolResult(output=f"写候选表失败：{error}", failed=True)

        fingerprint = fingerprint_path(target)
        existing = ledger.find(kind="artifact", fingerprint=fingerprint, include_archived=True)
        handle = ""
        for candidate in existing:
            if str((candidate.meta or {}).get("kind") or "") == "candidates":
                handle = str(candidate.handle)
                break
        if not handle:
            new_entry = ledger.add(
                "artifact",
                path=target,
                summary=f"候选表 · {len(rows)} 条 · 已标用途",
                fingerprint=fingerprint,
                parents=[source],
                meta={
                    "kind": "candidates",
                    "stage": "candidates",
                    "tool": "annotate_candidates",
                    "sources": [source],
                    "purpose_counts": purpose_counts,
                    "annotated_from": source,
                    "file": CANDIDATES_FILE,
                    "csv": CANDIDATES_CSV,
                },
            )
            handle = str(new_entry.handle)

        lines = [f"候选表已标注用途，登记为 {handle}。"]
        lines.append(
            "用途计数："
            + "、".join(f"{name} {count}" for name, count in purpose_counts.items())
            + "（同一分子可有多用途）。"
        )
        shown = [row for row in rows if row.purpose][:10]
        for row in shown:
            text = f"{row.id}（{row.name or '未命名'}）：{'、'.join(row.purpose)}"
            if row.expected_readout:
                text += f"；预期读出：{row.expected_readout}"
            lines.append(text)
        if len(shown) < len([row for row in rows if row.purpose]):
            lines.append("其余已标注分子见 candidates.json。")
        lines.append("用途标注不改变分数、排名与分档，也不等于实验优先级。")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": handle,
                "kind": "candidates",
                "count": len(rows),
                "purpose_counts": purpose_counts,
                "reused": reused,
            },
        )


def _directions_from_payload(
    ledger: SessionLedger, payload: dict[str, Any]
) -> dict[str, str]:
    recorded = payload.get("directions")
    found: dict[str, str] = {}
    if isinstance(recorded, dict):
        for label, value in recorded.items():
            text = str(value or "").lower()
            if text in ("min", "max"):
                found[str(label)] = text
    for handle in payload.get("sources") or []:
        if not isinstance(handle, str) or not handle:
            continue
        try:
            entry = ledger.get(handle)
            label, _records, higher, _note = _records_of(entry, ledger)
        except Exception:
            continue
        found.setdefault(label, "max" if higher else "min")
    return found


def _parse_directions(raw: Any) -> tuple[dict[str, str], str]:
    text = str(raw or "").strip()
    if not text:
        return {}, ""
    out: dict[str, str] = {}
    for piece in text.replace("，", ",").split(","):
        token = piece.strip()
        if not token:
            continue
        label, _, direction = token.partition(":")
        name = label.strip()
        value = direction.strip().lower()
        if not name or value not in ("min", "max"):
            return {}, f"objectives 要写成 列名:min 或 列名:max，现在是：{token}"
        out[name] = value
    return out, ""


class ParetoFrontTool(Tool):
    """按多个目标找非支配候选，不决定权重与最终名单。"""

    spec = ToolSpec(
        name="pareto_front",
        description=(
            "按多个评价目标哪些候选没有被别的候选全面超过？\n"
            "输入：source 是候选表 handle；objectives 可选，写成 dock:min,affinity:max；"
            "不写时按各来源的方向判断。\n"
            "输出：非支配集合、被谁支配与因缺值跳过的分子，登记成 artifact。\n"
            "边界：只做非支配筛选，不合成单一排名，也不代替可获得性、合成难度与实验成本判断；"
            "缺目标的分子不补 0，单独列出。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "候选表 handle"},
                "objectives": {
                    "type": "string",
                    "description": "可选，例如 dock:min,affinity:max；不写按来源方向",
                },
                "top": {
                    "type": "integer",
                    "description": f"输出里列几条被支配关系，默认 {DEFAULT_TOP}",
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
                output="内核装配问题：pareto_front 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        source = str(arguments.get("source") or "").strip()
        if not source:
            return ToolResult(output="缺少参数 source。先 registry 看清候选表 handle。", failed=True)
        try:
            entry, payload = _read_candidates_entry(ledger, source)
        except (ToolError, LedgerError) as error:
            return ToolResult(output=str(error), failed=True)
        rows = _rows_from_payload(payload)
        if not rows:
            return ToolResult(output=f"{source} 里没有候选行。", failed=True)

        directions = _directions_from_payload(ledger, payload)
        override, problem = _parse_directions(arguments.get("objectives"))
        if problem:
            return ToolResult(output=problem, failed=True)
        directions.update(override)
        available = set()
        for row in rows:
            available.update(row.scores)
        objectives = [label for label in directions if label in available]
        if not objectives:
            return ToolResult(
                output=(
                    "算不出多目标支配关系：表里的分数列是 "
                    f"{'、'.join(sorted(available)) or '空'}，没有可用的方向。"
                    "用 objectives 写成 列名:min,列名:max 再调用。"
                ),
                failed=True,
            )
        missing_direction = sorted(available - set(directions))
        if missing_direction:
            return ToolResult(
                output=(
                    f"这些分数列没有方向：{'、'.join(missing_direction)}。"
                    "在 objectives 里补上 列名:min 或 列名:max。"
                ),
                failed=True,
            )
        if len(objectives) < 2:
            return ToolResult(
                output="Pareto 至少要有两个目标；单个目标直接排序就够，不需要支配关系。",
                failed=True,
            )

        indexed: list[tuple[CandidateRow, dict[str, float]]] = []
        skipped: list[str] = []
        for row in rows:
            if any(label not in row.scores for label in objectives):
                skipped.append(row.id)
                continue
            values = {
                label: (
                    row.scores[label]
                    if directions[label] == "max"
                    else -row.scores[label]
                )
                for label in objectives
            }
            indexed.append((row, values))

        front: list[str] = []
        dominated: list[dict[str, Any]] = []
        for row, values in indexed:
            dominators: list[str] = []
            for other, other_values in indexed:
                if other is row:
                    continue
                if all(other_values[label] >= values[label] for label in objectives) and any(
                    other_values[label] > values[label] for label in objectives
                ):
                    dominators.append(other.id)
            if dominators:
                dominated.append({"id": row.id, "dominated_by": dominators[:5]})
            else:
                front.append(row.id)

        top = _int_argument(arguments, "top", DEFAULT_TOP, MIN_TOP, MAX_TOP)
        params = {
            "source": source,
            "objectives": {label: directions[label] for label in objectives},
            "top": top,
        }
        stem = str(arguments.get("name") or f"{entry.path.name if entry.path else 'candidates'}-pareto")
        try:
            target, reused = products.content_dir(
                candidates_dir(), stem, params, (PARETO_FILE, PARAMS_FILE)
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)
        report = {
            "kind": "pareto_front",
            "source": source,
            "objectives": [
                {"label": label, "direction": directions[label]} for label in objectives
            ],
            "front": front,
            "front_count": len(front),
            "evaluated": len(indexed),
            "skipped": skipped,
            "dominated": dominated,
        }
        if not reused:
            try:
                products.write_json_atomic(target / PARETO_FILE, report)
                products.write_json_atomic(target / PARAMS_FILE, params)
            except OSError as error:
                return ToolResult(output=f"写 Pareto 结果失败：{error}", failed=True)
        fingerprint = fingerprint_path(target)
        existing = ledger.find(kind="artifact", fingerprint=fingerprint, include_archived=True)
        handle = ""
        for candidate in existing:
            if str((candidate.meta or {}).get("kind") or "") == "pareto_front":
                handle = str(candidate.handle)
                break
        if not handle:
            new_entry = ledger.add(
                "artifact",
                path=target,
                summary=f"Pareto 非支配集 · {len(front)} / {len(indexed)} 条",
                fingerprint=fingerprint,
                parents=[source],
                meta={
                    "kind": "pareto_front",
                    "stage": "analysis",
                    "tool": "pareto_front",
                    "source": source,
                    "objectives": params["objectives"],
                    "front_count": len(front),
                    "skipped": skipped,
                    "file": PARETO_FILE,
                },
            )
            handle = str(new_entry.handle)

        lines = [f"Pareto 非支配集已生成，登记为 {handle}。"]
        lines.append(
            "目标："
            + "、".join(f"{label} {'越低越好' if directions[label] == 'min' else '越高越好'}"
                       for label in objectives)
            + f"；参与 {len(indexed)} 条，非支配 {len(front)} 条。"
        )
        lines.append("非支配：" + ("、".join(front) if front else "没有"))
        for item in dominated[:top]:
            lines.append(f"被支配：{item['id']} ← {'、'.join(item['dominated_by'])}")
        if len(dominated) > top:
            lines.append(f"其余 {len(dominated) - top} 条被支配关系见 {PARETO_FILE}。")
        if skipped:
            lines.append(
                f"缺目标值跳过 {len(skipped)} 条：{'、'.join(skipped[:10])}"
                + ("…" if len(skipped) > 10 else "")
                + "；缺值没有补 0。"
            )
        lines.append("非支配只说明没有被全面超过，不等于最终实验名单或优先级。")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": handle,
                "kind": "pareto_front",
                "front": front,
                "front_count": len(front),
                "skipped": skipped,
                "reused": reused,
            },
        )


# ---------------------------------------------------------------------------
# 位姿分析：接触残基、氢键、冲突
# ---------------------------------------------------------------------------
CONTACT_CUTOFF = 4.0
MIN_CONTACT_CUTOFF = 2.5
MAX_CONTACT_CUTOFF = 6.0
HBOND_DISTANCE = 3.5
HBOND_ANGLE = 120.0
CLASH_DISTANCE = 2.0
MAX_CONTACT_ROWS = 30
MAX_HBOND_ROWS = 10
MAX_IDS_SHOWN = 20
MAX_FINGERPRINT_ROWS = 8
POLAR = frozenset({"N", "O", "S"})


@dataclass(frozen=True)
class _Contact:
    label: str
    resname: str
    distance: float
    atoms: int


def _distance(left: Sequence[float], right: Sequence[float]) -> float:
    return math.dist(tuple(left), tuple(right))


def _contacts(
    receptor: Sequence[pdbtext.AtomRecord],
    ligand: Sequence[pdbtext.AtomRecord],
    cutoff: float,
) -> list[_Contact]:
    """每个残基取「最短距离 + 进入 cutoff 的原子数」。"""
    buckets: dict[str, list[pdbtext.AtomRecord]] = {}
    for atom in receptor:
        if atom.is_hetero or not pdbtext.is_heavy(atom):
            continue
        buckets.setdefault(atom.label, []).append(atom)

    found: list[_Contact] = []
    for label, atoms in buckets.items():
        best = math.inf
        count = 0
        for atom in atoms:
            nearest = min(_distance(atom.coord, other.coord) for other in ligand)
            if nearest <= cutoff:
                count += 1
                best = min(best, nearest)
        if count:
            found.append(_Contact(label, atoms[0].resname, best, count))
    found.sort(key=lambda item: (item.distance, item.label))
    return found


def _clashes(
    receptor: Sequence[pdbtext.AtomRecord],
    ligand: Sequence[pdbtext.AtomRecord],
) -> list[tuple[str, str, str, float]]:
    """`(残基, 受体原子, 配体原子, 距离)`——两个原子名都要，否则两行看起来一模一样。"""
    pairs: list[tuple[str, str, str, float]] = []
    for atom in receptor:
        if atom.is_hetero or not pdbtext.is_heavy(atom):
            continue
        for other in ligand:
            distance = _distance(atom.coord, other.coord)
            if distance < CLASH_DISTANCE:
                pairs.append((atom.label, atom.name, other.name, distance))
    pairs.sort(key=lambda item: item[3])
    return pairs


def _angle(center: Sequence[float], left: Sequence[float], right: Sequence[float]) -> float:
    """`left-center-right` 的夹角（度）。"""
    first = [a - b for a, b in zip(left, center)]
    second = [a - b for a, b in zip(right, center)]
    norm = math.dist((0, 0, 0), first) * math.dist((0, 0, 0), second)
    if norm == 0:
        return 0.0
    cosine = sum(a * b for a, b in zip(first, second)) / norm
    return math.degrees(math.acos(max(-1.0, min(1.0, cosine))))


def _donor_reference(
    donor: pdbtext.AtomRecord,
    atoms: Sequence[pdbtext.AtomRecord],
) -> tuple[pdbtext.AtomRecord, bool] | None:
    """给供体找「量角度用的第二个原子」：优先共价氢，其次最近的重原子。

    结构里通常没有氢（Vina 的输入也常常只留极性氢），所以必须有个退路，否则
    「角度 ≥ 120°」这条判据在不带氢的结构上根本算不出来。退路是 `D'–D···A`：
    氢在 D' 的反方向，真实角度与这个近似角只差几度。返回第二项标明用的是不是氢，
    输出里据此写「近似」。
    """
    hydrogen: tuple[float, pdbtext.AtomRecord] | None = None
    heavy: tuple[float, pdbtext.AtomRecord] | None = None
    for other in atoms:
        if other is donor:
            continue
        distance = _distance(donor.coord, other.coord)
        if other.element == "H" and distance <= 1.3:
            if hydrogen is None or distance < hydrogen[0]:
                hydrogen = (distance, other)
        elif other.element != "H" and distance <= 2.2:
            if heavy is None or distance < heavy[0]:
                heavy = (distance, other)
    if hydrogen is not None:
        return hydrogen[1], True
    if heavy is not None:
        return heavy[1], False
    return None


@dataclass(frozen=True)
class _HBond:
    donor_label: str
    donor_atom: str
    acceptor_label: str
    acceptor_atom: str
    distance: float
    angle: float
    approximate: bool


def _hbonds(
    receptor: Sequence[pdbtext.AtomRecord],
    ligand: Sequence[pdbtext.AtomRecord],
) -> list[_HBond]:
    """极性原子对：距离 ≤ 3.5 Å 且 D'–D···A ≥ 120°。两侧都试，取角度大的那个方向。"""
    receptor_polar = [
        atom for atom in receptor
        if not atom.is_hetero and atom.element in POLAR and pdbtext.is_heavy(atom)
    ]
    ligand_polar = [
        atom for atom in ligand if atom.element in POLAR and pdbtext.is_heavy(atom)
    ]

    found: list[_HBond] = []
    for left in receptor_polar:
        for right in ligand_polar:
            distance = _distance(left.coord, right.coord)
            if distance > HBOND_DISTANCE:
                continue
            best: _HBond | None = None
            for donor, acceptor, donor_side, acceptor_side, flipped in (
                (left, right, receptor, ligand, False),
                (right, left, ligand, receptor, True),
            ):
                reference = _donor_reference(donor, donor_side)
                if reference is None:
                    continue
                anchor, is_hydrogen = reference
                angle = _angle(donor.coord, anchor.coord, acceptor.coord)
                if angle < HBOND_ANGLE:
                    continue
                if best is not None and angle <= best.angle:
                    continue
                if flipped:
                    best = _HBond(
                        donor_label="配体",
                        donor_atom=donor.name,
                        acceptor_label=acceptor.label,
                        acceptor_atom=acceptor.name,
                        distance=distance,
                        angle=angle,
                        approximate=not is_hydrogen,
                    )
                else:
                    best = _HBond(
                        donor_label=donor.label,
                        donor_atom=donor.name,
                        acceptor_label="配体",
                        acceptor_atom=acceptor.name,
                        distance=distance,
                        angle=angle,
                        approximate=not is_hydrogen,
                    )
            if best is not None:
                found.append(best)
    found.sort(key=lambda item: item.distance)
    return found


# ---------------------------------------------------------------------------
# PLIP 交互指纹：上面那组只能看见「离得近」和「极性对得上」，看不见盐桥、
# π 堆积、疏水、卤键、水桥、金属配位——而这些恰恰是「为什么这个分子强」的答案。
# ---------------------------------------------------------------------------
PLIP_INSTALL_HINT = "pip install -r requirements.txt"
"""PLIP 的安装入口与化学栈共用一份文件：它也是化学依赖，只是**不装也能跑别的**。

刻意不为它单开一份 requirements：多一个文件就多一处会漂的地方，而用户的动作是
一样的（装一次、重启会话）。
"""

# PLIP 的 interaction set 用 (配体残基名, 链, 序号) 做键。位姿里那个残基名是 Vina
# 写的 `UNL`，而受体里**可能恰好也有同名残基**（保留下来的共晶配体最常见）——那样
# PLIP 会把两个都当配体，我们挑错一个就会拿晶体里的相互作用去解释对接位姿，而输出
# 看上去完全正常。所以合并前把位姿的残基名换成本文件里没出现过的名字。
PLIP_RESNAMES = ("LIG", "UNL", "LG1", "Q01", "ZZZ")

_PLIP_GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("saltbridge", "盐桥", ("saltbridge_lneg", "saltbridge_pneg")),
    ("hbond", "氢键", ("hbonds_ldon", "hbonds_pdon")),
    ("pistacking", "π 堆积", ("pistacking",)),
    ("pication", "π-阳离子", ("pication_laro", "pication_paro")),
    ("hydrophobic", "疏水", ("hydrophobic_contacts",)),
    ("halogen", "卤键", ("halogen_bonds",)),
    ("waterbridge", "水桥", ("water_bridges",)),
    ("metal", "金属配位", ("metal_complexes",)),
)
"""`(键, 中文名, PLIP 的属性名)`。

**属性名是照着 `PLInteraction.__init__` 抄的**，不是猜的：`hbonds` 不存在（是
`hbonds_ldon` / `hbonds_pdon`），`saltbridge` 也不存在（是 `saltbridge_lneg` /
`saltbridge_pneg`）。用 `getattr(site, "hbonds", ())` 那种写法不会报错，只会永远
返回空——指纹安静地少一整类，而输出看起来毫无异样。
"""


@dataclass(frozen=True)
class _PlipHit:
    """一个残基参与的一类相互作用。`count` 是同一残基同一方向的条数。"""

    residue: str
    distance: float
    detail: str
    count: int = 1


def _plip_distance(row: Any) -> float:
    """PLIP 各类记录的距离字段不同：氢键是 `distance_ad`（供体-受体），水桥是两个。"""
    for name in ("distance", "distance_ad", "distance_aw", "distance_dw"):
        value = getattr(row, name, None)
        if isinstance(value, (int, float)):
            return float(value)
    return 0.0


def _plip_detail(attr: str, row: Any) -> str:
    """方向与几何。**按属性名判断，不按行里的布尔字段**：属性名就决定了方向，
    而 `protisdon` / `protispos` 在少数行里与属性名不一致（PLIP 用它们标的是
    「这一条是从哪边算过来的」，不是「谁带电」）。"""
    if attr == "saltbridge_lneg":
        return "蛋白正电"
    if attr == "saltbridge_pneg":
        return "配体正电"
    if attr == "hbonds_ldon":
        return "配体供体"
    if attr == "hbonds_pdon":
        return "蛋白供体"
    if attr == "pication_laro":
        return "配体环/蛋白正电"
    if attr == "pication_paro":
        return "蛋白环/配体正电"
    if attr == "pistacking":
        return {"P": "平行", "T": "T 型"}.get(str(getattr(row, "type", "")).upper(), "")
    if attr == "water_bridges":
        return "蛋白供体" if getattr(row, "protisdon", False) else "配体供体"
    if attr == "metal_complexes":
        return str(getattr(row, "metal_type", "") or "")
    return ""


def _plip_hits(site: Any) -> dict[str, list[_PlipHit]]:
    """把 PLIP 的交互集合压成「残基 → 类型」的指纹。

    同一残基同一方向的重复记录合并成一条（留最近的那个距离，`count` 记条数）：
    指纹要回答的是「这个位姿靠哪几个残基撑住」，同一个 Asp 的两条盐桥在残基层面
    是同一条证据。
    """
    found: dict[str, list[_PlipHit]] = {}
    for kind, _label, attrs in _PLIP_GROUPS:
        buckets: dict[tuple[str, str], _PlipHit] = {}
        for attr in attrs:
            for row in getattr(site, attr, ()) or ():
                residue = (
                    f"{getattr(row, 'reschain', '')}:"
                    f"{getattr(row, 'resnr', '')}:"
                    f"{getattr(row, 'restype', '')}"
                )
                detail = _plip_detail(attr, row)
                distance = _plip_distance(row)
                key = (residue, detail)
                previous = buckets.get(key)
                if previous is None:
                    buckets[key] = _PlipHit(residue=residue, distance=distance, detail=detail)
                else:
                    buckets[key] = _PlipHit(
                        residue=residue,
                        distance=min(previous.distance, distance),
                        detail=detail,
                        count=previous.count + 1,
                    )
        if buckets:
            found[kind] = sorted(buckets.values(), key=lambda hit: hit.distance)
    return found


def _plip_missing_message(missing: str) -> str:
    """缺依赖时的那句话。`missing` 是**真正缺席**的导入名（`exc.name`），不是 `plip`。

    「装了 plip 但缺 openbabel」是实际会遇到的形态（openbabel 是它的依赖，装 plip
    时会一起装，但环境被人动过就会只剩一个）。这时候说「本机没装 PLIP」是错的，
    用户会去重装已经装好的东西——与 `chemistry._probe_deps` 报 `exc.name` 同一个理由。
    """
    if (missing or "plip").split(".")[0] == "plip":
        return f"本机没装 PLIP。装它：{PLIP_INSTALL_HINT}，装完重启会话。其余部分不受影响。"
    return (
        f"PLIP 用不了：它的依赖 {missing} 没装上（plip 本身在）。"
        f"补齐：{PLIP_INSTALL_HINT}，装完重启会话。其余部分不受影响。"
    )


def _plip_loader() -> tuple[Any, str]:
    """拿到 `PDBComplex`，或一句「为什么拿不到」。**导入必须在函数体里**：
    openbabel 装完是 35 MB，顶层 import 会让没装它的人连会话都开不起来
    （`check_chemistry_gate` 的 AST 断言盯着这一条）。"""
    try:
        from plip.structure.preparation import PDBComplex  # noqa: PLC0415
    except ModuleNotFoundError as error:
        return None, _plip_missing_message(error.name or "plip")
    except Exception as error:  # noqa: BLE001 —— 装上了但导入就炸，原因必须带上
        return None, f"PLIP 装上了但导入失败（{type(error).__name__}: {error}）。"
    return PDBComplex, ""


def _pdb_records(text: str, *, resname: str = "") -> list[str]:
    """读 PDB 的原子行，丢掉结束标记与 CONECT，必要时换掉残基名。

    **`END` / `MASTER` 必须丢**：受体文件末尾就有 `END`，直接拼上配体会让
    openbabel 在那里停下——配体一个原子都没读进去，PLIP 于是报「没有配体」。
    这个坑很安静：文件看起来是完整的，错在中间那一行。

    **`CONECT` 也丢**：两份文件的原子序号各自从 1 开始，拼在一起后受体的
    CONECT 会指到配体原子上（反之亦然），造出根本不存在的键。丢掉之后由
    openbabel 按距离认键，实测苯环照样被认成芳香环、羧基照样被认成负电中心。
    """
    kept: list[str] = []
    for line in text.splitlines():
        record = line[:6].strip()
        if record in {"END", "ENDMDL", "MASTER", "CONECT", "ANISOU"}:
            continue
        if resname and record == "HETATM":
            line = line[:17] + f"{resname:<3}" + line[20:]
        kept.append(line)
    return kept


def _plip_complex_text(receptor_text: str, pose_text: str) -> tuple[str, str]:
    """拼一份 PLIP 能读的复合物，返回 `(文本, 位姿用的残基名)`。"""
    used = {
        line[17:20].strip().upper()
        for line in receptor_text.splitlines()
        if line[:6].strip() in {"ATOM", "HETATM"}
    }
    resname = next((name for name in PLIP_RESNAMES if name not in used), PLIP_RESNAMES[0])
    lines = _pdb_records(receptor_text)
    lines.extend(_pdb_records(pose_text, resname=resname))
    lines.append("END")
    return "\n".join(lines) + "\n", resname


def _plip_missing_attrs(site: Any) -> list[str]:
    """`site` 上缺哪些预期的属性。

    这一条防的是**版本漂移**：`getattr(site, "hbonds", ())` 不会报错，只会永远返回
    空——PLIP 哪天改了字段名，指纹就安静地少一整类，而输出看起来毫无异样。所以
    先核对字段在不在，不在就明说「没算」，不是「没有」。
    """
    expected = [attr for _kind, _label, attrs in _PLIP_GROUPS for attr in attrs]
    return [attr for attr in expected if not hasattr(site, attr)]


def plip_fingerprint(
    receptor_text: str, pose_text: str
) -> tuple[dict[str, list[_PlipHit]], str]:
    """跑 PLIP 拿交互指纹，返回 `(指纹, 没算成的原因)`。两者必有一个是空的。

    **失败不抛异常**：调用方已经把接触、氢键、冲突算完了，那些结果与 PLIP 无关，
    不能因为一个可选依赖缺席就整条作废。原因照实回给模型，它自己决定要不要转述。
    """
    loader, reason = _plip_loader()
    if loader is None:
        return {}, reason

    text, resname = _plip_complex_text(receptor_text, pose_text)
    # **整段都在 try 里**，包括 `loader()` 与写临时文件：openbabel 的初始化、临时目录
    # 不可写、PLIP 内部断言，任何一种漏出去都会让整次 analyze_pose 失败——而它已经
    # 把接触与氢键算完了，那些结果与 PLIP 无关。
    try:
        with tempfile.TemporaryDirectory(prefix="vsa-plip-") as tmp:
            path = Path(tmp) / "complex.pdb"
            path.write_text(text, encoding="utf-8")
            complex_ = loader()
            complex_.load_pdb(str(path))
            complex_.analyze()
            sets = dict(complex_.interaction_sets)
    except Exception as error:  # noqa: BLE001 —— PLIP 内部异常种类很多，一律降级
        return {}, f"PLIP 算不了这份复合物（{type(error).__name__}: {error}）。"

    site = next(
        (
            item
            for item in sets.values()
            if str(getattr(item.ligand, "hetid", "")).upper() == resname
        ),
        None,
    )
    if site is None:
        return {}, "PLIP 没把位姿认成配体（合并后的复合物里找不到它），交互指纹算不了。"

    missing_attrs = _plip_missing_attrs(site)
    if missing_attrs:
        return {}, (
            "PLIP 的接口与这个版本对不上（缺字段 "
            + "、".join(missing_attrs[:3])
            + "），交互指纹没算——不是这个位姿没有相互作用。"
        )
    return _plip_hits(site), ""


# 给 `domain/interactions.py` 的公开入口。`analyze_pose` 与 `write_run` 用同一份
# 几何计算：各写一份的话，页面上的距离与聊天里的距离迟早对不上。
def pose_contacts(
    receptor: Sequence[pdbtext.AtomRecord],
    ligand: Sequence[pdbtext.AtomRecord],
    cutoff: float = CONTACT_CUTOFF,
) -> list[_Contact]:
    return _contacts(receptor, ligand, cutoff)


def pose_clashes(
    receptor: Sequence[pdbtext.AtomRecord],
    ligand: Sequence[pdbtext.AtomRecord],
) -> list[tuple[str, str, str, float]]:
    return _clashes(receptor, ligand)


def pose_hbonds(
    receptor: Sequence[pdbtext.AtomRecord],
    ligand: Sequence[pdbtext.AtomRecord],
) -> list[_HBond]:
    return _hbonds(receptor, ligand)


def _render_fingerprint(hits: dict[str, list[_PlipHit]]) -> list[str]:
    """指纹那一段。按 `_PLIP_GROUPS` 的顺序，一类一行。"""
    lines: list[str] = []
    for kind, label, _attrs in _PLIP_GROUPS:
        items = hits.get(kind) or []
        if not items:
            continue
        parts: list[str] = []
        for hit in items[:MAX_FINGERPRINT_ROWS]:
            piece = f"{hit.residue} {hit.distance:.2f} Å"
            if hit.count > 1:
                piece += f"（×{hit.count}）"
            if hit.detail:
                piece += f" {hit.detail}"
            parts.append(piece)
        line = f"  {label} {len(items)} 个残基：" + " · ".join(parts)
        if len(items) > MAX_FINGERPRINT_ROWS:
            line += f" ……另有 {len(items) - MAX_FINGERPRINT_ROWS} 个未显示"
        lines.append(line)
    if not lines:
        lines.append("  一类都没找到（没有盐桥、π 堆积、疏水接触、卤键、水桥或金属配位）")
    return lines


def _render_pose(
    *,
    molecule: str,
    name: str,
    pose: Path | str,
    contacts: Sequence[_Contact],
    hbonds: Sequence[_HBond],
    clashes: Sequence[tuple[str, str, str, float]],
    cutoff: float,
    fingerprint: dict[str, list[_PlipHit]] | None = None,
    fingerprint_note: str = "",
) -> str:
    summary = f"{len(contacts)} 个残基接触"
    if contacts:
        summary += f"（最近 {contacts[0].distance:.2f} Å）"
    summary += f"，{len(hbonds)} 个氢键"
    summary += "，无冲突。" if not clashes else f"，**{len(clashes)} 处冲突**。"
    if fingerprint:
        totals = " / ".join(
            f"{len(fingerprint[kind])} {label}"
            for kind, label, _attrs in _PLIP_GROUPS
            if fingerprint.get(kind)
        )
        summary += f" PLIP：{totals}。"
    elif fingerprint_note:
        # 没算成也必须在第一行说一句：下面没有「盐桥」那几行，读起来像「没有盐桥」，
        # 而真实原因是没算——这两种结论对决策的意义完全相反。
        summary += " PLIP 没算成（原因见末尾）。"
    lines = [f"结论：{summary}"]
    lines.append(f"分子：{molecule}" + (f"（{name}）" if name and name != molecule else ""))
    lines.append(f"位姿：{pose}")
    lines.append(
        f"口径：接触 ≤ {cutoff:g} Å（重原子-重原子）；"
        f"氢键 供体-受体 ≤ {HBOND_DISTANCE:g} Å 且角度 ≥ {HBOND_ANGLE:g}°；"
        f"冲突 < {CLASH_DISTANCE:g} Å。"
    )

    lines.append("接触残基（按最近距离）：")
    for item in contacts[:MAX_CONTACT_ROWS]:
        lines.append(f"  {item.label:<16}{item.distance:6.2f} Å   {item.atoms} 个原子")
    if len(contacts) > MAX_CONTACT_ROWS:
        lines.append(f"  ……另有 {len(contacts) - MAX_CONTACT_ROWS} 个残基未显示")

    if hbonds:
        lines.append("氢键：")
        for item in hbonds[:MAX_HBOND_ROWS]:
            note = "（角度按重原子近似）" if item.approximate else ""
            lines.append(
                f"  {item.donor_label} {item.donor_atom} → "
                f"{item.acceptor_label} {item.acceptor_atom}   "
                f"{item.distance:.2f} Å  {item.angle:.0f}°{note}"
            )
        if len(hbonds) > MAX_HBOND_ROWS:
            lines.append(f"  ……另有 {len(hbonds) - MAX_HBOND_ROWS} 个未显示")
    else:
        lines.append("氢键：无（极性原子对里没有同时满足距离与角度的）")

    if clashes:
        lines.append("冲突：")
        for label, receptor_atom, ligand_atom, distance in clashes[:MAX_HBOND_ROWS]:
            lines.append(f"  {label} {receptor_atom} ↔ 配体 {ligand_atom}   {distance:.2f} Å")

    if fingerprint_note:
        lines.append(f"PLIP 交互指纹：{fingerprint_note}")
    elif fingerprint is not None:
        lines.append(
            "PLIP 交互指纹（openbabel 认键级与质子化，阈值取 PLIP 默认；"
            "与上面那组本地几何是两套口径，数量对不上属正常）："
        )
        lines.extend(_render_fingerprint(fingerprint))
    return "\n".join(lines)


@dataclass(frozen=True)
class _Pose:
    """一个位姿，连同它所在的那份对接产物与受体坐标。

    `analyze_pose` 与 `analyze_hydrophobic` 都要「沿血缘找到对接时用的那份受体」，
    这段逻辑（handle → 产物 → 位姿路径 → 受体坐标 → 解析）一步都不能少，复制一遍
    必然有一份会漏掉某个校验。
    """

    molecule: str
    name: str
    pose: Path
    record: dict[str, Any]
    entry: Any
    receptor: Any
    receptor_text: str
    pose_text: str
    receptor_atoms: tuple[pdbtext.AtomRecord, ...]
    ligand_atoms: tuple[pdbtext.AtomRecord, ...]
    engine: str


@dataclass(frozen=True)
class _Receptor:
    """对接时用的那份受体：登记条目、原始文本、解析出来的原子。"""

    entry: Any
    text: str
    atoms: tuple[pdbtext.AtomRecord, ...]


def _docking_entry(
    ledger: SessionLedger, arguments: dict[str, Any], *, tool_name: str
) -> tuple[Any | None, ToolResult | None]:
    """取 `docking` 参数并确认它是 dock 的产物。

    `analyze_pose` / `analyze_hydrophobic` / `contact_map` 都要过这一关，
    分开写三份的话，总有一份会漏掉「kind 不是 docking」这条。
    """
    raw = str(arguments.get("docking") or "").strip()
    if not raw:
        return None, ToolResult(
            output="缺少参数 docking。先 registry 看清有哪份对接产物。", failed=True
        )
    try:
        entry = ledger.get(raw)
        expect_handle(entry, ArtifactHandle, "docking")
    except Exception as error:
        return None, ToolResult(output=str(error), failed=True)

    kind = str((entry.meta or {}).get("kind") or "")
    if kind != "docking":
        return None, ToolResult(
            output=(
                f"{entry.handle} 是 {kind or '未知类型'}，不是对接产物。"
                f"{tool_name} 只认 dock 的产物。"
            ),
            failed=True,
        )
    return entry, None


def _receptor_of(
    ledger: SessionLedger, entry: Any, manifest: dict[str, Any]
) -> tuple[_Receptor | None, ToolResult | None]:
    """沿对接产物记的受体 handle 找到坐标并解析。

    坐标只在登记表里，产物里存的是 handle——中间少一步就是「接触算不了」，
    所以这段必须是唯一的一份。
    """
    receptor_handle = str((manifest.get("receptor") or {}).get("handle") or "")
    if not receptor_handle:
        return None, ToolResult(
            output=f"{entry.handle} 的产物里没有记受体 handle，取不到坐标。", failed=True
        )
    try:
        receptor_entry = ledger.get(receptor_handle)
    except Exception as error:
        return None, ToolResult(
            output=f"{error}（对接用的受体已经不在登记表里，接触算不了）", failed=True
        )
    coordinate = export._receptor_coordinate(receptor_entry)
    if coordinate is None:
        return None, ToolResult(
            output=f"{receptor_entry.handle} 找不到坐标文件（准备产物不完整？）", failed=True
        )
    try:
        text = coordinate.read_text(encoding="utf-8")
        document = pdbtext.parse(text)
    except OSError as error:
        return None, ToolResult(output=f"读坐标失败：{error}", failed=True)
    return _Receptor(entry=receptor_entry, text=text, atoms=document.atoms), None


def _resolve_pose(
    ledger: SessionLedger, arguments: dict[str, Any], *, tool_name: str
) -> tuple[_Pose | None, ToolResult | None]:
    """把 `docking` + `molecule` 两个参数解析成一个 `_Pose`。

    返回 `(位姿, None)` 或 `(None, 直接可以返回给模型的失败结果)`。失败一律以
    `ToolResult` 交回，不在中间抛异常——这些错都要能原样回灌给模型自纠。
    """
    entry, failure = _docking_entry(ledger, arguments, tool_name=tool_name)
    if failure is not None:
        return None, failure

    molecule = str(arguments.get("molecule") or "").strip()
    if not molecule:
        return None, ToolResult(
            output="缺少参数 molecule。它是 dock 产物里的 id 列，不是序号。", failed=True
        )

    try:
        manifest = _read_manifest(entry, docking.MANIFEST_FILE)
    except ToolError as error:
        return None, ToolResult(output=str(error), failed=True)

    results = manifest.get("results") or []
    record = next((item for item in results if str(item.get("id") or "") == molecule), None)
    if record is None:
        available = [str(item.get("id") or "") for item in results][:MAX_IDS_SHOWN]
        listing = "、".join(available) if available else "（这份产物里一条结果都没有）"
        return None, ToolResult(
            output=(
                f"{entry.handle} 里没有 id 为 {molecule} 的分子。"
                f"可用的 id：{listing}" + ("……" if len(results) > MAX_IDS_SHOWN else "")
            ),
            failed=True,
        )

    relative = str(record.get("pose_pdb") or "").strip()
    if not relative:
        return None, ToolResult(
            output=(
                f"{molecule} 这条没有转出 PDB（引擎给了分数，但最佳位姿转不成 PDB）。"
                "分数仍可用，接触与氢键算不了——这不是文件丢失。"
            ),
            failed=True,
        )
    pose = Path(str(entry.path)) / relative
    if not pose.is_file():
        return None, ToolResult(
            output=f"产物里记的位姿文件不在了：{pose}（目录被移动或清过？）", failed=True
        )

    receptor, failure = _receptor_of(ledger, entry, manifest)
    if failure is not None:
        return None, failure

    try:
        pose_text = pose.read_text(encoding="utf-8")
        ligand_doc = pdbtext.parse(pose_text)
    except OSError as error:
        return None, ToolResult(output=f"读坐标失败：{error}", failed=True)

    ligand_atoms = tuple(atom for atom in ligand_doc.atoms if pdbtext.is_heavy(atom))
    if not ligand_atoms:
        return None, ToolResult(output=f"{pose} 里没有一个重原子，位姿是空的。", failed=True)

    engine = manifest.get("engine") or {}
    return (
        _Pose(
            molecule=molecule,
            name=str(record.get("name") or ""),
            pose=pose,
            record=record,
            entry=entry,
            receptor=receptor.entry,
            receptor_text=receptor.text,
            pose_text=pose_text,
            receptor_atoms=receptor.atoms,
            ligand_atoms=ligand_atoms,
            engine=f"{engine.get('name') or 'vina'}:{engine.get('scoring') or 'vina'}",
        ),
        None,
    )



class AnalyzePoseTool(Tool):
    """看某一个分子的位姿是靠哪些残基、哪些氢键撑住的。"""

    spec = ToolSpec(
        name="analyze_pose",
        description=(
            "这个分子的位姿靠哪些残基和氢键撑住？\n"
            "输入：docking 填对接产物，molecule 填 id（不是序号）；interactions=true 才算键级指纹。\n"
            "输出：接触残基（最短距离与接触原子数）、氢键、原子冲突；打开 interactions 时另给盐桥、π 堆积、疏水、卤键、水桥与金属配位。\n"
            "边界：距离由代码算，口径写在第一段；PLIP 没装时照常给接触与氢键，只在末尾说明指纹没算成。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking": {"type": "string", "description": "对接产物的 handle，如 artifact#3"},
                "molecule": {"type": "string", "description": "分子 id（dock 产物里的 id 列）"},
                "cutoff": {
                    "type": "number",
                    "description": (
                        f"接触判据（埃），默认 {CONTACT_CUTOFF:g}，"
                        f"范围 {MIN_CONTACT_CUTOFF:g}–{MAX_CONTACT_CUTOFF:g}"
                    ),
                },
                "hbond": {
                    "type": "boolean",
                    "description": "是否算氢键，默认 true（关掉只省一点时间，接触与冲突照算）",
                },
                "interactions": {
                    "type": "boolean",
                    "description": (
                        "是否加 PLIP 交互指纹（盐桥 / π 堆积 / 疏水 / 卤键 / 水桥 / 金属配位），"
                        "默认 false。要多花 0.3–1 秒，本机没装 PLIP 时这一段会变成一句说明"
                    ),
                },
            },
            "required": ["docking", "molecule"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    evidence_key = ("molecule",)
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：analyze_pose 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        try:
            cutoff = _number_argument(
                arguments, "cutoff", CONTACT_CUTOFF, MIN_CONTACT_CUTOFF, MAX_CONTACT_CUTOFF
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        want_hbond = arguments.get("hbond")
        if want_hbond is not None and not isinstance(want_hbond, bool):
            return ToolResult(output="参数 hbond 应当是 true / false", failed=True)
        compute_hbond = True if want_hbond is None else want_hbond
        want_plip = arguments.get("interactions")
        if want_plip is not None and not isinstance(want_plip, bool):
            return ToolResult(output="参数 interactions 应当是 true / false", failed=True)

        pose_data, failure = _resolve_pose(ledger, arguments, tool_name="analyze_pose")
        if failure is not None:
            return failure

        contacts = _contacts(pose_data.receptor_atoms, pose_data.ligand_atoms, cutoff)
        clashes = _clashes(pose_data.receptor_atoms, pose_data.ligand_atoms)
        hbonds = (
            _hbonds(pose_data.receptor_atoms, pose_data.ligand_atoms) if compute_hbond else []
        )

        # PLIP 要原始文本（含氢），不能拿那份重原子视图——氢键的供体判据靠它。
        fingerprint: dict[str, list[_PlipHit]] | None = None
        fingerprint_note = ""
        if want_plip:
            fingerprint, fingerprint_note = plip_fingerprint(
                pose_data.receptor_text, pose_data.pose_text
            )

        meta: dict[str, Any] = {
            "molecule": pose_data.molecule,
            "engine": pose_data.engine,
            "contacts": len(contacts),
            "hbonds": len(hbonds),
            "clashes": len(clashes),
        }
        if want_plip:
            if fingerprint_note:
                # 算没成时**不写 interactions**：空字典与「算了但没有相互作用」长得一样，
                # 而这两种结论对决策的意义相反。有这个键 = 算过；有 interactions_error = 没算成。
                meta["interactions_error"] = fingerprint_note
            else:
                meta["interactions"] = {
                    kind: len(items) for kind, items in (fingerprint or {}).items() if items
                }

        return ToolResult(
            output=_render_pose(
                molecule=pose_data.molecule,
                name=pose_data.name,
                pose=pose_data.pose,
                contacts=contacts,
                hbonds=hbonds,
                clashes=clashes,
                cutoff=cutoff,
                fingerprint=fingerprint,
                fingerprint_note=fingerprint_note,
            ),
            meta=meta,
        )


DEFAULT_CONTACT_MAP_ROWS = 30
MAX_CONTACT_MAP_ROWS = 100


@dataclass(frozen=True)
class _ResidueContact:
    """一个残基在这份产物的所有位姿里出现的情况。"""

    label: str
    resname: str
    poses: int
    nearest: float
    atoms: int


def _contact_map(
    receptor: Sequence[pdbtext.AtomRecord],
    poses: Sequence[tuple[str, Sequence[pdbtext.AtomRecord]]],
    cutoff: float,
) -> list[_ResidueContact]:
    """每个残基在多少个位姿里接触过，最近的一次多远。

    排序按「出现次数降序、最近距离升序」：先看这一批是不是都挤在同一个亚口袋，
    再看是谁贴得最近。频次的分母是**算得出位姿的那些分子**，缺位姿的不计入，
    否则一个转不出 PDB 的分子会把所有残基的频次一起拉低。
    """
    distances: dict[str, list[float]] = {}
    atom_counts: dict[str, int] = {}
    resnames: dict[str, str] = {}
    for _molecule, ligand in poses:
        for item in _contacts(receptor, ligand, cutoff):
            distances.setdefault(item.label, []).append(item.distance)
            atom_counts[item.label] = atom_counts.get(item.label, 0) + item.atoms
            resnames.setdefault(item.label, item.resname)
    found = [
        _ResidueContact(
            label=label,
            resname=resnames[label],
            poses=len(values),
            nearest=min(values),
            atoms=atom_counts[label],
        )
        for label, values in distances.items()
    ]
    found.sort(key=lambda item: (-item.poses, item.nearest, item.label))
    return found


DEFAULT_POSE_MODES = 9
MAX_POSE_MODES = 50
DEFAULT_POSE_LIST = 20
MAX_POSE_LIST = 200
DEFAULT_TOP_MOLECULES = 3
MAX_TOP_MOLECULES = 10
DEFAULT_ALT_JACCARD = 0.5
MIN_ALT_JACCARD = 0.3
MAX_ALT_JACCARD = 0.9
MAX_ALT_CLUSTERS = 10
GEOMETRY_RMSD_TOLERANCE = 2.0


def _split_pdbqt_models(text: str) -> list[str]:
    """按 `MODEL` / `ENDMDL` 切出每一套模型。没有 `MODEL` 行时整份算一套。

    `pdbtext.parse` 只留第一套模型，多模式文件直接喂进去只剩一个位姿——要比较
    摆法就必须先切段、每段单独解析。Vina 的 `--out` 用 `MODEL` / `ENDMDL` 分隔，
    第一段是分数最好的那个。
    """
    blocks: list[str] = []
    current: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        record = line[:6]
        if record == "MODEL ":
            inside = True
            current = []
            continue
        if record == "ENDMDL":
            if current:
                blocks.append("".join(current))
            inside = False
            current = []
            continue
        if inside:
            current.append(line)
    if current:
        blocks.append("".join(current))
    return blocks or [text]


class AlternativePosesTool(Tool):
    """同一个分子的多个对接模式，按占据的空间聚成几簇。"""

    spec = ToolSpec(
        name="alternative_poses",
        description=(
            "这次对接给出的第二种摆法，是不是真的不同？\n"
            "输入：docking 必填；molecule 填一个分子，或 top_molecules 取分数最优的前几个"
            "分子逐个看；max_poses 控制看几个模式；jaccard 是聚簇阈值。\n"
            "输出：每簇的模式数、分数与接触残基差异；top_molecules 时逐分子分段。\n"
            "边界：只读位姿文件里记的全部模式；只有一簇时明说没有第二个可区分的摆法，这是有用的读数，不是空结果。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking": {"type": "string", "description": "dock 产物的 handle"},
                "molecule": {
                    "type": "string",
                    "description": "产物里的 id 列（不是序号）；与 top_molecules 二选一",
                },
                "top_molecules": {
                    "type": "integer",
                    "description": (
                        f"看分数最优的前几个分子，默认 {DEFAULT_TOP_MOLECULES}，"
                        f"上限 {MAX_TOP_MOLECULES}；与 molecule 二选一"
                    ),
                },
                "max_poses": {
                    "type": "integer",
                    "description": f"最多看几个模式，默认 {DEFAULT_POSE_MODES}",
                },
                "jaccard": {
                    "type": "number",
                    "description": f"判同簇的体积重叠下限，默认 {DEFAULT_ALT_JACCARD}",
                },
                "cutoff": {
                    "type": "number",
                    "description": f"接触判据（埃），默认 {CONTACT_CUTOFF:g}",
                },
                "top": {
                    "type": "integer",
                    "description": f"最多列几簇，默认 5，上限 {MAX_ALT_CLUSTERS}",
                },
            },
            "required": ["docking"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：alternative_poses 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        entry, failure = _docking_entry(
            ledger, arguments, tool_name="alternative_poses"
        )
        if failure is not None:
            return failure

        molecule = str(arguments.get("molecule") or "").strip()
        top_molecules = arguments.get("top_molecules")
        if molecule and top_molecules is not None:
            return ToolResult(
                output="molecule 与 top_molecules 只能给一个：单看一个分子，或按分数取前几个。",
                failed=True,
            )
        if not molecule:
            if top_molecules is None:
                return ToolResult(
                    output=(
                        "缺少参数 molecule。它是 dock 产物里的 id 列，不是序号；"
                        "要看前几个分子用 top_molecules。"
                    ),
                    failed=True,
                )
            if isinstance(top_molecules, bool) or not isinstance(top_molecules, int):
                return ToolResult(output="参数 top_molecules 应当是整数", failed=True)
            if not 1 <= top_molecules <= MAX_TOP_MOLECULES:
                return ToolResult(
                    output=f"top_molecules 1–{MAX_TOP_MOLECULES}（现在是 {top_molecules}）",
                    failed=True,
                )
            return await asyncio.to_thread(
                self._run_many, arguments, entry, top_molecules
            )

        return await asyncio.to_thread(self._run_one, arguments, entry, molecule)

    def _run_many(
        self, arguments: dict[str, Any], entry: Any, count: int
    ) -> ToolResult:
        try:
            manifest = _read_manifest(entry, docking.MANIFEST_FILE)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        results = [item for item in manifest.get("results") or [] if isinstance(item, dict)]

        def score_of(item: dict[str, Any]) -> float:
            value = item.get("score")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return math.inf
            return float(value)

        chosen = [
            item
            for item in sorted(results, key=score_of)
            if str(item.get("pose_pdbqt") or "").strip()
        ][:count]
        if not chosen:
            return ToolResult(
                output=f"{entry.handle} 里没有带多模式位姿文件的分子，逐个分析不了摆法。",
                failed=True,
            )
        sections: list[str] = []
        metas: list[dict[str, Any]] = []
        for item in chosen:
            single = dict(arguments)
            single.pop("top_molecules", None)
            single["molecule"] = str(item.get("id") or "")
            result = self._run_one(single, entry, single["molecule"])
            if result.failed:
                sections.append(f"{single['molecule']}：{result.output}")
                continue
            sections.append(result.output)
            metas.append(result.meta)
        if len(chosen) < count:
            sections.append(
                f"只有 {len(chosen)} 个分子带多模式位姿文件，按分数取了这些。"
            )
        return ToolResult(
            output="\n\n".join(sections),
            meta={"molecules": [str(item.get("id") or "") for item in chosen], "sections": metas},
            failed=not metas,
        )

    def _run_one(
        self, arguments: dict[str, Any], entry: Any, molecule: str
    ) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：alternative_poses 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        max_poses = arguments.get("max_poses", DEFAULT_POSE_MODES)
        top = arguments.get("top", 5)
        for name, value in (("max_poses", max_poses), ("top", top)):
            if isinstance(value, bool) or not isinstance(value, int):
                return ToolResult(output=f"参数 {name} 应当是整数", failed=True)
        if not 2 <= max_poses <= MAX_POSE_MODES:
            return ToolResult(
                output=f"max_poses 2–{MAX_POSE_MODES}（现在是 {max_poses}）", failed=True
            )
        if not 1 <= top <= MAX_ALT_CLUSTERS:
            return ToolResult(
                output=f"top 1–{MAX_ALT_CLUSTERS}（现在是 {top}）", failed=True
            )
        jaccard = _number_argument(
            arguments, "jaccard", DEFAULT_ALT_JACCARD, MIN_ALT_JACCARD, MAX_ALT_JACCARD
        )
        cutoff = _number_argument(
            arguments, "cutoff", CONTACT_CUTOFF, MIN_CONTACT_CUTOFF, MAX_CONTACT_CUTOFF
        )

        try:
            manifest = _read_manifest(entry, docking.MANIFEST_FILE)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        results = manifest.get("results") or []
        record = next(
            (item for item in results if str(item.get("id") or "") == molecule), None
        )
        if record is None:
            available = [str(item.get("id") or "") for item in results][:MAX_IDS_SHOWN]
            listing = "、".join(available) if available else "（这份产物里一条结果都没有）"
            return ToolResult(
                output=f"{entry.handle} 里没有 id 为 {molecule} 的分子。可用的 id：{listing}",
                failed=True,
            )

        relative = str(record.get("pose_pdbqt") or "").strip()
        if not relative:
            return ToolResult(
                output=(
                    f"{molecule} 这条没有记 pose_pdbqt，读不到多模式位姿。"
                    "这份产物可能只保留了最佳位姿的 PDB。"
                ),
                failed=True,
            )
        path = Path(str(entry.path)) / relative
        if not path.is_file():
            return ToolResult(
                output=f"产物里记的位姿文件不在了：{path}（目录被移动或清过？）",
                failed=True,
            )
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            return ToolResult(output=f"读位姿文件失败：{error}", failed=True)

        blocks = _split_pdbqt_models(text)[:max_poses]
        if len(blocks) < 2:
            return ToolResult(
                output=(
                    f"{molecule} 的位姿文件里只有 {len(blocks)} 个模式，没有第二个摆法可比较。"
                    "这是有用的读数：这次对接只给了一个结果。要排除替代结合模式，"
                    "换一组盒子或参数重跑，或从晶体结构里找另一个位点。"
                ),
                meta={"molecule": molecule, "modes": len(blocks), "clusters": 1},
            )

        poses: list[tuple[int, tuple[pdbtext.AtomRecord, ...]]] = []
        skipped: list[int] = []
        for index, block in enumerate(blocks, start=1):
            try:
                document = pdbtext.parse(block)
            except pdbtext.PdbEditError:
                skipped.append(index)
                continue
            atoms = tuple(atom for atom in document.atoms if pdbtext.is_heavy(atom))
            if not atoms:
                skipped.append(index)
                continue
            poses.append((index, atoms))
        if len(poses) < 2:
            return ToolResult(
                output=(
                    f"{molecule} 的 {len(blocks)} 个模式里只有 {len(poses)} 个读得出重原子，"
                    "比较不了摆法。"
                ),
                failed=True,
            )

        if str((manifest.get("engine") or {}).get("name") or "").lower() == "gnina":
            scores = [
                mode.affinity for mode in docking.parse_gnina_results(text)
            ]
        else:
            scores = [
                mode.score for mode in docking.parse_vina_results(text)
            ]
        voxels = {
            str(index): screen.pose_volume_cells([atom.coord for atom in atoms])
            for index, atoms in poses
        }
        clusters = screen.cluster_by_similarity(
            list(voxels),
            lambda left, right: screen.pose_jaccard(voxels[left], voxels[right]),
            float(jaccard),
        )
        grouped: dict[int, list[int]] = {}
        for index, _atoms in poses:
            grouped.setdefault(clusters[str(index)], []).append(index)
        representatives = {
            cluster_id: min(members) for cluster_id, members in grouped.items()
        }

        receptor, failure = _receptor_of(ledger, entry, manifest)
        if failure is not None:
            return failure

        atoms_by_index = dict(poses)
        contacts = {
            cluster_id: {
                item.label
                for item in _contacts(
                    receptor.atoms, atoms_by_index[representative], cutoff
                )
            }
            for cluster_id, representative in representatives.items()
        }

        base = min(grouped)
        lines = [
            f"{molecule} 的 {len(poses)} 个模式聚成 {len(grouped)} 簇"
            f"（体积 Jaccard ≥{float(jaccard):g}）。"
        ]
        for cluster_id in sorted(grouped)[:top]:
            members = sorted(grouped[cluster_id])
            representative = representatives[cluster_id]
            score = (
                scores[representative - 1]
                if representative - 1 < len(scores)
                else None
            )
            span = (
                f"模式 {members[0]}"
                if len(members) == 1
                else f"模式 {members[0]}–{members[-1]}（{len(members)} 个）"
            )
            score_text = f"最好 {score:.2f}" if score is not None else "没有分数记录"
            residues = "、".join(sorted(contacts[cluster_id])[:8])
            lines.append(
                f"- 簇 {cluster_id}：{span}，{score_text}；"
                f"接触 {len(contacts[cluster_id])} 个残基"
                + (f"（{residues}）" if residues else "（4 Å 内没有残基）")
            )
            if cluster_id != base:
                extra = sorted(contacts[cluster_id] - contacts[base])
                missing = sorted(contacts[base] - contacts[cluster_id])
                diff: list[str] = []
                if extra:
                    diff.append("多了 " + "、".join(extra[:6]))
                if missing:
                    diff.append("少了 " + "、".join(missing[:6]))
                lines.append(
                    f"  与簇 {base} 相比："
                    + (
                        "；".join(diff)
                        if diff
                        else "接触残基相同，差别在构象而不是接触面"
                    )
                )
        if len(grouped) > top:
            lines.append(f"……另有 {len(grouped) - top} 簇未列出")
        if len(grouped) == 1:
            lines.append(
                "只有一簇：这次对接没有给出第二个可区分的摆法。"
                "要排除替代结合模式，换一组盒子或参数重跑，或从晶体结构里找另一个位点。"
            )
        if skipped:
            lines.append(f"读不出的模式：{'、'.join(str(item) for item in skipped)}")

        return ToolResult(
            output="\n".join(lines),
            meta={
                "molecule": molecule,
                "modes": len(blocks),
                "parsed": len(poses),
                "clusters": len(grouped),
                "skipped": skipped,
                "jaccard": float(jaccard),
            },
        )


class ContactMapTool(Tool):
    """把一份对接产物里所有位姿的残基接触并成一张频次表。"""

    spec = ToolSpec(
        name="contact_map",
        description=(
            "这一批分子是不是都挤在同一个亚口袋里？\n"
            "输入：docking 填对接产物；cutoff 是接触判据；top 控制列几个残基。\n"
            "输出：每个残基在多少个位姿里接触过、最近一次多远、一共碰到多少个原子。\n"
            "边界：分母是算得出位姿的分子数，不是产物条数，第一行写明可用几个、跳过几个；单个位姿的氢键与冲突用 analyze_pose。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking": {"type": "string", "description": "对接产物的 handle，如 artifact#3"},
                "cutoff": {
                    "type": "number",
                    "description": (
                        f"接触判据（埃），默认 {CONTACT_CUTOFF:g}，"
                        f"范围 {MIN_CONTACT_CUTOFF:g}–{MAX_CONTACT_CUTOFF:g}"
                    ),
                },
                "top": {
                    "type": "integer",
                    "description": (
                        f"最多列几个残基，默认 {DEFAULT_CONTACT_MAP_ROWS}，"
                        f"上限 {MAX_CONTACT_MAP_ROWS}"
                    ),
                },
            },
            "required": ["docking"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：contact_map 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        try:
            cutoff = _number_argument(
                arguments, "cutoff", CONTACT_CUTOFF, MIN_CONTACT_CUTOFF, MAX_CONTACT_CUTOFF
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        top = _int_argument(arguments, "top", DEFAULT_CONTACT_MAP_ROWS, 1, MAX_CONTACT_MAP_ROWS)

        entry, failure = _docking_entry(ledger, arguments, tool_name="contact_map")
        if failure is not None:
            return failure
        try:
            manifest = _read_manifest(entry, docking.MANIFEST_FILE)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        receptor, failure = _receptor_of(ledger, entry, manifest)
        if failure is not None:
            return failure

        poses: list[tuple[str, tuple[pdbtext.AtomRecord, ...]]] = []
        skipped = 0
        for record in manifest.get("results") or []:
            molecule = str(record.get("id") or "")
            relative = str(record.get("pose_pdb") or "").strip()
            if not relative:
                skipped += 1
                continue
            path = Path(str(entry.path)) / relative
            try:
                document = pdbtext.parse(path.read_text(encoding="utf-8"))
            except OSError:
                skipped += 1
                continue
            atoms = tuple(atom for atom in document.atoms if pdbtext.is_heavy(atom))
            if not atoms:
                skipped += 1
                continue
            poses.append((molecule, atoms))

        if not poses:
            return ToolResult(
                output=(
                    f"{entry.handle} 里没有一个能算出接触的位姿（共 "
                    f"{len(manifest.get('results') or [])} 条，全部缺 PDB 或 PDB 是空的）。"
                    "分数仍可用；先看 pose(action=contacts) 对单条位姿的报法。"
                ),
                failed=True,
            )

        table = _contact_map(receptor.atoms, poses, cutoff)
        meta = {
            # 字符串而不是 handle 对象：meta 会被调试脚本与网页端整段序列化，
            # 塞对象进去在 `json.dumps` 那一步就崩，而工具本身已经跑完了。
            "handle": str(entry.handle),
            "poses": len(poses),
            "skipped": skipped,
            "residues": len(table),
            "cutoff": cutoff,
        }
        if not table:
            return ToolResult(
                output=(
                    f"结论：{len(poses)} 个位姿在 {cutoff:g} Å 内一个受体残基都没碰到"
                    f"（另跳过 {skipped} 条缺位姿的）。\n"
                    "这通常是盒子或受体坐标有问题，不是分子不好——先核对口袋。"
                ),
                meta=meta,
            )

        lines = [
            f"结论：{len(poses)} 个位姿里有 {table[0].poses} 个碰到过 "
            f"{table[0].label}，共 {len(table)} 个残基至少接触一次。"
        ]
        if skipped:
            lines.append(f"跳过 {skipped} 条缺位姿或空位姿的分子（不计入分母）。")
        lines.append(
            f"口径：接触 ≤ {cutoff:g} Å（重原子-重原子）；频次 = 接触该残基的位姿数 / {len(poses)}。"
        )
        lines.append("残基              出现      最近距离   接触原子")
        for item in table[:top]:
            lines.append(
                f"  {item.label:<16}{item.poses:>3}/{len(poses):<5}"
                f"{item.nearest:7.2f} Å   {item.atoms:>4}"
            )
        if len(table) > top:
            lines.append(f"  ……另有 {len(table) - top} 个残基未显示（调大 top 再看）")
        return ToolResult(output="\n".join(lines), meta=meta)


# ---------------------------------------------------------------------------
# 相互作用知识：一批位姿里哪些残基以什么方式反复参与
# ---------------------------------------------------------------------------
KNOWLEDGE_FILE = "knowledge.json"
KNOWLEDGE_SCHEMA_VERSION = 3
KNOWLEDGE_ALGORITHM_VERSION = 3
KNOWLEDGE_PREDICTION = "prediction"
KNOWLEDGE_COCRYSTAL = "experimental_structure"
KNOWLEDGE_SHARED = 0.6
KNOWLEDGE_RECURRENT = 0.3
KNOWLEDGE_SMALL_SAMPLE = 5
KNOWLEDGE_MATRIX_COLUMNS = 8
_FUNCTIONAL_GROUP_SMARTS: tuple[tuple[str, str], ...] = (
    ("羧酸", "[CX3](=O)[OX2H1]"),
    ("酰胺", "[CX3](=O)[NX3]"),
    ("酯", "[CX3](=O)[OX2][#6]"),
    ("磺酰胺", "[SX4](=O)(=O)[NX3]"),
    ("磺酰", "[SX4](=O)(=O)"),
    ("腈", "[CX2]#N"),
    ("羰基", "[CX3]=[OX1]"),
    ("羟基", "[OX2H]"),
    ("胺", "[NX3;H2,H1]"),
    ("醚", "[OD2]([#6])[#6]"),
    ("卤素", "[F,Cl,Br,I]"),
    ("芳香环", "a"),
)


def knowledge_dir() -> Path:
    """相互作用知识产物目录。判据里替换它，避免写到真实用户目录。"""
    return config_home() / "interaction_knowledge"


def _interaction_identity(
    item: dict[str, Any],
) -> tuple[tuple[str, str, str, str, str], dict[str, str]] | None:
    """一条相互作用记录的身份：链、残基号、插入码、残基名与作用类型。

    链与编号必须一起进键：不同链可以有同一个编号，只按编号合并会把两个
    残基的证据算到同一条上。`a` 是 `interactions.compute` 已经整理好的字段，
    这里不重新解析残基标签。
    """
    a = item.get("a") or {}
    chain = str(a.get("auth_asym_id") or "").strip()
    number = str(a.get("auth_seq_id") or "").strip()
    resname = str(a.get("auth_comp_id") or item.get("resname") or "").strip()
    label = str(item.get("residue") or "").strip()
    if not chain:
        head = label.split(":", 1)[0] if ":" in label else ""
        chain = "" if head == "·" else head
    if not number or not resname:
        return None
    kind = str(item.get("kind") or "").strip()
    if not kind:
        return None
    insertion = str(a.get("pdbx_PDB_ins_code") or "").strip()
    key = (chain, number, insertion, resname, kind)
    return key, {
        "chain": chain,
        "residue_number": number,
        "insertion_code": insertion,
        "resname": resname,
        "label": label or f"{chain or '·'}:{number}:{resname}",
        "kind": kind,
    }


def _knowledge_rows(
    entries: Sequence[Mapping[str, Any]],
    used: int,
) -> list[dict[str, Any]]:
    """按身份聚合，分母是成功解析的位姿数。

    同一分子内同一作用只算一次：PLIP 与几何各给一条时，`poses` 不能加两次，
    来源另存成集合。
    """
    buckets: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for entry in entries:
        molecule = str(entry["key"])
        seen: set[tuple[str, str, str, str, str]] = set()
        for item in entry["records"]:
            parsed = _interaction_identity(item)
            if parsed is None:
                continue
            key, info = parsed
            bucket = buckets.get(key)
            if bucket is None:
                bucket = {
                    **info,
                    "molecules": set(),
                    "sources": set(),
                    "nearest_distance": math.inf,
                }
                buckets[key] = bucket
            sources = item.get("sources") or [item.get("source")]
            bucket["sources"].update(str(source) for source in sources if source)
            distance = _number(item.get("distance"))
            if distance is not None:
                bucket["nearest_distance"] = min(bucket["nearest_distance"], distance)
            if key not in seen:
                bucket["molecules"].add(molecule)
                seen.add(key)

    rows: list[dict[str, Any]] = []
    for bucket in buckets.values():
        count = len(bucket["molecules"])
        share = count / used if used else 0.0
        if share >= KNOWLEDGE_SHARED:
            tier = "shared"
        elif share >= KNOWLEDGE_RECURRENT:
            tier = "recurrent"
        else:
            tier = "individual"
        nearest = bucket["nearest_distance"]
        rows.append(
            {
                "chain": bucket["chain"],
                "residue_number": bucket["residue_number"],
                "insertion_code": bucket["insertion_code"],
                "resname": bucket["resname"],
                "label": bucket["label"],
                "kind": bucket["kind"],
                "poses": count,
                "share": round(share, 4),
                "sources": sorted(bucket["sources"]),
                "nearest_distance": (
                    None if nearest == math.inf else round(float(nearest), 2)
                ),
                "prevalence_class": tier,
            }
        )
    rows.sort(
        key=lambda item: (
            -int(item["poses"]),
            item["nearest_distance"] if item["nearest_distance"] is not None else math.inf,
            str(item["label"]),
            str(item["kind"]),
        )
    )
    return rows


def _functional_group_by_atom(mol: Any) -> dict[int, str]:
    from rdkit import Chem

    labels: dict[int, str] = {}
    for name, smarts in _FUNCTIONAL_GROUP_SMARTS:
        pattern = Chem.MolFromSmarts(smarts)
        if pattern is None:
            continue
        for match in mol.GetSubstructMatches(pattern):
            for index in match:
                labels.setdefault(int(index), name)
    return labels


def _knowledge_chemistry(entry: Mapping[str, Any]) -> dict[str, Any]:
    """从 SMILES 或配体坐标推规范配体身份、骨架与原子官能团。"""
    unavailable = {
        "available": False,
        "ligand_identity": "",
        "scaffold": "",
        "functional_groups": None,
    }
    heavy_names = [
        atom.name.strip()
        for atom in entry["ligand_document"].atoms
        if pdbtext.is_heavy(atom)
    ]
    if not heavy_names:
        return unavailable
    from rdkit import Chem
    from rdkit.Chem.Scaffolds import MurckoScaffold

    smiles = str(entry.get("ligand_smiles") or "").strip()
    mol = Chem.MolFromSmiles(smiles) if smiles else None
    if mol is None:
        try:
            mol = Chem.MolFromPDBBlock(
                str(entry.get("ligand_text") or ""), sanitize=True, removeHs=True
            )
        except Exception:
            mol = None
    if mol is None:
        return unavailable
    heavy_atoms = [atom for atom in mol.GetAtoms() if atom.GetAtomicNum() > 1]
    if len(heavy_atoms) != len(heavy_names):
        return unavailable
    groups = _functional_group_by_atom(mol)
    functional_groups: dict[str, str] = {}
    for index, name in enumerate(heavy_names):
        key = name.upper()
        if key not in functional_groups:
            functional_groups[key] = groups.get(int(heavy_atoms[index].GetIdx()), "其他")
    canonical = Chem.MolToSmiles(mol, canonical=True)
    scaffold_mol = MurckoScaffold.GetScaffoldForMol(mol)
    scaffold = (
        Chem.MolToSmiles(scaffold_mol, canonical=True)
        if scaffold_mol.GetNumAtoms() > 0
        else "无环"
    )
    return {
        "available": True,
        "ligand_identity": canonical,
        "scaffold": scaffold,
        "functional_groups": functional_groups,
    }


def _knowledge_source_interactions(
    entry: Mapping[str, Any], chemistry: Mapping[str, Any]
) -> list[dict[str, Any]]:
    groups = chemistry.get("functional_groups")
    buckets: dict[tuple[str, str, str, str, str, str], dict[str, Any]] = {}
    for item in entry["records"]:
        parsed = _interaction_identity(item)
        if parsed is None:
            continue
        key, info = parsed
        ligand_atom = str(item.get("ligand_atom") or "").strip()
        bucket_key = (*key, ligand_atom)
        bucket = buckets.get(bucket_key)
        if bucket is None:
            bucket = {
                **info,
                "sources": set(),
                "nearest_distance": math.inf,
                "ligand_atom": ligand_atom or "unavailable",
                "functional_group": (
                    str(groups.get(ligand_atom.upper(), "其他"))
                    if groups is not None and ligand_atom
                    else "unavailable"
                ),
            }
            buckets[bucket_key] = bucket
        sources = item.get("sources") or [item.get("source")]
        bucket["sources"].update(str(source) for source in sources if source)
        distance = _number(item.get("distance"))
        if distance is not None:
            bucket["nearest_distance"] = min(bucket["nearest_distance"], distance)
    rows: list[dict[str, Any]] = []
    for bucket in buckets.values():
        nearest = bucket["nearest_distance"]
        rows.append(
            {
                "chain": bucket["chain"],
                "residue_number": bucket["residue_number"],
                "insertion_code": bucket["insertion_code"],
                "resname": bucket["resname"],
                "label": bucket["label"],
                "kind": bucket["kind"],
                "sources": sorted(bucket["sources"]),
                "nearest_distance": (
                    None if nearest == math.inf else round(float(nearest), 2)
                ),
                "ligand_atom": bucket["ligand_atom"],
                "functional_group": bucket["functional_group"],
            }
        )
    rows.sort(
        key=lambda item: (
            str(item["label"]),
            str(item["kind"]),
            str(item["ligand_atom"]),
        )
    )
    return rows


def _knowledge_feature_key(item: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(item["chain"]),
        str(item["residue_number"]),
        str(item["insertion_code"]),
        str(item["resname"]),
        str(item["kind"]),
    )


def _knowledge_coverage(
    entries: Sequence[Mapping[str, Any]],
    rows: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """结构、配体、骨架三种分母的覆盖率；缺化学信息时后两种标不可用。"""
    total = len(entries)
    structure_keys = [str(entry.get("structure") or "") for entry in entries]
    ligand_available = all(
        bool((entry.get("chemistry") or {}).get("available")) for entry in entries
    )
    ligand_keys = [
        str((entry.get("chemistry") or {}).get("ligand_identity") or "")
        for entry in entries
    ]
    scaffold_keys = [
        str((entry.get("chemistry") or {}).get("scaffold") or "")
        for entry in entries
    ]
    structures = sorted(set(structure_keys))
    ligands = sorted(set(ligand_keys)) if ligand_available else []
    scaffolds = sorted(set(scaffold_keys)) if ligand_available else []

    def duplicate_groups(keys: Sequence[str]) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for key in keys:
            if key:
                counts[key] = counts.get(key, 0) + 1
        found = [
            {"identity": key, "count": count}
            for key, count in sorted(counts.items())
            if count > 1
        ]
        return found[:MAX_IDS_SHOWN]

    def summary(
        keys: Sequence[str], *, available: bool, identity_label: str
    ) -> dict[str, Any]:
        unique = sorted(set(key for key in keys if key)) if available else []
        return {
            "available": available,
            "identity": identity_label,
            "total": total if available else None,
            "unique": len(unique) if available else None,
            "duplicates": (total - len(unique)) if available else None,
            "duplicate_groups": duplicate_groups(keys) if available else [],
        }

    coverage = {
        "structure": summary(
            structure_keys, available=True, identity_label="receptor_handle"
        ),
        "ligand": summary(
            ligand_keys,
            available=ligand_available,
            identity_label="canonical_smiles" if ligand_available else "unavailable",
        ),
        "scaffold": summary(
            scaffold_keys,
            available=ligand_available,
            identity_label="murcko_scaffold" if ligand_available else "unavailable",
        ),
    }

    entry_sets: list[set[tuple[str, str, str, str, str]]] = []
    for entry in entries:
        features: set[tuple[str, str, str, str, str]] = set()
        for item in entry.get("source_interactions") or []:
            features.add(_knowledge_feature_key(item))
        entry_sets.append(features)

    def count_units(
        feature: tuple[str, str, str, str, str],
        keys: Sequence[str],
        *,
        available: bool,
    ) -> tuple[int | None, float | None]:
        if not available:
            return None, None
        units = sorted(set(keys))
        if not units:
            return 0, 0.0
        covered: set[str] = set()
        for index, (entry, features) in enumerate(zip(entries, entry_sets)):
            if feature not in features:
                continue
            covered.add(keys[index])
        count = len(covered)
        return count, round(count / len(units), 4)

    updated: list[dict[str, Any]] = []
    for row in rows:
        feature = _knowledge_feature_key(row)
        structure_count, structure_share = count_units(
            feature, structure_keys, available=True
        )
        ligand_count, ligand_share = count_units(
            feature, ligand_keys, available=ligand_available
        )
        scaffold_count, scaffold_share = count_units(
            feature, scaffold_keys, available=ligand_available
        )
        updated.append(
            {
                **row,
                "structure_units": structure_count,
                "structure_share": structure_share,
                "ligand_units": ligand_count,
                "ligand_share": ligand_share,
                "scaffold_units": scaffold_count,
                "scaffold_share": scaffold_share,
            }
        )
    return coverage, updated


def _knowledge_matrix(
    entries: Sequence[Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    columns: list[dict[str, Any]] = []
    for entry in entries:
        column: dict[str, Any] = {
            "key": str(entry["key"]),
            "handle": str(entry.get("handle") or ""),
            "kind": str(entry.get("kind") or ""),
            "evidence_class": str(entry.get("evidence_class") or ""),
            "plip_ok": bool(entry.get("plip_ok")),
        }
        if entry.get("kind") == "cocrystal":
            column["ligand_label"] = str(entry.get("ligand_label") or "")
        else:
            column["molecule"] = str(entry.get("molecule") or "")
        columns.append(column)
    entry_sets: list[set[tuple[str, str, str, str, str]]] = []
    for entry in entries:
        features: set[tuple[str, str, str, str, str]] = set()
        for item in entry.get("source_interactions") or []:
            features.add(_knowledge_feature_key(item))
        entry_sets.append(features)
    matrix_rows: list[dict[str, Any]] = []
    for row in rows:
        feature = _knowledge_feature_key(row)
        cells: list[str] = []
        for entry, features in zip(entries, entry_sets):
            if feature in features:
                cells.append("present")
            elif not entry.get("plip_ok") and str(row["kind"]) != "hydrogen-bond":
                cells.append("unavailable")
            else:
                cells.append("absent")
        matrix_rows.append(
            {
                "label": row["label"],
                "kind": row["kind"],
                "chain": row["chain"],
                "residue_number": row["residue_number"],
                "insertion_code": row["insertion_code"],
                "resname": row["resname"],
                "cells": cells,
            }
        )
    return {
        "columns": columns,
        "rows": matrix_rows,
        "total_columns": len(columns),
        "total_rows": len(matrix_rows),
    }


def _knowledge_matrix_text(
    matrix: Mapping[str, Any],
    *,
    top: int,
    handle: str,
) -> list[str]:
    rows = list(matrix.get("rows") or [])
    columns = list(matrix.get("columns") or [])
    if not rows or not columns:
        return ["特征矩阵：没有可显示的特征。"]
    shown_columns = columns[:KNOWLEDGE_MATRIX_COLUMNS]
    lines = ["特征矩阵（+ 有，. 无，? 未算成）："]
    headers: list[str] = []
    for index, column in enumerate(shown_columns, start=1):
        label = str(
            column.get("molecule")
            or column.get("ligand_label")
            or column.get("key")
            or ""
        )
        if len(label) > 12:
            label = label[:11] + "…"
        headers.append(f"{index}:{label}")
    lines.append(
        "特征                     " + "  ".join(f"{header:<12}" for header in headers)
    )
    symbols = {"present": "+", "absent": ".", "unavailable": "?"}
    for row in rows[:top]:
        label = f"{row.get('label')} {row.get('kind')}"
        cells = [
            symbols.get(str(cell), "?")
            for cell in (row.get("cells") or [])[: len(shown_columns)]
        ]
        lines.append(
            f"  {label:<26}" + "  ".join(f"{cell:<12}" for cell in cells)
        )
    if len(rows) > top:
        lines.append(
            f"  ……另有 {len(rows) - top} 个特征未显示（调大 top 或看产物 {handle}）。"
        )
    if len(columns) > len(shown_columns):
        lines.append(
            f"另有 {len(columns) - len(shown_columns)} 个复合物列未显示，"
            f"完整矩阵见产物 {handle} 的 feature_matrix。"
        )
    return lines


def _knowledge_comparability(
    ledger: SessionLedger,
    group_payloads: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """跨实验结构汇总前判断可比性：用残基对应与口袋/整链叠合。"""
    from . import pose_compare, pose_resolver

    handles: list[str] = []
    for group in group_payloads:
        if group.get("evidence_class") != KNOWLEDGE_COCRYSTAL:
            continue
        receptor = str(group.get("receptor") or "")
        if receptor and receptor not in handles:
            handles.append(receptor)
    if len(handles) < 2:
        return []
    poses: dict[str, Any] = {}
    for handle in handles:
        try:
            poses[handle] = pose_resolver.resolve_pose(
                ledger, None, pose_resolver.PoseRef(source=handle)
            )
        except ToolError as error:
            poses[handle] = str(error)
    found: list[dict[str, Any]] = []
    for index, first in enumerate(handles):
        for second in handles[index + 1 :]:
            pose_a = poses.get(first)
            pose_b = poses.get(second)
            if not hasattr(pose_a, "ligand_atoms") or not hasattr(
                pose_b, "ligand_atoms"
            ):
                found.append(
                    {
                        "a": first,
                        "b": second,
                        "comparable": False,
                        "mode": "unavailable",
                        "reasons": ["位姿解析失败，无法判断可比性"],
                    }
                )
                continue
            result = pose_compare.assess_comparability(pose_a, pose_b)
            found.append(
                {
                    "a": first,
                    "b": second,
                    "comparable": bool(result.get("comparable")),
                    "mode": str(result.get("mode") or ""),
                    "reasons": list(result.get("reasons") or []),
                }
            )
    return found


def _knowledge_text(
    rows: Sequence[dict[str, Any]],
    *,
    used: int,
    skipped: int,
    plip_ok: int,
    plip_failed: int,
    plip_reasons: Sequence[str],
    top: int,
    sample_warning: str,
    kind_labels: dict[str, str],
    evidence_class: str,
    heading: str = "",
    matrix_lines: Sequence[str] = (),
) -> str:
    unit = "配体" if evidence_class == KNOWLEDGE_COCRYSTAL else "位姿"
    lines: list[str] = []
    if heading:
        lines.append(heading)
    if sample_warning:
        lines.append(f"说明：{sample_warning}")
    if rows:
        leader = rows[0]
        label = kind_labels.get(str(leader["kind"]), str(leader["kind"]))
        percent = float(leader["share"]) * 100
        lines.append(
            f"结论：{used} 个可用{unit}里，{leader['label']} 的 {label} "
            f"出现 {leader['poses']}/{used} 次（{percent:.0f}%）。"
        )
    else:
        lines.append(f"结论：{used} 个可用{unit}里没有识别到相互作用。")
    if evidence_class == KNOWLEDGE_COCRYSTAL:
        lines.append(
            "口径：每份共晶结构取产物里记录的配体；分母是成功解析的配体数；"
            "同一配体同类作用只计一次；来源 geometry 与 plip 合并，不重复计数。"
        )
    else:
        lines.append(
            "口径：每个分子取对接产物里记录的一条位姿；分母是成功解析的位姿数；"
            "同一分子内同类作用只计一次；来源 geometry 与 plip 合并，不重复计数。"
        )
    if skipped:
        lines.append(f"跳过 {skipped} 条缺{unit}的分子（不计入分母）。")
    if plip_failed:
        lines.append(
            f"PLIP：{plip_ok} 个{unit}算成，{plip_failed} 个没算成。"
            + (f"首个原因：{plip_reasons[0]}" if plip_reasons else "")
        )
    elif used:
        lines.append(f"PLIP：{plip_ok} 个{unit}都算成。")

    if rows:
        lines.append("残基              作用          出现      最近距离   来源")
        for item in rows[:top]:
            label = kind_labels.get(str(item["kind"]), str(item["kind"]))
            nearest = item["nearest_distance"]
            distance = f"{float(nearest):6.2f} Å" if nearest is not None else "  未知"
            sources = "+".join(item["sources"]) or "未知"
            lines.append(
                f"  {str(item['label']):<16}{label:<12}"
                f"{item['poses']:>3}/{used:<5}{distance}   {sources}"
            )
        if len(rows) > top:
            lines.append(f"  ……另有 {len(rows) - top} 条未显示（调大 top 再看）")
    if matrix_lines:
        lines.extend(matrix_lines)
    if plip_failed:
        lines.append(
            f"边界：PLIP 没算成的{unit}上，盐桥、π 堆积、疏水、卤键、水桥与金属配位可能缺失；"
            "几何氢键仍然计算。"
        )
    if evidence_class == KNOWLEDGE_COCRYSTAL:
        lines.append(
            "边界：共晶结构里的相互作用是实验观察，但只覆盖这些结构里的配体；"
            "不等于对所有配体的机制或结合能贡献。"
        )
    else:
        lines.append(
            "边界：共同相互作用只是当前对接结果中的频率描述，"
            "不等于结合机制、关键残基或结合能贡献；"
            "因果判断需要共晶结构、活性数据或突变实验。"
        )
    return "\n".join(lines)


def _knowledge_handles(
    raw: Any, label: str
) -> tuple[list[str], ToolResult | None]:
    if raw is None:
        return [], None
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("[") and text.endswith("]"):
            # 部分模型会把数组参数序列化成 JSON 字符串；这里解开再按数组校验，
            # 避免同一份调用因为传输形态反复报非法 handle。
            try:
                decoded = json.loads(text)
            except json.JSONDecodeError:
                decoded = None
            if isinstance(decoded, list):
                raw = decoded
            else:
                return [], ToolResult(
                    output=f"{label} 要写成 handle 或 handle 数组。", failed=True
                )
        else:
            return ([text] if text else []), None
    if not isinstance(raw, (list, tuple)):
        return [], ToolResult(
            output=f"{label} 要写成 handle 或 handle 数组。", failed=True
        )
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return [], ToolResult(
                output=f"{label} 里每一项都要是非空 handle。", failed=True
            )
        out.append(item.strip())
    return out, None


def _knowledge_molecules(raw: Any) -> tuple[list[str] | None, ToolResult | None]:
    if raw is None:
        return None, None
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("[") and text.endswith("]"):
            try:
                decoded = json.loads(text)
            except json.JSONDecodeError:
                decoded = None
            if isinstance(decoded, list):
                raw = decoded
            else:
                return None, ToolResult(
                    output="molecules 要写成 id 的数组，不能是一段字符串。",
                    failed=True,
                )
        else:
            return None, ToolResult(
                output="molecules 要写成 id 的数组，不能是一段字符串。", failed=True
            )
    if not isinstance(raw, (list, tuple)):
        return None, ToolResult(output="molecules 要写成 id 的数组。", failed=True)
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return None, ToolResult(
                output="molecules 里每一项都要是非空 id。", failed=True
            )
        text = item.strip()
        if text not in out:
            out.append(text)
    return out, None


def _knowledge_group(
    groups: dict[tuple[str, str], dict[str, Any]],
    evidence_class: str,
    receptor: str,
) -> dict[str, Any]:
    key = (evidence_class, receptor)
    group = groups.get(key)
    if group is None:
        group = {
            "evidence_class": evidence_class,
            "receptor": receptor,
            "sources": [],
            "source_fingerprints": [],
            "ligand_labels": [],
            "entries": [],
            "requested": 0,
            "skipped": 0,
            "plip_ok": 0,
            "plip_failed": 0,
            "plip_reasons": [],
        }
        groups[key] = group
    return group


def _knowledge_heading(group: Mapping[str, Any]) -> str:
    label = "共晶结构" if group["evidence_class"] == KNOWLEDGE_COCRYSTAL else "对接预测"
    return f"分组：{label} · {group['receptor']}"


class InteractionKnowledgeTool(Tool):
    """把一批位姿或共晶配体的相互作用按残基与作用类型汇总成可复用的产物。"""

    spec = ToolSpec(
        name="interaction_knowledge",
        description=(
            "这一批位姿或共晶配体里，哪些残基以什么方式反复参与？\n"
            "输入：docking 填一份或多份对接产物；cocrystal 填带 ligand.pdb 的受体；"
            "molecules 只筛对接 id；cutoff 是接触判据；top 控制文本行数。\n"
            "输出：按证据类别与受体分组的残基覆盖率（结构、配体、骨架三种分母）、"
            "来源与最近距离，以及复合物 × 特征矩阵；登记为 interaction_knowledge 产物并返回 handle。\n"
            "边界：对接位姿标 prediction，共晶配体标 experimental_structure，两组不合并覆盖率；"
            "每个分子只取一条记录位姿；共同相互作用不等于结合机制或结合能贡献。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": "一份或多份对接产物 handle；与 cocrystal 至少给一个",
                },
                "cocrystal": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "带共晶配体的受体 handle；从产物里的 ligand.pdb 提取相互作用",
                },
                "molecules": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "只汇总这些对接分子 id；省略时汇总全部结果",
                },
                "cutoff": {
                    "type": "number",
                    "description": (
                        f"接触判据（埃），默认 {CONTACT_CUTOFF:g}，"
                        f"范围 {MIN_CONTACT_CUTOFF:g}–{MAX_CONTACT_CUTOFF:g}"
                    ),
                },
                "top": {
                    "type": "integer",
                    "description": (
                        f"文本最多列几条，默认 {DEFAULT_CONTACT_MAP_ROWS}，"
                        f"上限 {MAX_CONTACT_MAP_ROWS}"
                    ),
                },
                "name": {
                    "type": "string",
                    "description": "可选显示名，不影响产物复用",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：interaction_knowledge 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        try:
            cutoff = _number_argument(
                arguments, "cutoff", CONTACT_CUTOFF, MIN_CONTACT_CUTOFF, MAX_CONTACT_CUTOFF
            )
            top = _int_argument(
                arguments, "top", DEFAULT_CONTACT_MAP_ROWS, 1, MAX_CONTACT_MAP_ROWS
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        raw_docking = arguments.get("docking")
        dockings, failure = _knowledge_handles(raw_docking, "docking")
        if failure is not None:
            return failure
        cocrystals, failure = _knowledge_handles(arguments.get("cocrystal"), "cocrystal")
        if failure is not None:
            return failure
        dockings = list(dict.fromkeys(dockings))
        cocrystals = list(dict.fromkeys(cocrystals))
        if not dockings and not cocrystals:
            return ToolResult(
                output=(
                    "缺少参数 docking 或 cocrystal。"
                    "先 registry 看清有哪份对接产物或带配体的受体。"
                ),
                failed=True,
            )

        selected_molecules, failure = _knowledge_molecules(arguments.get("molecules"))
        if failure is not None:
            return failure

        from . import interactions as interaction_module

        groups: dict[tuple[str, str], dict[str, Any]] = {}
        receptors: dict[str, dict[str, str]] = {}
        docking_records: list[dict[str, str]] = []
        cocrystal_records: list[dict[str, str]] = []
        available: dict[str, list[str]] = {}
        requested_by_handle: dict[str, list[str]] = {}

        def remember_receptor(entry: Any) -> None:
            handle = str(entry.handle)
            if handle not in receptors:
                receptors[handle] = {
                    "handle": handle,
                    "fingerprint": str(entry.fingerprint or ""),
                }

        for handle in dockings:
            entry, failure = _docking_entry(
                ledger, {"docking": handle}, tool_name="interaction_knowledge"
            )
            if failure is not None:
                return failure
            try:
                manifest = _read_manifest(entry, docking.MANIFEST_FILE)
            except ToolError as error:
                return ToolResult(output=str(error), failed=True)
            receptor, failure = _receptor_of(ledger, entry, manifest)
            if failure is not None:
                return failure
            remember_receptor(receptor.entry)

            results = manifest.get("results") or []
            by_id = {str(item.get("id") or ""): item for item in results}
            available[str(entry.handle)] = list(by_id)
            if not by_id:
                return ToolResult(
                    output=f"{entry.handle} 里没有可汇总的分子。", failed=True
                )
            if selected_molecules is None:
                ids = list(by_id)
            else:
                ids = [item for item in selected_molecules if item in by_id]
            requested_by_handle[str(entry.handle)] = ids
            if not ids:
                continue

            docking_records.append(
                {
                    "handle": str(entry.handle),
                    "fingerprint": str(entry.fingerprint or ""),
                }
            )
            group = _knowledge_group(
                groups, KNOWLEDGE_PREDICTION, str(receptor.entry.handle)
            )
            group["sources"].append(str(entry.handle))
            group["source_fingerprints"].append(str(entry.fingerprint or ""))
            group["requested"] += len(ids)
            for molecule in ids:
                record = by_id[molecule]
                relative = str(record.get("pose_pdb") or "").strip()
                if not relative:
                    group["skipped"] += 1
                    continue
                pose_path = Path(str(entry.path)) / relative
                try:
                    pose_text = pose_path.read_text(encoding="utf-8")
                    document = pdbtext.parse(pose_text)
                except (OSError, pdbtext.PdbEditError):
                    group["skipped"] += 1
                    continue
                if not any(pdbtext.is_heavy(atom) for atom in document.atoms):
                    group["skipped"] += 1
                    continue
                result = interaction_module.compute(
                    receptor.text,
                    pose_text,
                    cutoff=cutoff,
                    want_hbond=True,
                    want_plip=True,
                )
                group["entries"].append(
                    {
                        "key": f"{entry.handle}:{molecule}",
                        "handle": str(entry.handle),
                        "kind": "docking",
                        "molecule": molecule,
                        "evidence_class": KNOWLEDGE_PREDICTION,
                        "structure": str(receptor.entry.handle),
                        "records": result.interactions,
                        "plip_ok": not result.plip_reason,
                        "plip_reason": result.plip_reason,
                        "ligand_smiles": str(record.get("smiles") or "").strip(),
                        "ligand_text": pose_text,
                        "ligand_document": document,
                    }
                )
                if result.plip_reason:
                    group["plip_failed"] += 1
                    if result.plip_reason not in group["plip_reasons"]:
                        group["plip_reasons"].append(result.plip_reason)
                else:
                    group["plip_ok"] += 1

        if selected_molecules is not None:
            found = {
                molecule
                for ids in requested_by_handle.values()
                for molecule in ids
            }
            missing = [item for item in selected_molecules if item not in found]
            if missing:
                shown: list[str] = []
                for ids in available.values():
                    for item in ids:
                        if item not in shown:
                            shown.append(item)
                listing = (
                    "、".join(shown[:MAX_IDS_SHOWN])
                    if shown
                    else "（这些产物里一条结果都没有）"
                )
                label = "、".join(dockings)
                return ToolResult(
                    output=(
                        f"{label} 里没有 id 为 {'、'.join(missing)} 的分子。"
                        f"可用的 id：{listing}"
                        + ("……" if len(shown) > MAX_IDS_SHOWN else "")
                    ),
                    failed=True,
                )

        for handle in cocrystals:
            try:
                entry = ledger.get(handle)
                expect_handle(entry, ReceptorHandle, "cocrystal")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            coordinate = export._receptor_coordinate(entry)
            if coordinate is None:
                return ToolResult(
                    output=f"{entry.handle} 找不到坐标文件（准备产物不完整？）",
                    failed=True,
                )
            meta = entry.meta or {}
            ligand_relative = str(meta.get("ligand_file") or "").strip()
            if not ligand_relative:
                return ToolResult(
                    output=(
                        f"{entry.handle} 没有共晶配体。"
                        "先准备一份保留共晶配体的受体，再用它的 handle。"
                    ),
                    failed=True,
                )
            ligand_path = Path(str(entry.path)) / ligand_relative
            try:
                ligand_text = ligand_path.read_text(encoding="utf-8")
                ligand_document = pdbtext.parse(ligand_text)
                receptor_text = coordinate.read_text(encoding="utf-8")
            except (OSError, pdbtext.PdbEditError) as error:
                return ToolResult(
                    output=f"读 {entry.handle} 的坐标或配体失败：{error}", failed=True
                )
            if not any(pdbtext.is_heavy(atom) for atom in ligand_document.atoms):
                return ToolResult(
                    output=f"{entry.handle} 的共晶配体里没有重原子。", failed=True
                )

            remember_receptor(entry)
            cocrystal_records.append(
                {
                    "handle": str(entry.handle),
                    "fingerprint": str(entry.fingerprint or ""),
                }
            )
            group = _knowledge_group(
                groups, KNOWLEDGE_COCRYSTAL, str(entry.handle)
            )
            group["sources"].append(str(entry.handle))
            group["source_fingerprints"].append(str(entry.fingerprint or ""))
            label = str(meta.get("ligand_label") or ligand_relative)
            if label not in group["ligand_labels"]:
                group["ligand_labels"].append(label)
            group["requested"] += 1
            result = interaction_module.compute(
                receptor_text,
                ligand_text,
                cutoff=cutoff,
                want_hbond=True,
                want_plip=True,
            )
            group["entries"].append(
                {
                    "key": f"{entry.handle}:{label}",
                    "handle": str(entry.handle),
                    "kind": "cocrystal",
                    "ligand_label": label,
                    "evidence_class": KNOWLEDGE_COCRYSTAL,
                    "structure": str(entry.handle),
                    "records": result.interactions,
                    "plip_ok": not result.plip_reason,
                    "plip_reason": result.plip_reason,
                    "ligand_smiles": str(
                        meta.get("ligand_smiles") or meta.get("smiles") or ""
                    ).strip(),
                    "ligand_text": ligand_text,
                    "ligand_document": ligand_document,
                }
            )
            if result.plip_reason:
                group["plip_failed"] += 1
                if result.plip_reason not in group["plip_reasons"]:
                    group["plip_reasons"].append(result.plip_reason)
            else:
                group["plip_ok"] += 1

        if not groups:
            return ToolResult(
                output="没有可汇总的来源（分子筛选后没有剩下任何位姿）。",
                failed=True,
            )
        for group in groups.values():
            if group["entries"]:
                continue
            cocrystal = group["evidence_class"] == KNOWLEDGE_COCRYSTAL
            unit = "配体" if cocrystal else "位姿"
            detail = (
                "全部缺配体或配体里没有重原子"
                if cocrystal
                else "全部缺位姿文件或位姿里没有重原子"
            )
            sources = "、".join(group["sources"])
            return ToolResult(
                output=(
                    f"{sources} 里没有一个能算出相互作用的{unit}（共 "
                    f"{group['requested']} 条，{detail}）。"
                ),
                failed=True,
            )

        kind_labels = {
            str(mol_kind): str(label)
            for mol_kind, label in interaction_module.MOL_KIND.values()
        }
        group_payloads: list[dict[str, Any]] = []
        for _, group in sorted(groups.items()):
            used = len(group["entries"])
            for item in group["entries"]:
                chemistry = _knowledge_chemistry(item)
                item["chemistry"] = chemistry
                item["source_interactions"] = _knowledge_source_interactions(
                    item, chemistry
                )
            rows = _knowledge_rows(group["entries"], used)
            coverage, rows = _knowledge_coverage(group["entries"], rows)
            matrix = _knowledge_matrix(group["entries"], rows)
            entry_details: list[dict[str, Any]] = []
            for item in group["entries"]:
                detail: dict[str, Any] = {
                    "key": item["key"],
                    "handle": item["handle"],
                    "kind": item["kind"],
                    "evidence_class": item["evidence_class"],
                    "plip_ok": item["plip_ok"],
                    "plip_reason": item["plip_reason"],
                    "ligand_chemistry": {
                        "available": item["chemistry"]["available"],
                        "ligand_identity": item["chemistry"]["ligand_identity"],
                        "scaffold": item["chemistry"]["scaffold"],
                    },
                    "interactions": item["source_interactions"],
                }
                if item["kind"] == "cocrystal":
                    detail["ligand_label"] = item["ligand_label"]
                else:
                    detail["molecule"] = item["molecule"]
                entry_details.append(detail)
            unit = "配体" if group["evidence_class"] == KNOWLEDGE_COCRYSTAL else "位姿"
            sample_warning = ""
            if used < KNOWLEDGE_SMALL_SAMPLE:
                sample_warning = (
                    f"可用{unit}只有 {used} 个（少于 {KNOWLEDGE_SMALL_SAMPLE}），"
                    "覆盖率只能当方向参考。"
                )
            limitations: list[str] = []
            if group["plip_failed"]:
                limitations.append(
                    f"PLIP 有 {group['plip_failed']} 个{unit}没算成："
                    "盐桥、π 堆积、疏水、卤键、水桥与金属配位可能缺失；"
                    "几何氢键仍然计算。"
                )
            if group["evidence_class"] == KNOWLEDGE_COCRYSTAL:
                limitations.append(
                    "共晶结构里的相互作用是实验观察，但只覆盖这些结构里的配体；"
                    "不等于对所有配体的机制或结合能贡献。"
                )
            else:
                limitations.append(
                    "共同相互作用只是当前对接结果中的频率描述，"
                    "不等于结合机制、关键残基或结合能贡献；"
                    "因果判断需要共晶结构、活性数据或突变实验。"
                )
            source_pairs = sorted(
                zip(group["sources"], group["source_fingerprints"])
            )
            group_payloads.append(
                {
                    "evidence_class": group["evidence_class"],
                    "receptor": group["receptor"],
                    "sources": [source for source, _ in source_pairs],
                    "sources_detail": [
                        {"handle": source, "fingerprint": fingerprint}
                        for source, fingerprint in source_pairs
                    ],
                    "ligand_labels": group["ligand_labels"],
                    "poses": {
                        "requested": group["requested"],
                        "used": used,
                        "skipped": group["skipped"],
                        "plip_ok": group["plip_ok"],
                        "plip_failed": group["plip_failed"],
                    },
                    "sample_warning": sample_warning,
                    "plip_reasons": group["plip_reasons"],
                    "interactions": rows,
                    "entries": entry_details,
                    "coverage": coverage,
                    "feature_matrix": matrix,
                    "limitations": limitations,
                }
            )

        total_used = sum(item["poses"]["used"] for item in group_payloads)
        total_skipped = sum(item["poses"]["skipped"] for item in group_payloads)
        total_rows = sum(len(item["interactions"]) for item in group_payloads)
        docking_records.sort(key=lambda item: item["handle"])
        cocrystal_records.sort(key=lambda item: item["handle"])
        source_records = docking_records + cocrystal_records
        source_handles = [item["handle"] for item in source_records]
        receptor_handles = sorted(receptors)
        evidence_classes = sorted(
            {str(item["evidence_class"]) for item in group_payloads}
        )
        overall_limitations: list[str] = []
        if len(group_payloads) > 1:
            overall_limitations.append(
                f"这些结果分成 {len(group_payloads)} 组（按证据类别与受体），"
                "覆盖率不跨组相加或合并；比较前先确认组间口径一致。"
            )
        for item in group_payloads:
            for limitation in item["limitations"]:
                if limitation not in overall_limitations:
                    overall_limitations.append(limitation)
        comparability = _knowledge_comparability(ledger, group_payloads)
        if any(not item["comparable"] for item in comparability):
            overall_limitations.append(
                "跨实验结构存在不可比或无法判断的组合，覆盖率仍按组统计，不合并分母。"
            )

        identity = {
            "schema_version": KNOWLEDGE_SCHEMA_VERSION,
            "algorithm_version": KNOWLEDGE_ALGORITHM_VERSION,
            "docking": docking_records,
            "cocrystal": cocrystal_records,
            "receptors": [receptors[handle] for handle in receptor_handles],
            "molecules": sorted(selected_molecules or []),
            "cutoff": cutoff,
        }
        fingerprint = fingerprint_parts(identity)
        input_issues: list[str] = []
        if any(not item["fingerprint"] for item in source_records):
            input_issues.append("部分来源指纹未记录。")
        if any(not receptors[handle]["fingerprint"] for handle in receptor_handles):
            input_issues.append("部分受体指纹未记录。")
        total_plip_failed = sum(
            item["poses"]["plip_failed"] for item in group_payloads
        )
        execution_issues: list[str] = []
        if total_skipped:
            execution_issues.append(f"{total_skipped} 个对象被跳过。")
        if total_plip_failed:
            execution_issues.append(f"PLIP 有 {total_plip_failed} 个对象没算成。")
        result_issues = [
            item["sample_warning"]
            for item in group_payloads
            if item["sample_warning"]
        ]
        quality_block = computation_quality.block(
            input_status="warn" if input_issues else "ok",
            input_issues=input_issues,
            execution_status="warn" if execution_issues else "ok",
            execution_issues=execution_issues,
            result_status="warn" if result_issues else "ok",
            result_issues=result_issues,
            scope="当前位姿或共晶配体集合中的相互作用频率",
            limits=overall_limitations,
        )
        protocol = computation_quality.protocol_signature(
            method="interaction",
            engine="geometry+plip",
            engine_version=str(KNOWLEDGE_ALGORITHM_VERSION),
            receptor_fingerprint=(
                receptors[receptor_handles[0]]["fingerprint"]
                if len(receptor_handles) == 1
                else ""
            ),
            pocket_or_box={"cutoff": cutoff},
            parameter_fingerprint=fingerprint_parts(identity, length=16),
        )
        provenance = computation_quality.provenance(
            parent_handles=source_handles + receptor_handles,
            input_fingerprints=[
                item["fingerprint"] for item in source_records
            ]
            + [
                receptors[handle]["fingerprint"] for handle in receptor_handles
            ],
            shared_pose_refs=[item["handle"] for item in docking_records],
            shared_receptor_refs=[
                receptors[handle]["fingerprint"]
                for handle in receptor_handles
                if receptors[handle]["fingerprint"]
            ],
            derived_from=[item["handle"] for item in source_records],
        )
        diagnostics = {
            "groups": len(group_payloads),
            "requested": sum(
                item["poses"]["requested"] for item in group_payloads
            ),
            "used": total_used,
            "skipped": total_skipped,
            "plip_ok": sum(item["poses"]["plip_ok"] for item in group_payloads),
            "plip_failed": total_plip_failed,
        }
        existing = [
            item
            for item in ledger.find(
                kind="artifact", fingerprint=fingerprint, include_archived=True
            )
            if str((item.meta or {}).get("kind") or "") == "interaction_knowledge"
            and item.path is not None
            and products.has_product(Path(str(item.path)), (KNOWLEDGE_FILE, PARAMS_FILE))
        ]
        if existing:
            artifact = existing[0]
            try:
                stored_quality = bool(
                    _read_manifest(artifact, KNOWLEDGE_FILE).get("quality")
                )
            except ToolError:
                stored_quality = False
        else:
            stored_quality = True
            target, reused = products.content_dir(
                knowledge_dir(),
                "interactions",
                identity,
                (KNOWLEDGE_FILE, PARAMS_FILE),
            )
            if not reused:
                payload: dict[str, Any] = {
                    "schema_version": KNOWLEDGE_SCHEMA_VERSION,
                    "algorithm_version": KNOWLEDGE_ALGORITHM_VERSION,
                    "created_at": time.time(),
                    "sources": {
                        "docking": docking_records,
                        "cocrystal": cocrystal_records,
                    },
                    "receptors": [receptors[handle] for handle in receptor_handles],
                    "evidence_classes": evidence_classes,
                    "cutoff": cutoff,
                    "groups": group_payloads,
                    "comparability": comparability,
                    "limitations": overall_limitations,
                    "protocol": protocol,
                    "provenance": provenance,
                    "quality": quality_block,
                    "diagnostics": diagnostics,
                }
                if len(group_payloads) == 1:
                    item = group_payloads[0]
                    payload.update(
                        {
                            "source": {
                                "evidence_class": item["evidence_class"],
                                "receptor": item["receptor"],
                                "sources": item["sources"],
                            },
                            "poses": item["poses"],
                            "sample_warning": item["sample_warning"],
                            "interactions": item["interactions"],
                            "entries": item["entries"],
                            "coverage": item["coverage"],
                            "feature_matrix": item["feature_matrix"],
                        }
                    )
                products.write_json_atomic(target / KNOWLEDGE_FILE, payload)
                products.write_json_atomic(target / PARAMS_FILE, identity)
            artifact_meta = {
                "kind": "interaction_knowledge",
                "source": source_handles[0] if len(source_handles) == 1 else "",
                "sources": source_handles,
                "receptor": (
                    receptor_handles[0] if len(receptor_handles) == 1 else ""
                ),
                "receptors": receptor_handles,
                "evidence_class": (
                    evidence_classes[0] if len(evidence_classes) == 1 else "mixed"
                ),
                "evidence_classes": evidence_classes,
                "algorithm_version": KNOWLEDGE_ALGORITHM_VERSION,
                "poses": total_used,
                "skipped": total_skipped,
                "interactions": total_rows,
                "groups": len(group_payloads),
                "cutoff": cutoff,
            }
            if stored_quality:
                artifact_meta["quality"] = computation_quality.meta(quality_block)
            artifact = ledger.add(
                "artifact",
                path=target,
                summary=(
                    f"相互作用知识 · {len(group_payloads)} 组 · "
                    f"{total_used} 个对象"
                ),
                fingerprint=fingerprint,
                parents=tuple(dict.fromkeys(source_handles + receptor_handles)),
                meta=artifact_meta,
            )

        texts: list[str] = []
        for item in group_payloads:
            texts.append(
                _knowledge_text(
                    item["interactions"],
                    used=item["poses"]["used"],
                    skipped=item["poses"]["skipped"],
                    plip_ok=item["poses"]["plip_ok"],
                    plip_failed=item["poses"]["plip_failed"],
                    plip_reasons=item["plip_reasons"],
                    top=top,
                    sample_warning=item["sample_warning"],
                    kind_labels=kind_labels,
                    evidence_class=str(item["evidence_class"]),
                    heading=_knowledge_heading(item) if len(group_payloads) > 1 else "",
                    matrix_lines=_knowledge_matrix_text(
                        item["feature_matrix"],
                        top=top,
                        handle=str(artifact.handle),
                    ),
                )
            )
        output = "\n\n".join(texts)
        if comparability:
            comparability_lines = [
                "跨实验结构可比性判断如下，覆盖率仍按组统计，不合并分母："
            ]
            for item in comparability:
                status = "可比" if item["comparable"] else "不可比"
                reason = (
                    "；" + "；".join(str(text) for text in item["reasons"])
                    if item["reasons"]
                    else ""
                )
                comparability_lines.append(
                    f"  {item['a']} vs {item['b']}：{status}（{item['mode']}）{reason}"
                )
            output = "\n".join(comparability_lines) + "\n\n" + output
        if len(group_payloads) > 1:
            output = (
                f"共 {len(group_payloads)} 组来源，按证据类别与受体分开统计，"
                "覆盖率不跨组合并。\n\n" + output
            )
        if computation_quality.overall_status(quality_block) != "ok":
            output += "\n\n" + computation_quality.summary(quality_block)
        return ToolResult(
            output=output,
            meta={
                "handle": str(artifact.handle),
                "artifact": str(artifact.handle),
                "poses": total_used,
                "skipped": total_skipped,
                "interactions": total_rows,
                "groups": len(group_payloads),
                "evidence_classes": evidence_classes,
                "cutoff": cutoff,
                "algorithm_version": KNOWLEDGE_ALGORITHM_VERSION,
            },
        )


# ---------------------------------------------------------------------------
# 计算比较：来源关系、候选覆盖与名次一致性
# ---------------------------------------------------------------------------
COMPARISON_FILE = "comparison.json"
COMPARISON_SCHEMA_VERSION = 1
COMPARISON_ALGORITHM_VERSION = 1
COMPARISON_FOCUS = ("binding_mode", "ranking", "affinity", "interaction", "protocol")
COMPARISON_MAX_QUESTION = 500
COMPARISON_MAX_TOP = 50
COMPARISON_TOP_AGREEMENT = 10
RELATION_PRIORITY = (
    "derived_from",
    "same_input",
    "same_protocol",
    "shared_input",
    "independent_method",
    "unknown",
)
RELATION_LABELS = {
    "derived_from": "派生",
    "same_input": "同一输入",
    "same_protocol": "同一协议",
    "shared_input": "部分共享输入",
    "independent_method": "独立方法",
    "unknown": "来源不明",
}


def computations_dir() -> Path:
    """计算比较产物目录。判据里替换它，避免写到真实用户目录。"""
    return config_home() / "computations"


@dataclass(frozen=True)
class _ComparisonSource:
    handle: str
    kind: str
    higher_is_better: bool | None
    records: tuple[dict[str, Any], ...]
    protocol: dict[str, Any]
    provenance: dict[str, Any]
    quality: dict[str, Any]
    receptors: tuple[str, ...]

    @property
    def ranking(self) -> bool:
        return self.higher_is_better is not None and bool(self.records)


def _receptor_fingerprints(
    protocol: Mapping[str, Any], provenance: Mapping[str, Any]
) -> tuple[str, ...]:
    found: list[str] = []
    direct = str(protocol.get("receptor_fingerprint") or "").strip()
    if direct:
        found.append(direct)
    for value in provenance.get("shared_receptor_refs") or []:
        text = str(value).strip()
        if text and text not in found:
            found.append(text)
    return tuple(found)


def _protocol_complete(protocol: Mapping[str, Any]) -> bool:
    if not isinstance(protocol, Mapping):
        return False
    method = str(protocol.get("method") or "").strip()
    if method not in computation_quality.REQUIRED_PROTOCOL_FIELDS:
        return False
    return not computation_quality.protocol_gaps(protocol, method)


def _protocol_equivalent(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> bool:
    if not _protocol_complete(left) or not _protocol_complete(right):
        return False
    method = str(left.get("method") or "").strip()
    if method != str(right.get("method") or "").strip():
        return False
    fields = computation_quality.REQUIRED_PROTOCOL_FIELDS.get(method, ())
    return all(left.get(field) == right.get(field) for field in fields)


def _parent_handles(source: _ComparisonSource) -> set[str]:
    values = list(source.provenance.get("derived_from") or [])
    values.extend(source.provenance.get("parent_handles") or [])
    return {str(value) for value in values if str(value)}


def _source_relation(
    left: _ComparisonSource, right: _ComparisonSource
) -> dict[str, Any]:
    relations: list[str] = []
    if right.handle in _parent_handles(left) or left.handle in _parent_handles(right):
        relations.append("derived_from")
    left_inputs = {
        str(value)
        for value in (left.provenance.get("input_fingerprints") or [])
        if str(value)
    }
    right_inputs = {
        str(value)
        for value in (right.provenance.get("input_fingerprints") or [])
        if str(value)
    }
    if left_inputs and left_inputs == right_inputs:
        relations.append("same_input")
    elif left_inputs & right_inputs:
        relations.append("shared_input")
    if "derived_from" not in relations:
        if _protocol_equivalent(left.protocol, right.protocol):
            relations.append("same_protocol")
        elif (
            _protocol_complete(left.protocol)
            and _protocol_complete(right.protocol)
            and left_inputs
            and right_inputs
        ):
            relations.append("independent_method")
    if not relations:
        relations.append("unknown")
    primary = next(
        (name for name in RELATION_PRIORITY if name in relations), "unknown"
    )
    return {
        "left": left.handle,
        "right": right.handle,
        "left_kind": left.kind,
        "right_kind": right.kind,
        "relations": relations,
        "primary": primary,
    }


def _quality_record(quality: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(quality, Mapping) or not quality:
        return {
            "status": "unknown",
            "summary": "没有质量记录。",
            "blocking": False,
        }
    status = computation_quality.overall_status(quality)
    return {
        "status": status,
        "summary": computation_quality.summary(quality),
        "blocking": status == "fail",
    }


def _comparison_gaps(source: _ComparisonSource) -> list[str]:
    gaps: list[str] = []
    if not source.quality:
        gaps.append(
            f"{source.handle} 没有质量记录，结果仍可用，只少一层判断依据。"
        )
    if source.kind in {"docking", "affinity", "interaction"}:
        method = str(source.protocol.get("method") or "").strip()
        missing = computation_quality.protocol_gaps(source.protocol, method)
        if missing:
            gaps.append(f"{source.handle} 的协议缺：{'、'.join(missing)}。")
    missing_provenance = computation_quality.provenance_gaps(source.provenance)
    if missing_provenance:
        gaps.append(f"{source.handle} 的来源缺：{'、'.join(missing_provenance)}。")
    return gaps


def _row_identity(row: CandidateRow) -> str:
    return row.id or row.name or _molecule_key(row.smiles)


def _receptor_match(
    left: _ComparisonSource, right: _ComparisonSource
) -> bool | None:
    if not left.receptors or not right.receptors:
        return None
    return bool(set(left.receptors) & set(right.receptors))


def _pair_candidates(
    left: _ComparisonSource,
    right: _ComparisonSource,
    rows: Sequence[CandidateRow],
    relation: Mapping[str, Any],
    top: int,
) -> dict[str, Any]:
    if not left.ranking or not right.ranking:
        return {
            "left": left.handle,
            "right": right.handle,
            "coverage": None,
            "ranks": None,
            "raw_comparable": False,
            "receptor_match": _receptor_match(left, right),
            "note": "其中一路没有按分子打分的记录，只比较来源关系与质量。",
        }
    left_rows = [row for row in rows if left.handle in row.scores]
    right_rows = [row for row in rows if right.handle in row.scores]
    shared = [
        row
        for row in rows
        if left.handle in row.scores and right.handle in row.scores
    ]
    coverage = {
        "shared": len(shared),
        "left": len(left_rows),
        "right": len(right_rows),
        "left_fraction": (
            round(len(shared) / len(left_rows), 3) if left_rows else None
        ),
        "right_fraction": (
            round(len(shared) / len(right_rows), 3) if right_rows else None
        ),
        "left_only": len(left_rows) - len(shared),
        "right_only": len(right_rows) - len(shared),
    }
    ranks: dict[str, Any] | None = None
    if len(shared) >= 3:
        pairs = [
            (
                float(row.ranks[left.handle]),
                float(row.ranks[right.handle]),
                _row_identity(row),
            )
            for row in shared
        ]
        try:
            rho = statistics.correlation(
                [item[0] for item in pairs], [item[1] for item in pairs]
            )
        except statistics.StatisticsError:
            rho = None
        count = len(pairs)
        top_n = min(COMPARISON_TOP_AGREEMENT, count)
        bottom_cut = max(top_n, math.ceil(count * 0.75))
        left_top = {item[2] for item in pairs if item[0] <= top_n}
        right_top = {item[2] for item in pairs if item[1] <= top_n}
        divergent = [
            item[2]
            for item in pairs
            if (item[0] <= top_n and item[1] > bottom_cut)
            or (item[1] <= top_n and item[0] > bottom_cut)
        ][:top]
        ranks = {
            "count": count,
            "rho": None if rho is None else round(rho, 3),
            "top_overlap": len(left_top & right_top),
            "top_size": top_n,
            "divergent": divergent,
        }
    same_protocol = "same_protocol" in relation.get("relations", ())
    raw_comparable = (
        same_protocol
        and left.higher_is_better == right.higher_is_better
        and "derived_from" not in relation.get("relations", ())
    )
    raw_pairs: list[dict[str, Any]] = []
    if raw_comparable:
        raw_pairs = [
            {
                "id": _row_identity(row),
                "left": row.scores[left.handle],
                "right": row.scores[right.handle],
            }
            for row in shared[:top]
        ]
    return {
        "left": left.handle,
        "right": right.handle,
        "coverage": coverage,
        "ranks": ranks,
        "raw_comparable": raw_comparable,
        "raw_pairs": raw_pairs,
        "receptor_match": _receptor_match(left, right),
        "directions": {
            left.handle: "max" if left.higher_is_better else "min",
            right.handle: "max" if right.higher_is_better else "min",
        },
    }


def _render_comparison(
    *,
    focus: str,
    question: str,
    sources: Sequence[_ComparisonSource],
    relations: Sequence[Mapping[str, Any]],
    pairs: Sequence[Mapping[str, Any]],
    quality: Mapping[str, Mapping[str, Any]],
    gaps: Sequence[str],
    top: int,
) -> str:
    lines = [f"计算比较（关注 {focus}）。"]
    if question:
        lines.append(f"问题：{question}")
    lines.append(
        "来源："
        + "；".join(
            f"{source.handle}（{source.kind}，质量 {quality[source.handle]['status']}）"
            for source in sources
        )
        + "。"
    )
    for relation in relations:
        labels = "、".join(
            f"{name}（{RELATION_LABELS.get(name, name)}）"
            for name in relation["relations"]
        )
        lines.append(
            f"关系：{relation['left']} 与 {relation['right']}：{labels}；"
            f"主关系 {RELATION_LABELS.get(relation['primary'], relation['primary'])}。"
        )
    for pair in pairs:
        coverage = pair.get("coverage")
        if coverage:
            lines.append(
                f"候选：{pair['left']} {coverage['left']} 个、"
                f"{pair['right']} {coverage['right']} 个；"
                f"共有 {coverage['shared']} 个（左侧覆盖 "
                f"{_percent(coverage['left_fraction'])}、右侧覆盖 "
                f"{_percent(coverage['right_fraction'])}），"
                f"只在左侧 {coverage['left_only']} 个、只在右侧 "
                f"{coverage['right_only']} 个。"
            )
        else:
            lines.append(f"候选：{pair.get('note') or '没有可对齐的候选记录。'}")
        ranks = pair.get("ranks")
        if ranks:
            rho = ranks["rho"]
            rho_text = "不给相关系数" if rho is None else f"ρ={rho:+.3f}"
            line = (
                f"名次：共有 {ranks['count']} 个，{rho_text}；"
                f"前 {ranks['top_size']} 重合 {ranks['top_overlap']} 个"
            )
            if ranks["divergent"]:
                line += (
                    "；背离：" + "、".join(ranks["divergent"][:top])
                )
            lines.append(line + "。")
        elif pair.get("coverage"):
            lines.append("名次：共有候选少于 3 个，不给名次相关。")
        match = pair.get("receptor_match")
        if match is False:
            lines.append(
                f"{pair['left']} 与 {pair['right']} 的受体不同，"
                "原始分数不并列；名次只描述各自口袋内的排序，可用于选择性线索。"
            )
        if pair.get("raw_comparable") and pair.get("raw_pairs"):
            shown = "、".join(
                f"{item['id']}={item['left']:g}/{item['right']:g}"
                for item in pair["raw_pairs"]
            )
            lines.append(
                f"同协议原始分数（前 {len(pair['raw_pairs'])} 个共有候选）：{shown}。"
            )
    for source in sources:
        record = quality[source.handle]
        if record["status"] == "unknown":
            continue
        if record["status"] != "ok":
            lines.append(f"质量：{source.handle} {record['summary']}")
    blockers = [
        source.handle
        for source in sources
        if quality[source.handle]["blocking"]
    ]
    if blockers:
        lines.append(
            "阻断："
            + "、".join(blockers)
            + " 的质量为不可用，涉及它们的结论不能交付。"
        )
    if gaps:
        lines.append("信息缺口：" + " ".join(gaps))
    lines.append(
        "边界：名次一致只说明排序相似，不是机制证据；不同受体或不同协议的"
        "原始分数不并列；warn 不阻断，单路结果也可以交付。"
    )
    return "\n".join(lines)


def _percent(value: Any) -> str:
    number = _number(value)
    if number is None:
        return "未知"
    return f"{number * 100:.0f}%"


class CompareComputationsTool(Tool):
    """比较两份计算结果的来源关系、候选覆盖与名次一致性。只读原始产物。"""

    spec = ToolSpec(
        name="compare_computations",
        description=(
            "这两份计算结果能不能互相印证，还是只是同一来源换了说法？\n"
            "输入：sources 必填，填两个及以上计算产物 handle，逗号分隔；"
            "focus 选 ranking、binding_mode、affinity、interaction 或 protocol。\n"
            "输出：来源关系、候选覆盖、名次一致性与质量摘要，登记成 artifact。\n"
            "边界：只比较、不合并分数；不同受体或不同协议的原始分数不并列；"
            "名次一致不等于机制证据；单路结果也可以交付。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "sources": {
                    "type": "string",
                    "description": (
                        "两个及以上计算产物 handle，逗号分隔，"
                        "例如 artifact#4,artifact#5"
                    ),
                },
                "focus": {
                    "type": "string",
                    "enum": list(COMPARISON_FOCUS),
                    "description": "这次比较最关心的问题，默认 ranking",
                },
                "question": {
                    "type": "string",
                    "description": (
                        f"要回答的具体问题，可选，最多 {COMPARISON_MAX_QUESTION} 字符"
                    ),
                },
                "top": {
                    "type": "integer",
                    "description": (
                        f"每类最多列几条，默认 {DEFAULT_TOP}，"
                        f"上限 {COMPARISON_MAX_TOP}"
                    ),
                },
            },
            "required": ["sources"],
            "additionalProperties": False,
        },
    )
    primary_argument = "sources"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output=(
                    "内核装配问题：compare_computations 需要一个会话登记表，"
                    "但这次调用没有拿到。"
                ),
                failed=True,
            )
        raw = str(arguments.get("sources") or "").strip()
        tokens = [
            piece.strip()
            for piece in raw.replace("，", ",").split(",")
            if piece.strip()
        ]
        if len(tokens) < 2:
            return ToolResult(
                output=(
                    "sources 至少要有两个计算产物；单路结果直接看质量与局限，"
                    "不需要做来源比较。"
                ),
                failed=True,
            )
        if len(set(tokens)) != len(tokens):
            return ToolResult(
                output=f"sources 里有重复的 handle：{raw}（同一份会和自己比较）。",
                failed=True,
            )
        focus = str(arguments.get("focus") or "ranking").strip()
        if focus not in COMPARISON_FOCUS:
            return ToolResult(
                output=(
                    f"不认识的 focus：{focus}；可选 "
                    + "、".join(COMPARISON_FOCUS)
                    + "。"
                ),
                failed=True,
            )
        question = str(arguments.get("question") or "").strip()
        if len(question) > COMPARISON_MAX_QUESTION:
            return ToolResult(
                output=(
                    f"question 太长（{len(question)} 字符），"
                    f"上限 {COMPARISON_MAX_QUESTION}。"
                ),
                failed=True,
            )
        try:
            top = _int_argument(
                arguments, "top", DEFAULT_TOP, MIN_TOP, COMPARISON_MAX_TOP
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        sources: list[_ComparisonSource] = []
        try:
            for token in tokens:
                entry = ledger.get(token)
                expect_handle(entry, ArtifactHandle, "artifact")
                kind = str((entry.meta or {}).get("kind") or "")
                if kind == "interaction_knowledge":
                    manifest = _read_manifest(entry, KNOWLEDGE_FILE)
                    protocol = dict(manifest.get("protocol") or {})
                    provenance = dict(manifest.get("provenance") or {})
                    quality = dict(manifest.get("quality") or {})
                    records: tuple[dict[str, Any], ...] = ()
                    higher: bool | None = None
                elif kind in {"docking", "affinity", "candidates"}:
                    filename = {
                        "docking": docking.MANIFEST_FILE,
                        "affinity": affinity.MANIFEST_FILE,
                        "candidates": CANDIDATES_FILE,
                    }[kind]
                    manifest = _read_manifest(entry, filename)
                    protocol = dict(manifest.get("protocol") or {})
                    provenance = dict(manifest.get("provenance") or {})
                    quality = dict(manifest.get("quality") or {})
                    _, records, higher, _note = _records_of(entry, ledger)
                    if kind == "candidates":
                        meta = dict(entry.meta or {})
                        parents = [
                            str(item) for item in (meta.get("sources") or [])
                        ]
                        provenance = computation_quality.provenance(
                            parent_handles=parents, derived_from=parents
                        )
                        quality = dict(meta.get("quality") or {})
                        protocol = {}
                else:
                    return ToolResult(
                        output=(
                            f"{entry.handle} 是 {kind or '未知类型'}，"
                            "不能参与计算比较。"
                        ),
                        failed=True,
                    )
                sources.append(
                    _ComparisonSource(
                        handle=str(entry.handle),
                        kind=kind,
                        higher_is_better=higher,
                        records=records,
                        protocol=protocol,
                        provenance=provenance,
                        quality=quality,
                        receptors=_receptor_fingerprints(
                            protocol, provenance
                        ),
                    )
                )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        relations = [
            _source_relation(sources[left], sources[right])
            for left in range(len(sources))
            for right in range(left + 1, len(sources))
        ]
        relation_by_pair = {
            (item["left"], item["right"]): item for item in relations
        }
        ranking_sources = [source for source in sources if source.ranking]
        merge_sources = [
            _Source(
                handle=source.handle,
                kind=source.kind,
                label=source.handle,
                higher_is_better=bool(source.higher_is_better),
                records=source.records,
            )
            for source in ranking_sources
        ]
        rows, unmatched = _merge(merge_sources)
        for source in ranking_sources:
            values = [
                (str(index), row.scores[source.handle])
                for index, row in enumerate(rows)
                if source.handle in row.scores
            ]
            ranks = _average_ranks(
                values, higher_is_better=bool(source.higher_is_better)
            )
            for index, row in enumerate(rows):
                if str(index) in ranks:
                    row.ranks[source.handle] = ranks[str(index)]
        pairs = [
            _pair_candidates(
                sources[left],
                sources[right],
                rows,
                relation_by_pair[(sources[left].handle, sources[right].handle)],
                top,
            )
            for left in range(len(sources))
            for right in range(left + 1, len(sources))
        ]
        quality = {
            source.handle: _quality_record(source.quality) for source in sources
        }
        gaps: list[str] = []
        for source in sources:
            for gap in _comparison_gaps(source):
                if gap not in gaps:
                    gaps.append(gap)
        for pair in pairs:
            coverage = pair.get("coverage")
            if not coverage:
                continue
            smaller = min(coverage["left"], coverage["right"])
            if smaller and coverage["shared"] / smaller < 0.5:
                gaps.append(
                    f"{pair['left']} 与 {pair['right']} 的共有候选只占较小一方的 "
                    f"{_percent(coverage['shared'] / smaller)}，名次相关只覆盖这部分。"
                )

        params = {
            "schema_version": COMPARISON_SCHEMA_VERSION,
            "algorithm_version": COMPARISON_ALGORITHM_VERSION,
            "sources": [
                {"handle": source.handle, "kind": source.kind}
                for source in sources
            ],
            "focus": focus,
            "question": question,
            "top": top,
        }
        try:
            target, directory_reused = products.content_dir(
                computations_dir(),
                "comparison",
                params,
                (COMPARISON_FILE, PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)
        fingerprint = fingerprint_parts(
            "computation_comparison", COMPARISON_ALGORITHM_VERSION, params
        )
        handle = ""
        reused = False
        for candidate in ledger.find(
            kind="artifact", fingerprint=fingerprint, include_archived=True
        ):
            if (
                str((candidate.meta or {}).get("kind") or "")
                == "computation_comparison"
                and candidate.path is not None
                and products.has_product(
                    Path(str(candidate.path)), (COMPARISON_FILE, PARAMS_FILE)
                )
            ):
                handle = str(candidate.handle)
                reused = True
                break
        if not handle:
            if not directory_reused:
                payload = {
                    "schema_version": COMPARISON_SCHEMA_VERSION,
                    "algorithm_version": COMPARISON_ALGORITHM_VERSION,
                    "created_at": time.time(),
                    "focus": focus,
                    "question": question,
                    "sources": [
                        {
                            "handle": source.handle,
                            "kind": source.kind,
                            "higher_is_better": source.higher_is_better,
                            "protocol": source.protocol,
                            "provenance": source.provenance,
                            "quality": quality[source.handle],
                            "receptors": list(source.receptors),
                            "candidates": len(source.records),
                        }
                        for source in sources
                    ],
                    "relations": relations,
                    "pairs": pairs,
                    "alignment_warnings": unmatched,
                    "information_gaps": gaps,
                }
                try:
                    products.write_json_atomic(
                        target / COMPARISON_FILE, payload
                    )
                    products.write_json_atomic(target / PARAMS_FILE, params)
                except OSError as error:
                    return ToolResult(
                        output=f"写比较结果失败：{error}", failed=True
                    )
            entry = ledger.add(
                "artifact",
                path=target,
                summary=(
                    f"计算比较 · {len(sources)} 路 · {focus} · "
                    f"{len(relations)} 对"
                ),
                fingerprint=fingerprint,
                parents=[source.handle for source in sources],
                meta={
                    "kind": "computation_comparison",
                    "tool": "compare_computations",
                    "sources": [source.handle for source in sources],
                    "focus": focus,
                    "relations": [
                        {
                            "left": item["left"],
                            "right": item["right"],
                            "primary": item["primary"],
                        }
                        for item in relations
                    ],
                    "quality": quality,
                    "file": COMPARISON_FILE,
                },
            )
            handle = str(entry.handle)

        return ToolResult(
            output=_render_comparison(
                focus=focus,
                question=question,
                sources=sources,
                relations=relations,
                pairs=pairs,
                quality=quality,
                gaps=gaps,
                top=top,
            ),
            meta={
                "handle": handle,
                "artifact": handle,
                "kind": "computation_comparison",
                "sources": [source.handle for source in sources],
                "relations": [
                    {
                        "left": item["left"],
                        "right": item["right"],
                        "primary": item["primary"],
                    }
                    for item in relations
                ],
                "reused": reused,
                "focus": focus,
            },
        )


# ---------------------------------------------------------------------------
# 疏水分账：接触数（HP）/ 疏水匹配（HM）/ 埋藏极性（脱水账）
# ---------------------------------------------------------------------------
HYDROPHOBIC_ELEMENTS = frozenset({"C", "F", "Cl", "Br", "I"})
"""算「疏水」的元素。S 刻意不在里面：它在蛋白里既是疏水（Met/Cys）又是极性
（`POLAR` 把 S 算极性），两头都算会让同一对原子既进 HP 又进氢键。"""

POLAR_ELEMENTS = frozenset({"N", "O"})
"""这里说的「极性」只有 N 与 O。与上面的 `POLAR`（N/O/S）**故意不同**：那一组
是给氢键用的（S 能当弱受体），这一组是给「埋了要不要水」用的，硫醇的极性远弱于
羟基，算进来会把 Met 的硫醚误判成该成氢键的原子。差异写进返回的口径里。"""

POLAR_ADJACENT = 1.7
"""配体的碳在这个距离内有 N/O 时不算疏水。

PDB 里没有键，只能按距离认「这个碳挨着杂原子」——羰基碳、酰胺碳、羧基碳都是这种，
它们的化学性质和苯环碳完全相反。1.7 Å 取得比 C–O（1.23）/C–N（1.34）都宽，
是为了容忍坐标精度，又不会碰到 C–C（1.54）——太松的话芳环碳会被连坐。
"""

DEFAULT_HYDROPHOBIC_RADIUS = 4.0
MIN_HYDROPHOBIC_RADIUS = 3.0
MAX_HYDROPHOBIC_RADIUS = 6.0
POCKET_EXTRA = 0.5
MATCH_FRACTION = 0.5
BURIAL_MIN_ATOMS = 3
MAX_HYDROPHOBIC_ROWS = 8


@dataclass(frozen=True)
class _HydrophobicProfile:
    pairs: int
    closest: float
    total: int
    matched: int
    unmatched: tuple[tuple[str, float], ...]
    buried: tuple[tuple[str, int, str, float], ...]
    satisfied: tuple[str, ...]


def _element(atom: pdbtext.AtomRecord) -> str:
    return (atom.element or "").strip().upper()


def _hydrophobic_ligand_atoms(
    atoms: Sequence[pdbtext.AtomRecord],
) -> list[pdbtext.AtomRecord]:
    """配体上的疏水重原子：元素对，且 1.7 Å 内没有 N/O。"""
    hetero = [atom for atom in atoms if _element(atom) in POLAR_ELEMENTS]
    picked: list[pdbtext.AtomRecord] = []
    for atom in atoms:
        if _element(atom) not in HYDROPHOBIC_ELEMENTS:
            continue
        if any(_distance(atom.coord, other.coord) <= POLAR_ADJACENT for other in hetero):
            continue
        picked.append(atom)
    return picked


def _hydrophobic_profile(
    receptor: Sequence[pdbtext.AtomRecord],
    ligand: Sequence[pdbtext.AtomRecord],
    hbonds: Sequence[_HBond],
    radius: float,
) -> _HydrophobicProfile:
    """HP / HM / 脱水账。全部是几何，没有一项是拟合出来的能量。"""
    receptor_heavy = [
        atom for atom in receptor if pdbtext.is_heavy(atom) and not atom.is_hetero
    ]
    receptor_hydrophobic = [
        atom for atom in receptor_heavy if _element(atom) in HYDROPHOBIC_ELEMENTS
    ]
    ligand_hydrophobic = _hydrophobic_ligand_atoms(ligand)
    ligand_polar = [
        atom for atom in ligand if pdbtext.is_heavy(atom) and _element(atom) in POLAR_ELEMENTS
    ]

    pairs = 0
    closest = 0.0
    for left in ligand_hydrophobic:
        for right in receptor_hydrophobic:
            distance = _distance(left.coord, right.coord)
            if distance > radius:
                continue
            pairs += 1
            closest = distance if closest == 0.0 else min(closest, distance)

    # HM：每个疏水原子周围有没有「疏水口袋」。半径比接触稍宽——匹配问的是环境像不像，
    # 不是这一对原子贴得多近。
    matched = 0
    unmatched: list[tuple[str, float]] = []
    pocket_radius = radius + POCKET_EXTRA
    for atom in ligand_hydrophobic:
        neighbours = [
            other
            for other in receptor_heavy
            if _distance(atom.coord, other.coord) <= pocket_radius
        ]
        if not neighbours:
            unmatched.append((atom.name, 0.0))
            continue
        greasy = sum(1 for other in neighbours if _element(other) in HYDROPHOBIC_ELEMENTS)
        fraction = greasy / len(neighbours)
        if fraction >= MATCH_FRACTION:
            matched += 1
        else:
            unmatched.append((atom.name, fraction))
    unmatched.sort(key=lambda item: item[1])

    # 脱水账：埋进去的极性原子，成没成氢键。成了是「兑现」，没成就是白付了脱水代价。
    bonded = set()
    for item in hbonds:
        if item.donor_label == "配体":
            bonded.add(item.donor_atom)
        if item.acceptor_label == "配体":
            bonded.add(item.acceptor_atom)

    receptor_polar = [
        atom for atom in receptor_heavy if _element(atom) in POLAR_ELEMENTS
    ]
    buried: list[tuple[str, int, str, float]] = []
    satisfied: list[str] = []
    for atom in ligand_polar:
        contacts = sum(
            1 for other in receptor_heavy if _distance(atom.coord, other.coord) <= radius
        )
        if contacts < BURIAL_MIN_ATOMS:
            continue
        if atom.name in bonded:
            satisfied.append(atom.name)
            continue
        nearest = ""
        nearest_distance = 0.0
        for other in receptor_polar:
            distance = _distance(atom.coord, other.coord)
            if not nearest or distance < nearest_distance:
                nearest, nearest_distance = f"{other.label} {other.name}", distance
        buried.append((atom.name, contacts, nearest, nearest_distance))

    return _HydrophobicProfile(
        pairs=pairs,
        closest=closest,
        total=len(ligand_hydrophobic),
        matched=matched,
        unmatched=tuple(unmatched),
        buried=tuple(buried),
        satisfied=tuple(satisfied),
    )


def _render_hydrophobic(
    *,
    pose: _Pose,
    profile: _HydrophobicProfile,
    radius: float,
) -> str:
    # 埋了而没算出氢键的，再按「够不够近」分两类。这一刀很重要：3.19 Å 的极性对
    # 说成「白埋」是错的——它够近，只是角度没过本工具的口径（PDB 里的氢可能缺、
    # 也可能质子化状态不同）。真正的白埋是「最近极性受体都在氢键距离之外」。
    blank = [row for row in profile.buried if row[3] > HBOND_DISTANCE or not row[2]]
    facing = [row for row in profile.buried if row[2] and row[3] <= HBOND_DISTANCE]

    if profile.total:
        ratio = profile.matched / profile.total * 100
        summary = f"疏水接触 {profile.pairs} 对、匹配 {profile.matched}/{profile.total}（{ratio:.0f}%）"
    else:
        summary = "配体上没有疏水原子（HP / HM 不适用）"
    summary += f"；{len(blank)} 个极性原子白埋"
    if blank:
        summary += f"（{blank[0][0]} 最近极性受体 {blank[0][3]:.2f} Å）"
    if facing:
        summary += f"，另有 {len(facing)} 个埋进去的极性原子与受体极性原子只差 {facing[0][3]:.2f} Å 却没成键"
    summary += "。"

    lines = [f"结论：{summary}"]
    lines.append(
        f"分子：{pose.molecule}" + (f"（{pose.name}）" if pose.name and pose.name != pose.molecule else "")
    )
    lines.append(f"位姿：{pose.pose}")
    lines.append(
        f"口径：疏水 = {'/'.join(sorted(HYDROPHOBIC_ELEMENTS))} 且 {POLAR_ADJACENT:g} Å 内无 N/O；"
        f"接触 ≤ {radius:g} Å；埋深 = {radius:g} Å 内 ≥{BURIAL_MIN_ATOMS} 个受体重原子；"
        f"匹配 = {radius + POCKET_EXTRA:g} Å 内受体原子里疏水占比 ≥{MATCH_FRACTION:.0%}；"
        f"氢键 = 供体-受体 ≤ {HBOND_DISTANCE:g} Å 且角度 ≥ {HBOND_ANGLE:g}°。"
    )
    lines.append(
        "**这不是 HYDE**：HYDE 把脱水代价折成 kcal，系数要用它的原文校准；"
        "这里只给结构证据——哪些疏水原子落在疏水口袋里、哪些极性原子埋了却没成氢键。"
    )

    lines.append("疏水（HP / HM）：")
    if profile.total:
        closest = f"，最近 {profile.closest:.2f} Å" if profile.closest else ""
        lines.append(f"  HP 接触 {profile.pairs} 对{closest}")
        lines.append(
            f"  HM 匹配 {profile.matched}/{profile.total}"
            f"（{profile.matched / profile.total * 100:.0f}%）"
        )
        if profile.unmatched:
            shown = profile.unmatched[:MAX_HYDROPHOBIC_ROWS]
            detail = "、".join(f"{name}（周围疏水 {fraction:.0%}）" for name, fraction in shown)
            rest = len(profile.unmatched) - len(shown)
            lines.append(f"  未匹配：{detail}" + (f"，另有 {rest} 个" if rest else ""))
    else:
        lines.append("  配体上一个疏水原子都没有：全是极性/带电荷原子，HP 与 HM 不适用")

    lines.append("埋藏极性（脱水账）：")
    if profile.buried:
        for name, contacts, nearest, distance in profile.buried[:MAX_HYDROPHOBIC_ROWS]:
            if not nearest:
                lines.append(f"  {name}  埋深 {contacts} 个受体原子，未成氢键，受体上没有极性原子")
            elif distance <= HBOND_DISTANCE:
                lines.append(
                    f"  {name}  埋深 {contacts} 个受体原子，与 {nearest} 只差 {distance:.2f} Å "
                    "却没算成氢键（角度没过口径或质子化状态不同）"
                )
            else:
                lines.append(
                    f"  {name}  埋深 {contacts} 个受体原子，未成氢键，"
                    f"最近极性受体 {nearest} {distance:.2f} Å——白埋"
                )
        rest = len(profile.buried) - MAX_HYDROPHOBIC_ROWS
        if rest > 0:
            lines.append(f"  ……另有 {rest} 个未显示")
    else:
        lines.append("  没有被埋而没成氢键的极性原子：埋进去的极性原子都兑现了")
    if profile.satisfied:
        lines.append(f"  已成氢键：{len(profile.satisfied)} 个（{'、'.join(profile.satisfied)}）")
    return "\n".join(lines)


class AnalyzeHydrophobicTool(Tool):
    """一个位姿的分数，是靠疏水匹配撑住的，还是靠分子大、接触多。"""

    spec = ToolSpec(
        name="analyze_hydrophobic",
        description=(
            "这个位姿的高分是真结合，还是又大又油？\n"
            "输入：docking 与 molecule 必填；radius 控制疏水口袋的范围。\n"
            "输出：HP（疏水接触对数）、HM（配体疏水原子里落在疏水口袋的比例），以及脱水账：埋进去却没成氢键的极性原子与最近受体极性原子的距离。\n"
            "边界：只给结构证据，不给 kcal，不是 HYDE；HM 比 HP 更可靠；只读，不登记。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking": {"type": "string", "description": "对接产物的 handle，如 artifact#3"},
                "molecule": {"type": "string", "description": "分子 id（dock 产物里的 id 列）"},
                "radius": {
                    "type": "number",
                    "description": (
                        f"接触半径（埃），默认 {DEFAULT_HYDROPHOBIC_RADIUS:g}，"
                        f"范围 {MIN_HYDROPHOBIC_RADIUS:g}–{MAX_HYDROPHOBIC_RADIUS:g}"
                    ),
                },
            },
            "required": ["docking", "molecule"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    evidence_key = ("molecule",)
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output=(
                    "内核装配问题：analyze_hydrophobic 需要一个会话登记表，"
                    "但这次调用没有拿到。"
                ),
                failed=True,
            )
        try:
            radius = _number_argument(
                arguments,
                "radius",
                DEFAULT_HYDROPHOBIC_RADIUS,
                MIN_HYDROPHOBIC_RADIUS,
                MAX_HYDROPHOBIC_RADIUS,
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        pose_data, failure = _resolve_pose(
            ledger, arguments, tool_name="analyze_hydrophobic"
        )
        if failure is not None:
            return failure

        hbonds = _hbonds(pose_data.receptor_atoms, pose_data.ligand_atoms)
        profile = _hydrophobic_profile(
            pose_data.receptor_atoms, pose_data.ligand_atoms, hbonds, radius
        )
        return ToolResult(
            output=_render_hydrophobic(pose=pose_data, profile=profile, radius=radius),
            meta={
                "molecule": pose_data.molecule,
                "engine": pose_data.engine,
                "hp_pairs": profile.pairs,
                "hm_total": profile.total,
                "hm_matched": profile.matched,
                "buried_polar": len(profile.buried),
                "hbonded_polar": len(profile.satisfied),
            },
        )


# ---------------------------------------------------------------------------
# 效率指标：LE / LELP / LLE
# ---------------------------------------------------------------------------
EFFICIENCY_SORTS = ("lelp", "le", "score")
DEFAULT_EFFICIENCY_SORT = "lelp"
DEFAULT_EFFICIENCY_TOP = 20
MAX_EFFICIENCY_TOP = 200
FAT_LOGP = 4.0
FAT_LELP = 6.0
LELP_NOTE = "LELP = logP / LE，越低越好；常用门槛 ≤ 6，是经验值不是定律"


@dataclass(frozen=True)
class _EfficiencyRow:
    id: str
    name: str
    score: float
    heavy_atoms: int
    logp: float | None
    le: float | None
    lelp: float | None
    pchembl: float | None
    lle: float | None

    @property
    def fat(self) -> bool:
        """「大而油」：亲脂性高、而且每颗重原子换来的分数还少。"""
        return (
            self.logp is not None
            and self.lelp is not None
            and self.logp >= FAT_LOGP
            and self.lelp >= FAT_LELP
        )


def _logp(smiles: str) -> float | None:
    """Wildman-Crippen logP。没有 rdkit、SMILES 读不出来时返回 None（不猜）。"""
    if not smiles:
        return None
    try:
        from rdkit import Chem, RDLogger
        from rdkit.Chem import Descriptors

        RDLogger.DisableLog("rdApp.*")
        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            return None
        return float(Descriptors.MolLogP(mol))
    except Exception:  # noqa: BLE001 —— 没装 rdkit / 解析失败，都只是「这一列没有」
        return None


def _potency_table(entry: Any) -> dict[str, float]:
    """配体集里带 `pchembl_value` 的记录 → `{规范 SMILES: pChEMBL}`。

    同一个结构有多条记录时取最强的那个：LLE 问的是「这个结构最好能做到多强」，
    平均值会被测砸的实验拉低。
    """
    manifest = _read_manifest(entry, "manifest.json")
    table: dict[str, float] = {}
    for record in manifest.get("records") or []:
        smiles = str(record.get("smiles") or "")
        value = record.get("pchembl_value")
        if not smiles or value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        key = _molecule_key(smiles)
        if not key:
            continue
        if key not in table or number > table[key]:
            table[key] = number
    return table


def _efficiency_rows(
    manifest: dict[str, Any], potency: dict[str, float] | None = None
) -> list[_EfficiencyRow]:
    rows: list[_EfficiencyRow] = []
    for item in manifest.get("results") or []:
        score = _number(item.get("score"))
        if score is None:
            continue
        heavy = item.get("heavy_atoms")
        heavy_atoms = heavy if isinstance(heavy, int) and heavy > 0 else 0
        le = docking.ligand_efficiency(score, heavy_atoms) if heavy_atoms else None
        logp = _logp(str(item.get("smiles") or ""))
        lelp = None
        if logp is not None and le:
            lelp = logp / le
        pchembl = None
        lle = None
        if potency:
            key = _molecule_key(str(item.get("smiles") or ""))
            pchembl = potency.get(key) if key else None
            if pchembl is not None and logp is not None:
                lle = pchembl - logp
        rows.append(
            _EfficiencyRow(
                id=str(item.get("id") or ""),
                name=str(item.get("name") or item.get("id") or ""),
                score=score,
                heavy_atoms=heavy_atoms,
                logp=logp,
                le=le,
                lelp=lelp,
                pchembl=pchembl,
                lle=lle,
            )
        )
    return rows


def _sorted_efficiency(rows: Sequence[_EfficiencyRow], sort: str) -> list[_EfficiencyRow]:
    """缺值的一律排最后：`None` 与真实的 0 是两件事，不能混进排序里。

    **不要用 `reverse=True` 做降序**：它会把「缺值排最后」这个前缀位一起翻过来，
    变成缺值的排最前。把符号放进值里，前缀位永远保持 False < True。
    """
    if sort == "score":
        return sorted(rows, key=lambda row: row.score)
    if sort == "le":
        return sorted(rows, key=lambda row: (row.le is None, -(row.le or 0.0)))
    return sorted(rows, key=lambda row: (row.lelp is None, row.lelp or 0.0))


def _render_efficiency(
    *,
    rows: Sequence[_EfficiencyRow],
    shown: Sequence[_EfficiencyRow],
    sort: str,
    engine: str,
    has_potency: bool,
    total: int,
) -> str:
    fat = sum(1 for row in rows if row.fat)
    without_lelp = sum(1 for row in rows if row.lelp is None)
    first = shown[0] if shown else None
    metric = {"lelp": "LELP", "le": "LE", "score": "对接分数"}[sort]

    summary = f"{total} 条里 {fat} 条「大而油」（logP ≥ {FAT_LOGP:g} 且 LELP ≥ {FAT_LELP:g}）"
    if first is not None:
        summary += f"；按 {metric} 排第一的是 {first.id}"
        if sort == "lelp" and first.lelp is not None:
            summary += f"（LELP {first.lelp:.1f}）"
        elif sort == "le" and first.le is not None:
            summary += f"（LE {first.le:.2f}）"
    summary += "。"

    lines = [f"结论：{summary}"]
    lines.append(f"对接产物：{engine}；共 {len(rows)} 条")
    lines.append(
        "口径：LE = −分数 / 重原子数；"
        + LELP_NOTE
        + "；LLE = pChEMBL − logP（只有给了带活性的配体集才有）。"
    )
    lines.append(
        "**从对接分数算出来的 LE 不等于从 ΔG 算的 LE**：它只能在同一批、同一引擎、"
        "同一力场里比较，不是绝对效率。logP 用 RDKit 的 Wildman-Crippen。"
    )
    if without_lelp:
        lines.append(f"（{without_lelp} 条算不出 logP——SMILES 缺失或读不出来，它们排在最后。）")

    header = f"  {'#':>3}  {'分子':<14}{'分数':>9}{'重原子':>6}{'logP':>8}{'LE':>8}{'LELP':>8}"
    if has_potency:
        header += f"{'pChEMBL':>9}{'LLE':>7}"
    lines.append(header)
    for index, row in enumerate(shown, start=1):
        line = f"  {index:>3}  {row.id[:14]:<14}{row.score:>9.2f}{row.heavy_atoms:>6}"
        line += f"{row.logp:>8.2f}" if row.logp is not None else f"{'—':>8}"
        line += f"{row.le:>8.2f}" if row.le is not None else f"{'—':>8}"
        line += f"{row.lelp:>8.1f}" if row.lelp is not None else f"{'—':>8}"
        if has_potency:
            line += f"{row.pchembl:>9.2f}" if row.pchembl is not None else f"{'—':>9}"
            line += f"{row.lle:>7.1f}" if row.lle is not None else f"{'—':>7}"
        if row.fat:
            line += "  ← 大而油"
        lines.append(line)
    if len(rows) > len(shown):
        lines.append(f"  ……另有 {len(rows) - len(shown)} 条未显示")
    return "\n".join(lines)


class EfficiencyProfileTool(Tool):
    """一批对接结果的效率体检：每颗重原子换来多少分，是不是靠亲脂性堆上去的。"""

    spec = ToolSpec(
        name="efficiency_profile",
        description=(
            "榜单前面那几个是不是分子肥胖？\n"
            "输入：docking 填对接产物；actives 填带 pchembl_value 的配体集时才算 LLE；sort 与 top 控制排序与条数。\n"
            "输出：每个分子的原始对接分数、LE、LELP，有活性时另给 LLE，并标出「大而油」"
            "（logP 不低于 4 且 LELP 不低于 6）。\n"
            "边界：从对接分数算的 LE 不等于从 ΔG 算的 LE，只能在同一批、同一引擎、同一力场里比；只读，不登记。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking": {"type": "string", "description": "对接产物的 handle，如 artifact#3"},
                "actives": {
                    "type": "string",
                    "description": (
                        "可选：带 pchembl_value 的配体集 handle（chembl(action=actives) → "
                        "build_reference_set，或自己导入的活性表）。给了才算 LLE"
                    ),
                },
                "sort": {
                    "type": "string",
                    "enum": list(EFFICIENCY_SORTS),
                    "description": (
                        f"排序依据，默认 {DEFAULT_EFFICIENCY_SORT}（LELP 升序，越低越好）；"
                        "le 是降序、score 是升序"
                    ),
                },
                "top": {
                    "type": "integer",
                    "description": (
                        f"显示前多少条，默认 {DEFAULT_EFFICIENCY_TOP}，上限 {MAX_EFFICIENCY_TOP}"
                    ),
                },
            },
            "required": ["docking"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：efficiency_profile 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        raw = str(arguments.get("docking") or "").strip()
        if not raw:
            return ToolResult(
                output="缺少参数 docking。先 registry 看清有哪份对接产物。", failed=True
            )
        try:
            entry = ledger.get(raw)
            expect_handle(entry, ArtifactHandle, "docking")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)
        kind = str((entry.meta or {}).get("kind") or "")
        if kind != "docking":
            return ToolResult(
                output=(
                    f"{entry.handle} 是 {kind or '未知类型'}，不是对接产物。"
                    "efficiency_profile 只认 dock 的产物。"
                ),
                failed=True,
            )

        try:
            top = _int_argument(
                arguments, "top", DEFAULT_EFFICIENCY_TOP, MIN_TOP, MAX_EFFICIENCY_TOP
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        sort = str(arguments.get("sort") or DEFAULT_EFFICIENCY_SORT).strip().lower()
        if sort not in EFFICIENCY_SORTS:
            return ToolResult(
                output=f"参数 sort 只能是 {' / '.join(EFFICIENCY_SORTS)}（现在是 {sort!r}）",
                failed=True,
            )

        potency: dict[str, float] | None = None
        actives = str(arguments.get("actives") or "").strip()
        if actives:
            try:
                actives_entry = ledger.get(actives)
                expect_handle(actives_entry, LigandSetHandle, "actives")
                potency = _potency_table(actives_entry)
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            except ToolError as error:
                return ToolResult(output=str(error), failed=True)
            if not potency:
                return ToolResult(
                    output=(
                        f"{actives} 里没有一条带 pchembl_value 的记录，算不了 LLE。"
                        "LLE 要实测活性：用 chembl(action=actives) → build_reference_set 的产品，"
                        "或者导入一份带 pchembl_value 列的 CSV。"
                    ),
                    failed=True,
                )

        try:
            manifest = _read_manifest(entry, docking.MANIFEST_FILE)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        rows = _efficiency_rows(manifest, potency)
        if not rows:
            return ToolResult(
                output=f"{entry.handle} 里没有带分数的结果，效率指标无从算起。", failed=True
            )
        engine_block = manifest.get("engine") or {}
        engine = (
            f"{engine_block.get('name') or 'vina'}:{engine_block.get('scoring') or 'vina'}"
        )
        ordered = _sorted_efficiency(rows, sort)
        shown = ordered[:top]
        return ToolResult(
            output=_render_efficiency(
                rows=rows,
                shown=shown,
                sort=sort,
                engine=engine,
                has_potency=bool(potency),
                total=len(rows),
            ),
            meta={
                "engine": engine,
                "total": len(rows),
                "fat": sum(1 for row in rows if row.fat),
                "without_logp": sum(1 for row in rows if row.lelp is None),
                "sort": sort,
                "top": [row.id for row in shown],
                "has_potency": bool(potency),
            },
        )


# ---------------------------------------------------------------------------
# 重对接验证：把共晶配体再对一次，看位姿能不能回到晶体位置
# ---------------------------------------------------------------------------
VALIDATION_ROOT = "validation"
DEFAULT_RMSD_CUTOFF = 2.0
MIN_RMSD_CUTOFF = 0.5
MAX_RMSD_CUTOFF = 5.0
RMSD_METHOD = (
    "原地 RMSD（不重新叠合），仅重原子，按元素自动配对并取对称等价的最小值；"
    "配对只比拓扑不比键级（PDB 里没有键级，两边读法可能不同）"
)


def validation_dir() -> Path:
    """重对接产物的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / VALIDATION_ROOT


def _rdkit_mol(path: Path):
    """读一份单分子 PDB。**不 sanitize 成功也要能拿到坐标**——PDB 里没有键级。

    氢要显式删一次，不能只靠 `MolFromPDBBlock(removeHs=True)`：那个开关是在
    解析后的标准后处理里生效的，而标准后处理要求 `sanitize=True`；这里给的是
    `sanitize=False`，于是它静默空转。Vina 写出来的位姿就是带氢的（实测伊马替尼
    68 个原子对共晶配体 37 个重原子），不删的话每一行都变成「原子数不同」，
    工具看着像坏了——而真正的原因是这条读法从来没删过氢。
    """
    from rdkit import Chem

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    mol = Chem.MolFromPDBBlock(text, removeHs=False, sanitize=False)
    if mol is None:
        return None
    try:
        Chem.SanitizeMol(mol)
    except Exception:
        # 键级猜错的 PDB 很常见；拿不到芳香性不影响原子配对与 RMSD。
        pass
    try:
        mol = Chem.RemoveHs(mol, sanitize=False)
    except Exception:
        # 删不掉就把氢留着：原子数对不上时下面的报错会说清是多少对多少，
        # 比吞掉异常、拿一份带着氢的分子去算 RMSD 强。
        pass
    return mol


def _topology(mol):
    """把分子压成只有元素与连接关系的图；共享实现在 `pose_compare.topology`。"""
    from .pose_compare import topology

    return topology(mol)


def _rmsd(pose: Path, reference: Path) -> tuple[float | None, str]:
    """返回 `(rmsd, 失败原因)`。对不上时 rmsd 为 `None`，原因写清是哪一步不对。

    不做刚体叠合，只按拓扑配对并取对称等价映射里的最小值；共享实现在
    `pose_compare.symmetric_in_place_rmsd`。
    """
    probe = _rdkit_mol(pose)
    target = _rdkit_mol(reference)
    if probe is None:
        return None, "位姿文件读不出分子"
    if target is None:
        return None, "共晶配体文件读不出分子"
    from .pose_compare import symmetric_in_place_rmsd

    value, reason = symmetric_in_place_rmsd(target, probe)
    if value is None:
        return None, reason
    return value, ""


def _render_validation(
    *,
    handle: str,
    reused: bool,
    rows: Sequence[dict[str, Any]],
    cutoff: float,
    target: Path,
    ligand_label: str,
) -> str:
    comparable = [row for row in rows if row.get("rmsd") is not None]
    passed = [row for row in comparable if row.get("pass")]
    lines = [
        f"重对接验证完成，登记为 {handle}。" if not reused
        else f"登记表里已有同一份：{handle}（未重算）。",
        f"参照是受体产物里的共晶配体 {ligand_label}；口径：{RMSD_METHOD}。",
    ]
    if comparable:
        best = min(comparable, key=lambda row: row["rmsd"])
        verdict = "整体通过" if passed else f"一条都没通过（阈值 {cutoff:g} Å）"
        lines.append(
            f"{len(comparable)} 个分子可比、{len(passed)} 个通过；{verdict}。"
            f"最小 RMSD {best['rmsd']:.2f} Å（{best['id']}）。"
        )
    else:
        lines.append(
            f"没有可比的分子（阈值 {cutoff:g} Å 用不上）——"
            "位姿与共晶配体不是同一个分子，见下面的原因。"
        )
    for row in rows[:MAX_HBOND_ROWS]:
        if row.get("rmsd") is None:
            lines.append(f"  {row['id']}：不算（{row.get('detail')}）")
        else:
            mark = "通过" if row.get("pass") else "未过"
            lines.append(f"  {row['id']}：RMSD {row['rmsd']:.2f} Å · {mark}")
    if len(rows) > MAX_HBOND_ROWS:
        lines.append(f"  ……另有 {len(rows) - MAX_HBOND_ROWS} 条未显示")
    if comparable and not passed:
        lines.append(
            "没过不代表分子不好：先看盒子是否覆盖共晶配体、exhaustiveness 是否太低。"
            "这个结果会作为 gates.redock_rmsd 进候选表。"
        )
    lines.append(f"产物目录：{target}")
    lines.append("下一步：rank_candidates 会把 redock_rmsd 当门禁，超标的那条降到 below_cutoff。")
    return "\n".join(lines)


class ValidateDockingTool(Tool):
    """把这个对接产物里共晶配体的位姿与晶体参照比对，判断这套对接参数靠不靠谱。"""

    spec = ToolSpec(
        name="validate_docking",
        description=(
            "这套对接参数把共晶配体放回原位了吗？\n"
            "输入：receptor 填准备后的受体（必须有 ligand.pdb），docking 填包含共晶配体的那次对接产物；cutoff 是 RMSD 阈值。\n"
            "输出：重对接 RMSD，作为 gates.redock_rmsd 进候选表，超过阈值的分子降到 below_cutoff。\n"
            "边界：这是对协议体检，不是对候选打分；没有参照结构、或对接里没有共晶配体时直接说做不了；原子数或元素对不上时逐条说明，不给一个假的数。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "receptor": {
                    "type": "string",
                    "description": "准备后的受体 handle（必须有 ligand.pdb）",
                },
                "docking": {"type": "string", "description": "对接产物 handle"},
                "cutoff": {
                    "type": "number",
                    "description": (
                        f"通过阈值（埃），默认 {DEFAULT_RMSD_CUTOFF:g}，"
                        f"范围 {MIN_RMSD_CUTOFF:g}–{MAX_RMSD_CUTOFF:g}"
                    ),
                },
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
            },
            "required": ["receptor", "docking"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：validate_docking 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        raw_receptor = str(arguments.get("receptor") or "").strip()
        raw_docking = str(arguments.get("docking") or "").strip()
        if not raw_receptor or not raw_docking:
            return ToolResult(
                output="缺少参数：receptor（准备后的受体）与 docking（对接产物）都要给。",
                failed=True,
            )
        try:
            receptor = ledger.get(raw_receptor)
            expect_handle(receptor, ReceptorHandle, "receptor")
            docking_entry = ledger.get(raw_docking)
            expect_handle(docking_entry, ArtifactHandle, "docking")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        meta = dict(receptor.meta or {})
        if str(meta.get("stage") or "") != "prepared":
            return ToolResult(
                output=(
                    f"{receptor.handle} 还没有准备过（stage={meta.get('stage') or '未知'}）。"
                    "重对接要用 prepare_receptor 的产物——它才会写出 ligand.pdb。"
                ),
                failed=True,
            )
        ligand_name = str(meta.get("ligand_file") or "").strip()
        if not ligand_name:
            return ToolResult(
                output=(
                    f"{receptor.handle} 里没有共晶配体（`ligand_file` 是空的），"
                    "**没法做重对接**。换一份带共晶配体的结构，或用 define_pocket 定盒子"
                    "之后不宣称「验证通过」。"
                ),
                failed=True,
            )
        reference = Path(str(receptor.path)) / ligand_name
        if not reference.is_file():
            return ToolResult(
                output=f"受体产物里记的共晶配体不在了：{reference}", failed=True
            )

        try:
            cutoff = _number_argument(
                arguments, "cutoff", DEFAULT_RMSD_CUTOFF, MIN_RMSD_CUTOFF, MAX_RMSD_CUTOFF
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        try:
            manifest = _read_manifest(docking_entry, docking.MANIFEST_FILE)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        if str((manifest.get("receptor") or {}).get("handle") or "") != str(receptor.handle):
            return ToolResult(
                output=(
                    f"这份对接用的是 {str((manifest.get('receptor') or {}).get('handle') or '未知受体')}，"
                    f"不是 {receptor.handle}——拿另一份受体的共晶配体当参照没有意义。"
                ),
                failed=True,
            )

        results = manifest.get("results") or []
        if not results:
            return ToolResult(output=f"{docking_entry.handle} 里没有任何对接结果。", failed=True)

        rows: list[dict[str, Any]] = []
        for item in results:
            identifier = str(item.get("id") or "")
            relative = str(item.get("pose_pdb") or "").strip()
            if not relative:
                rows.append(
                    {
                        "id": identifier,
                        "rmsd": None,
                        "pass": False,
                        "detail": "这条没有转出 PDB（只有分数）",
                    }
                )
                continue
            pose = Path(str(docking_entry.path)) / relative
            if not pose.is_file():
                rows.append(
                    {"id": identifier, "rmsd": None, "pass": False,
                     "detail": f"位姿文件不在了：{relative}"}
                )
                continue
            value, reason = _rmsd(pose, reference)
            rows.append(
                {
                    "id": identifier,
                    "rmsd": None if value is None else round(value, 3),
                    "pass": bool(value is not None and value <= cutoff),
                    "detail": reason,
                }
            )

        params = {
            "receptor": str(receptor.handle),
            "docking": str(docking_entry.handle),
            "cutoff": cutoff,
            "method": RMSD_METHOD,
        }
        stem = str(arguments.get("name") or "redock")
        try:
            target, reused = products.content_dir(
                validation_dir(), stem, params, ("validation.json", products.PARAMS_FILE)
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)

        if reused:
            existing = ledger.find(
                kind="artifact", fingerprint=fingerprint_path(target), include_archived=True
            )
            for candidate in existing:
                if str((candidate.meta or {}).get("kind") or "") == "validation":
                    cached = list((candidate.meta or {}).get("results") or [])
                    return ToolResult(
                        output=_render_validation(
                            handle=str(candidate.handle),
                            reused=True,
                            rows=cached,
                            cutoff=cutoff,
                            target=target,
                            ligand_label=str((candidate.meta or {}).get("ligand_label") or ligand_name),
                        ),
                        meta={"handle": str(candidate.handle), "reused": True,
                              "comparable": sum(1 for r in cached if r.get("rmsd") is not None)},
                    )

        payload = {
            "kind": "validation",
            "docking": str(docking_entry.handle),
            "receptor": str(receptor.handle),
            "ligand_label": str(meta.get("ligand_label") or ligand_name),
            "cutoff": cutoff,
            "method": RMSD_METHOD,
            "results": rows,
        }
        try:
            products.write_json_atomic(target / "validation.json", payload)
            # 最后写：缺它说明上一次写在中间崩了，不能当完整产物复用。
            products.write_json_atomic(target / products.PARAMS_FILE, params)
        except OSError as error:
            return ToolResult(output=f"写验证产物失败：{error}", failed=True)

        fingerprint = fingerprint_path(target)
        handle = ""
        existing = ledger.find(kind="artifact", fingerprint=fingerprint, include_archived=True)
        for candidate in existing:
            if str((candidate.meta or {}).get("kind") or "") == "validation":
                handle = str(candidate.handle)
                break
        if not handle:
            comparable = [row for row in rows if row["rmsd"] is not None]
            best = min((row["rmsd"] for row in comparable), default=None)
            entry = ledger.add(
                "artifact",
                path=target,
                summary=(
                    "重对接验证 · "
                    + (f"RMSD {best:.2f} Å" if best is not None else "无可比分子")
                ),
                fingerprint=fingerprint,
                parents=[receptor.handle, docking_entry.handle],
                meta={
                    "kind": "validation",
                    "stage": "validation",
                    "tool": "validate_docking",
                    "docking": str(docking_entry.handle),
                    "receptor": str(receptor.handle),
                    "ligand_label": payload["ligand_label"],
                    "cutoff": cutoff,
                    "method": RMSD_METHOD,
                    "results": rows,
                    "params": params,
                    "file": "validation.json",
                },
            )
            handle = str(entry.handle)

        return ToolResult(
            output=_render_validation(
                handle=handle,
                reused=False,
                rows=rows,
                cutoff=cutoff,
                target=target,
                ligand_label=payload["ligand_label"],
            ),
            meta={
                "handle": handle,
                "comparable": sum(1 for row in rows if row["rmsd"] is not None),
                "passed": sum(1 for row in rows if row["pass"]),
                "reused": False,
            },
        )


class PickControlsTool(Tool):
    """从候选表里挑出这一批的对照分子，并写明每一条为什么算对照。"""

    spec = ToolSpec(
        name="pick_controls",
        description=(
            "挑出**对照分子**，并写明每一条为什么算对照。只读产物，不写盘。\n"
            "三类各挑一到几个：\n"
            "- 正向对照：排名最高、门禁全过。它测不出活性时，问题在实验或假设，不在排序。\n"
            "- 阴性对照：排名最低、门禁全过。预期不结合；它要也活，说明这个位点的排序没意义。\n"
            "- 背离对照：门禁没过却排在前半。分数好看而性质不过关，用来检验「只看分数」会不会踩坑。\n"
            "`source` 收候选表（rank_candidates、相似度、形状的产物）与配体集。配体集没有"
            "门禁与分数，只能按顺序取正向与阴性，背离那一类挑不出来——会如实说明。\n"
            "`pocket` 可选：写明这批对照是为哪一处口袋准备的，输出里带上它的残基数。\n"
            "给了 `hypothesis` 会说明这批对照用来检验哪一条假设。"
            "**每批候选都该带对照**：没有对照的活性数据说明不了任何事。"
            "**在对接之前挑**：对照要跟着候选一起下单，事后再挑只能从已经测过的那批里凑。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "候选表或配体集的 handle，例如 artifact#5",
                },
                "pocket": {
                    "type": "string",
                    "description": "这批对照对应的口袋（口袋集或 define_pocket 的产物）；可选",
                },
                "hypothesis": {
                    "type": "string",
                    "description": "这条对照是为哪条假设准备的，如 hyp#1；可选",
                },
                "limit": {
                    "type": "integer",
                    "description": "每一类最多挑几个（默认 1，最多 3）",
                },
            },
            "required": ["source"],
            "additionalProperties": False,
        },
    )
    primary_argument = "source"
    # 只读，但要沿 handle 找到候选表；与 analyze_pose 同理（纪律 2 的例外）。
    context_argument = "ledger"
    task_argument = "state"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：pick_controls 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw = str(arguments.get("source") or "").strip()
        if not raw:
            return ToolResult(output="缺少参数 source：候选表或配体集的 handle。", failed=True)
        try:
            entry = ledger.get(raw)
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        kind = str(getattr(entry.handle, "kind", ""))
        rows: list[CandidateRow] = []
        if kind == "artifact":
            if str((entry.meta or {}).get("kind") or "") != "candidates":
                return ToolResult(
                    output=(
                        f"{entry.handle} 不是候选表（kind={(entry.meta or {}).get('kind')!r}）。"
                        "先用 rank_candidates 生成一张候选表，或把配体集的 handle 传进来。"
                    ),
                    failed=True,
                )
            try:
                payload = read_candidates(Path(str(entry.path)))
            except (ToolError, OSError) as error:
                return ToolResult(output=f"读候选表失败：{error}", failed=True)
            rows = _rows_from_payload(payload)
        elif kind == "ligandset":
            from . import sar

            try:
                table = sar._ligandset_rows(entry)
            except ToolError as error:
                return ToolResult(output=str(error), failed=True)
            rows = [
                CandidateRow(
                    id=row["id"],
                    name=row["name"],
                    smiles=row["smiles"],
                    scores={"ligandset": float(row["score"])},
                    consensus=float(index),
                    tier=TIER_LOW,
                )
                for index, row in enumerate(table, start=1)
            ]
        else:
            return ToolResult(
                output=f"{entry.handle} 既不是候选表也不是配体集（{kind or '未知'}）。",
                failed=True,
            )
        if not rows:
            return ToolResult(output=f"{entry.handle} 里没有任何候选行。", failed=True)

        pocket = None
        raw_pocket = str(arguments.get("pocket") or "").strip()
        if raw_pocket:
            try:
                pocket = ledger.get(raw_pocket)
            except Exception as error:
                return ToolResult(output=str(error), failed=True)

        limit = _int_argument(arguments, "limit", 1, 1, 3)
        picks = _pick_controls(rows, limit)

        hypothesis = None
        hypothesis_id = str(arguments.get("hypothesis") or "").strip()
        if hypothesis_id:
            state = arguments.get("state")
            hypothesis = state.find_hypothesis(hypothesis_id) if state is not None else None
            if hypothesis is None:
                return ToolResult(
                    output=f"没有 {hypothesis_id} 这条假设。先用 hypothesis(action=\"list\") 看编号。",
                    failed=True,
                )

        lines = [f"对照分子（来源 {entry.handle}，候选 {len(rows)} 条）："]
        if pocket is not None:
            lines.append(f"对应口袋：{pocket.handle} {getattr(pocket, 'summary', '') or ''}".rstrip())
        if kind == "ligandset":
            lines.append(
                "这一份是配体集：没有分数与门禁，背离对照挑不出来，只按顺序取正向与阴性。"
            )
        missing: list[str] = []
        for role, why, chosen in picks:
            if not chosen:
                missing.append(role)
                lines.append(f"- {role}：这张表里挑不出来（{why}）。")
                continue
            for row in chosen:
                lines.append(
                    f"- {row.id} {role}（排名 {row.consensus:g}，档位 {row.tier}）：{why}"
                )
        if hypothesis is not None:
            lines.append(
                f"\n这批对照用来检验 {hypothesis.id}：{hypothesis.claim}"
                f"（预期：{hypothesis.expected}）"
            )
        lines.append(
            "建议：下单时把对照与候选一起测；数据回来用 "
            "record_assay(hypothesis=...) 回填，状态会自动结案。"
        )
        if missing:
            lines.append(f"注意：{'、'.join(missing)}缺位，这批结果的说服力会打折。")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": str(entry.handle),
                "pocket": str(pocket.handle) if pocket is not None else "",
                "hypothesis": hypothesis.id if hypothesis is not None else "",
                "controls": {role: [row.id for row in chosen] for role, _why, chosen in picks},
                "missing": missing,
            },
        )


def _pick_controls(
    rows: Sequence[CandidateRow], limit: int
) -> list[tuple[str, str, list[CandidateRow]]]:
    """三类对照各挑几个。返回 (角色, 为什么算对照, 挑中的行)。

    排序沿用候选表自己的顺序（`rank_candidates` 已按共识秩排好），这里不重排：
    换个排序口径就会与表里那一列对不上，而用户看的是表。
    """
    total = len(rows)
    clean = [row for row in rows if not _gate_failures(row.gates)]
    top_half = rows[: max(1, total // 2)]
    divergent = [row for row in top_half if _gate_failures(row.gates)]

    picks: list[tuple[str, str, list[CandidateRow]]] = [
        (
            "正向对照",
            "排名最高且门禁全过。它测不出活性时，问题在实验或假设，不在排序。",
            clean[:limit],
        ),
        (
            "阴性对照",
            "排名最低且门禁全过。预期不结合；它要也活，说明这个位点的排序没有意义。",
            clean[-limit:][::-1] if len(clean) > 1 else [],
        ),
        (
            "背离对照",
            "门禁没过却排在前半。分数与可成药性背离，用来检验「只按分数挑」会不会踩坑。",
            divergent[:limit],
        ),
    ]
    # 同一行不该在两个角色里各出现一次：正向与阴性在只有一行时会是同一条。
    seen: set[str] = set()
    result: list[tuple[str, str, list[CandidateRow]]] = []
    for role, why, chosen in picks:
        unique = [row for row in chosen if row.id not in seen]
        seen.update(row.id for row in unique)
        result.append((role, why, unique))
    return result


class ListPosesTool(Tool):
    """整份对接产物按分数排开，给 id、最优分数、位姿数与有没有 PDB。"""

    spec = ToolSpec(
        name="list_poses",
        description=(
            "这份对接产物里都有哪些分子、各自的最优分数与位姿数？\n"
            "输入：docking 必填；offset 从第几条开始，limit 本页几条，默认 20。\n"
            "输出：按分数从好到差分页列出 id、分数、位姿数与有没有 PDB，"
            "末尾写明还剩多少、下一页从哪开始。\n"
            "边界：只读已登记的对接清单，不重新对接；分数缺失的分子排在最后并标出来。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking": {"type": "string", "description": "对接产物的 handle，如 artifact#3"},
                "offset": {"type": "integer", "description": "从第几条开始，默认 0"},
                "limit": {
                    "type": "integer",
                    "description": f"本页几条，默认 {DEFAULT_POSE_LIST}，上限 {MAX_POSE_LIST}",
                },
            },
            "required": ["docking"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：list_poses 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        entry, failure = _docking_entry(ledger, arguments, tool_name="list_poses")
        if failure is not None:
            return failure
        try:
            manifest = _read_manifest(entry, docking.MANIFEST_FILE)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        raw_results = [item for item in manifest.get("results") or [] if isinstance(item, dict)]
        if not raw_results:
            return ToolResult(
                output=f"{entry.handle} 里没有任何对接结果。",
                meta={"handle": str(entry.handle), "total": 0},
            )

        def score_of(item: dict[str, Any]) -> float:
            value = item.get("score")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return math.inf
            return float(value)

        ordered = sorted(raw_results, key=score_of)
        try:
            offset = _int_argument(arguments, "offset", 0, 0, len(ordered))
            limit = _int_argument(
                arguments, "limit", DEFAULT_POSE_LIST, 1, MAX_POSE_LIST
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        page = ordered[offset : offset + limit]
        lines = [
            f"{entry.handle} 共 {len(ordered)} 个分子，按分数从好到差；"
            f"本页 {len(page)} 条（offset={offset}）。"
        ]
        for index, item in enumerate(page, start=offset + 1):
            score = score_of(item)
            score_text = "没有分数记录" if math.isinf(score) else f"{score:.2f}"
            modes = item.get("modes")
            modes_text = f"{modes} 个模式" if isinstance(modes, int) else "模式数未知"
            pdb_text = "有 PDB" if str(item.get("pose_pdb") or "").strip() else "没有 PDB"
            lines.append(
                f"- {index}. {item.get('id') or '未命名'}：{score_text}，{modes_text}，{pdb_text}"
            )
        remaining = len(ordered) - (offset + len(page))
        if remaining > 0:
            lines.append(
                f"还有 {remaining} 条；下一页用 offset={offset + len(page)}。"
            )
        elif offset + len(page) < len(ordered):
            lines.append("这一页之后没有了。")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": str(entry.handle),
                "total": len(ordered),
                "offset": offset,
                "limit": limit,
                "count": len(page),
                "next_offset": offset + len(page) if remaining > 0 else None,
            },
        )


PROFILE_MODULES = (
    "ligand",
    "geometry",
    "contacts",
    "polar",
    "aromatic",
    "hydrophobic",
    "occupancy",
    "features",
    "quality",
)
PROFILE_CONTACTS_LIMIT = 8
PROFILE_LIMITATIONS_LIMIT = 6

_POLAR_KINDS = frozenset(
    {"ionic", "hydrogen-bond", "halogen-bond", "water-bridge", "metal-coordination"}
)
_AROMATIC_KINDS = frozenset({"pi-stacking", "cation-pi"})
_HYDROPHOBIC_KINDS = frozenset({"hydrophobic"})


def _interaction_group(
    items: Sequence[dict[str, Any]], kinds: frozenset[str]
) -> list[dict[str, Any]]:
    return [dict(item) for item in items if str(item.get("kind") or "") in kinds]


def _build_pose_profile(pose: Any, *, cutoff: float) -> dict[str, Any]:
    """单个位姿的九个模块；复用相互作用、冲突与疏水几何，缺数据不写零。"""
    from . import interactions as interactions_module

    ligand_atoms = tuple(pose.ligand_atoms)
    receptor_atoms = tuple(pose.receptor_atoms)
    provenance = dict(pose.provenance or {})
    quality_source = dict(pose.quality or {})

    ligand = {
        "available": True,
        "source_ref": pose.source_ref,
        "evidence_class": pose.evidence_class,
        "receptor_handle": pose.receptor_handle,
        "ligand_id": pose.ligand_id,
        "molecule": str(provenance.get("molecule") or ""),
        "pose_index": pose.pose_index,
        "heavy_atoms": len(ligand_atoms),
        "chemistry_source": pose.ligand_chem_source,
        "coordinate_frame": pose.coordinate_frame,
        "provenance": provenance,
    }

    if ligand_atoms:
        centroid = _centroid(ligand_atoms)
        xs = [atom.coord[0] for atom in ligand_atoms]
        ys = [atom.coord[1] for atom in ligand_atoms]
        zs = [atom.coord[2] for atom in ligand_atoms]
        box = provenance.get("box") if isinstance(provenance.get("box"), dict) else None
        box_center = box.get("center") if box else None
        box_size = box.get("size") if box else None
        has_center = _is_vector3(box_center)
        has_box = has_center and _is_vector3(box_size)
        if has_box:
            box_status = "available"
        elif has_center:
            box_status = "partial"
        elif provenance.get("source") == "docking":
            box_status = "unavailable"
        else:
            box_status = "not_applicable"
        inside = None
        distance_to_center = None
        if has_center:
            distance_to_center = round(_distance(centroid, box_center), 3)
        if has_box:
            inside = all(
                abs(centroid[axis] - float(box_center[axis])) <= float(box_size[axis]) / 2
                for axis in range(3)
            )
        geometry = {
            "available": True,
            "heavy_atoms": len(ligand_atoms),
            "centroid": [round(value, 3) for value in centroid],
            "bounding_box": {
                "min": [round(min(xs), 3), round(min(ys), 3), round(min(zs), 3)],
                "max": [round(max(xs), 3), round(max(ys), 3), round(max(zs), 3)],
            },
            "box_status": box_status,
            "box_center": list(box_center) if has_center else None,
            "box_size": list(box_size) if has_box else None,
            "distance_to_box_center": distance_to_center,
            "inside_box": inside,
        }
    else:
        geometry = {"available": False, "reason": "位姿里没有重原子"}

    if ligand_atoms and pose.ligand_text:
        interaction_result = interactions_module.compute(
            pose.receptor_text,
            pose.ligand_text,
            cutoff=cutoff,
            want_hbond=True,
            want_plip=True,
        )
        contacts = {
            "available": True,
            "cutoff": cutoff,
            "count": len(interaction_result.contacts),
            "items": [dict(item) for item in interaction_result.contacts],
        }
        interaction_items = [dict(item) for item in interaction_result.interactions]
        plip_ok = bool(interaction_result.plip_ok)
        plip_reason = str(interaction_result.plip_reason or "")
    else:
        interaction_result = None
        contacts = {"available": False, "reason": "位姿里没有重原子或位姿文本"}
        interaction_items = []
        plip_ok = False
        plip_reason = "位姿里没有重原子或位姿文本"

    polar_items = _interaction_group(interaction_items, _POLAR_KINDS)
    polar = {
        "available": True,
        "partial": not plip_ok,
        "plip_ok": plip_ok,
        "count": len(polar_items),
        "items": polar_items,
    }
    if not plip_ok:
        polar["plip_reason"] = plip_reason or "PLIP 未算成"

    if plip_ok:
        aromatic_items = _interaction_group(interaction_items, _AROMATIC_KINDS)
        aromatic = {
            "available": True,
            "count": len(aromatic_items),
            "items": aromatic_items,
        }
    else:
        aromatic = {
            "available": False,
            "reason": plip_reason or "PLIP 未算成，芳香作用无法判断",
        }

    if ligand_atoms:
        hydro_profile = _hydrophobic_profile(
            receptor_atoms,
            ligand_atoms,
            _hbonds(receptor_atoms, ligand_atoms),
            DEFAULT_HYDROPHOBIC_RADIUS,
        )
        hydrophobic_items = (
            _interaction_group(interaction_items, _HYDROPHOBIC_KINDS) if plip_ok else []
        )
        hydrophobic = {
            "available": True,
            "radius": DEFAULT_HYDROPHOBIC_RADIUS,
            "applicable": hydro_profile.total > 0,
            "hp_pairs": hydro_profile.pairs,
            "closest_contact": (
                None if not hydro_profile.closest else round(hydro_profile.closest, 2)
            ),
            "hm_total": hydro_profile.total,
            "hm_matched": hydro_profile.matched,
            "hm_matched_fraction": (
                round(hydro_profile.matched / hydro_profile.total, 3)
                if hydro_profile.total
                else None
            ),
            "unmatched": [
                {"atom": name, "hydrophobic_fraction": round(fraction, 3)}
                for name, fraction in hydro_profile.unmatched
            ],
            "buried_polar": [
                {
                    "atom": name,
                    "contacts": contacts_count,
                    "nearest_polar": nearest,
                    "distance": round(distance, 2) if nearest else None,
                }
                for name, contacts_count, nearest, distance in hydro_profile.buried
            ],
            "satisfied_polar": list(hydro_profile.satisfied),
            "note": "" if hydro_profile.total else "配体上没有疏水原子（HP / HM 不适用）",
            "plip": (
                {
                    "available": True,
                    "count": len(hydrophobic_items),
                    "items": hydrophobic_items,
                }
                if plip_ok
                else {"available": False, "reason": plip_reason or "PLIP 未算成，疏水作用无法判断"}
            ),
        }
    else:
        hydrophobic = {"available": False, "reason": "位姿里没有重原子"}

    if ligand_atoms:
        shape = pose_compare.shape_overlap(pose, pose)
        if shape.get("available", True):
            spacing = float((shape.get("parameters") or {}).get("spacing") or 0.0)
            voxel_count = int(shape.get("ref_voxels") or 0)
            receptor_heavy = [
                atom
                for atom in receptor_atoms
                if not atom.is_hetero and pdbtext.is_heavy(atom)
            ]
            buried = sum(
                1
                for atom in ligand_atoms
                if any(
                    _distance(atom.coord, other.coord) <= cutoff
                    for other in receptor_heavy
                )
            )
            occupancy = {
                "available": True,
                "method": "重原子 vdW 网格体积（与 compare_poses 共用口径）与接触残基",
                "voxel_count": voxel_count,
                "voxel_volume": round(voxel_count * spacing**3, 2) if spacing else None,
                "parameters": shape.get("parameters") or {},
                "contact_residue_count": contacts.get("count") if contacts.get("available") else None,
                "buried_atoms": buried,
                "buried_atom_fraction": round(buried / len(ligand_atoms), 3),
            }
        else:
            occupancy = {
                "available": False,
                "reason": str(shape.get("reason") or "网格体积算不出来"),
            }
    else:
        occupancy = {"available": False, "reason": "位姿里没有重原子"}

    if pose.ligand_mol is None:
        features = {
            "available": False,
            "reason": str(quality_source.get("chemistry_note") or "化学信息不可用"),
        }
    else:
        try:
            points = pharmacophore.feature_points(pose.ligand_mol)
        except Exception as error:  # noqa: BLE001 —— RDKit 化学特征失败按缺数据记
            features = {
                "available": False,
                "reason": f"药效特征提取失败（{type(error).__name__}：{error}）",
            }
        else:
            counts: dict[str, int] = {}
            for kind, _coord in points:
                counts[kind] = counts.get(kind, 0) + 1
            features = {
                "available": True,
                "method": "RDKit BaseFeatures.fdef 六类特征点（与 compare_poses / 药效团共用）",
                "count": len(points),
                "counts": counts,
                "points": [
                    {
                        "type": kind,
                        "position": [round(float(value), 3) for value in coord],
                    }
                    for kind, coord in points
                ],
            }

    receptor_heavy = [
        atom for atom in receptor_atoms if not atom.is_hetero and pdbtext.is_heavy(atom)
    ]
    ligand_heavy = [atom for atom in ligand_atoms if pdbtext.is_heavy(atom)]
    clashes = _clashes(receptor_atoms, ligand_atoms)
    nearest_receptor: float | None = None
    if receptor_heavy and ligand_heavy:
        nearest_receptor = min(
            _distance(receptor.coord, ligand.coord)
            for receptor in receptor_heavy
            for ligand in ligand_heavy
        )
    metals = sorted(
        {
            pdbtext.element_of(atom).upper()
            for atom in receptor_atoms
            if atom.is_hetero
            and pdbtext.element_of(atom).upper() in pose_compare.METAL_ELEMENTS
        }
    )
    box = provenance.get("box") if isinstance(provenance.get("box"), dict) else None
    if provenance.get("source") == "docking":
        box_status = "available" if box else "unavailable"
    else:
        box_status = "not_applicable"
    limitations: list[str] = []

    def _add_limitation(text: str) -> None:
        if text and text not in limitations:
            limitations.append(text)

    for item in quality_source.get("limitations") or ():
        _add_limitation(str(item))
    if quality_source.get("hydrogens") == "absent":
        _add_limitation("配体没有显式氢，氢键几何只按重原子近似")
    if not metals:
        _add_limitation("受体坐标里没有金属离子，金属配位作用无法判断")
    if not plip_ok and plip_reason:
        _add_limitation(f"PLIP 未算成：{plip_reason}")
    quality = {
        "available": True,
        "clashes": len(clashes),
        "clash_examples": [
            {
                "residue": label,
                "receptor_atom": receptor_atom,
                "ligand_atom": ligand_atom,
                "distance": round(float(distance), 2),
            }
            for label, receptor_atom, ligand_atom, distance in clashes[:10]
        ],
        "nearest_receptor_distance": (
            None if nearest_receptor is None else round(float(nearest_receptor), 3)
        ),
        "box_status": box_status,
        "box": box,
        "chemistry_available": quality_source.get("chemistry_available"),
        "chemistry_source": quality_source.get("chemistry_source"),
        "atom_mapping": quality_source.get("atom_mapping"),
        "hydrogens": quality_source.get("hydrogens"),
        "metals": metals,
        "strain": {
            "status": "unavailable",
            "reason": "构象应变需要力场计算，这里没有做",
        },
        "limitations": limitations,
    }

    return {
        "source_ref": pose.source_ref,
        "evidence_class": pose.evidence_class,
        "receptor_handle": pose.receptor_handle,
        "ligand_id": pose.ligand_id,
        "pose_index": pose.pose_index,
        "cutoff": cutoff,
        "modules": list(PROFILE_MODULES),
        "ligand": ligand,
        "geometry": geometry,
        "contacts": contacts,
        "polar": polar,
        "aromatic": aromatic,
        "hydrophobic": hydrophobic,
        "occupancy": occupancy,
        "features": features,
        "quality": quality,
    }


def _render_pose_profile(
    profile: Mapping[str, Any],
    *,
    handle: str,
    target: Path,
    reused: bool,
) -> str:
    ligand = profile["ligand"]
    detail_hint = f"完整明细见 {handle} 的 {pose_resolver.PROFILE_FILE}"
    header = (
        f"位姿画像 · {ligand.get('ligand_id') or '未命名'}"
        f"（来源 {ligand.get('source_ref')}；证据类别 {ligand.get('evidence_class')}）"
    )
    if reused:
        header += " · 复用已有产物"
    lines = [header]
    pose_part = f"，模式 {ligand.get('pose_index')}" if ligand.get("pose_index") else ""
    lines.append(
        f"配体：{ligand.get('heavy_atoms')} 个重原子，"
        f"化学来源 {ligand.get('chemistry_source') or '未知'}{pose_part}"
    )

    geometry = profile["geometry"]
    if geometry.get("available"):
        box_status = geometry.get("box_status")
        if box_status == "available":
            box_text = (
                f"盒子中心 {_vector_text(geometry['box_center'])}，"
                f"尺寸 {_vector_text(geometry['box_size'])}，"
                f"距盒子中心 {geometry['distance_to_box_center']:.2f} Å，"
                + ("在盒内" if geometry.get("inside_box") else "在盒外")
            )
        elif box_status == "partial":
            box_text = f"只记了盒子中心 {_vector_text(geometry['box_center'])}，缺尺寸"
        elif box_status == "unavailable":
            box_text = "产物没记盒子，距离与内外判定不可用"
        else:
            box_text = "非对接位姿，不适用盒子判定"
        lines.append(f"几何：质心 {_vector_text(geometry['centroid'])}；{box_text}")
    else:
        lines.append(f"几何：不可用（{geometry.get('reason')}）")

    contacts = profile["contacts"]
    if contacts.get("available"):
        nearest = ""
        if contacts["items"]:
            nearest = f"，最近 {contacts['items'][0]['distance']:.2f} Å"
        lines.append(
            f"接触：{contacts['count']} 个残基（≤ {float(contacts['cutoff']):g} Å{nearest}）"
        )
        if contacts["items"]:
            lines.extend(
                pose_compare.bounded_lines(
                    [
                        f"  {item['residue']}  {float(item['distance']):.2f} Å  "
                        f"{item['atoms']} 个原子"
                        for item in contacts["items"]
                    ],
                    limit=PROFILE_CONTACTS_LIMIT,
                    hint=detail_hint,
                )
            )
    else:
        lines.append(f"接触：不可用（{contacts.get('reason')}）")

    polar = profile["polar"]
    polar_note = "（PLIP 未算成，只含几何氢键，partial）" if polar.get("partial") else ""
    lines.append(f"极性作用：{polar.get('count', 0)} 条{polar_note}")
    aromatic = profile["aromatic"]
    if aromatic.get("available"):
        lines.append(f"芳香作用：{aromatic.get('count', 0)} 条")
    else:
        lines.append(f"芳香作用：不可用（{aromatic.get('reason')}）")

    hydrophobic = profile["hydrophobic"]
    if hydrophobic.get("available"):
        plip_part = hydrophobic.get("plip") or {}
        if plip_part.get("available"):
            plip_text = f"PLIP 疏水 {plip_part.get('count', 0)} 条"
        else:
            plip_text = f"PLIP 疏水不可用（{plip_part.get('reason')}）"
        if hydrophobic.get("applicable"):
            lines.append(
                f"疏水：HP 接触 {hydrophobic.get('hp_pairs')} 对，"
                f"HM 匹配 {hydrophobic.get('hm_matched')}/{hydrophobic.get('hm_total')}"
                f"（{float(hydrophobic.get('hm_matched_fraction') or 0) * 100:.0f}%），"
                f"白埋极性 {len(hydrophobic.get('buried_polar') or [])} 个；{plip_text}"
            )
        else:
            lines.append(f"疏水：{hydrophobic.get('note')}；{plip_text}")
    else:
        lines.append(f"疏水：不可用（{hydrophobic.get('reason')}）")

    occupancy = profile["occupancy"]
    if occupancy.get("available"):
        lines.append(
            f"占据：网格体积约 {occupancy.get('voxel_volume')} Å³"
            f"（{occupancy.get('voxel_count')} 个体素），"
            f"接触残基 {occupancy.get('contact_residue_count')} 个，"
            f"埋藏原子比例 {float(occupancy.get('buried_atom_fraction') or 0) * 100:.0f}%"
        )
    else:
        lines.append(f"占据：不可用（{occupancy.get('reason')}）")

    features = profile["features"]
    if features.get("available"):
        counts = features.get("counts") or {}
        detail = "、".join(f"{kind} {count}" for kind, count in sorted(counts.items()))
        lines.append(
            f"药效特征：{features.get('count')} 个" + (f"（{detail}）" if detail else "")
        )
    else:
        lines.append(f"药效特征：不可用（{features.get('reason')}）")

    quality = profile["quality"]
    box_status = quality.get("box_status")
    lines.append(
        f"质量：冲突 {quality.get('clashes')} 处，"
        f"最近受体重原子距离 {quality.get('nearest_receptor_distance')} Å，"
        f"盒子状态 {box_status}，化学信息 {quality.get('chemistry_available')}，"
        f"原子映射 {quality.get('atom_mapping')}，构象应变 {quality.get('strain', {}).get('status')}"
    )
    if quality.get("limitations"):
        lines.extend(
            pose_compare.bounded_lines(
                [f"  限制：{item}" for item in quality["limitations"]],
                limit=PROFILE_LIMITATIONS_LIMIT,
                hint=detail_hint,
            )
        )
    lines.append(f"完整明细：{handle}（{target / pose_resolver.PROFILE_FILE}）")
    lines.append(
        "下一步：用 compare_poses(reference=..., candidate=...) 把这个位姿与参考或候选比较。"
    )
    return "\n".join(lines)


def _run_pose_profile(
    ledger: SessionLedger,
    arguments: dict[str, Any],
    *,
    workspace: Any,
) -> ToolResult:
    try:
        cutoff = _number_argument(
            arguments, "cutoff", CONTACT_CUTOFF, MIN_CONTACT_CUTOFF, MAX_CONTACT_CUTOFF
        )
    except ToolError as error:
        return ToolResult(output=str(error), failed=True)
    source_raw = arguments.get("source")
    try:
        if source_raw is not None:
            ref = pose_resolver.parse_pose_ref(source_raw, label="source")
        else:
            docking_raw = str(arguments.get("docking") or "").strip()
            molecule_raw = str(arguments.get("molecule") or "").strip()
            if not docking_raw:
                return ToolResult(
                    output="缺少参数：profile 需要 source，或 docking 加 molecule。",
                    failed=True,
                )
            if not molecule_raw:
                return ToolResult(
                    output="缺少参数 molecule：对接产物要指定分子 id。", failed=True
                )
            ref = pose_resolver.PoseRef(source=docking_raw, molecule=molecule_raw)
        pose = pose_resolver.resolve_pose(ledger, workspace, ref)
    except ToolError as error:
        return ToolResult(output=str(error), failed=True)

    profile = _build_pose_profile(pose, cutoff=cutoff)
    provenance = dict(pose.provenance or {})
    source_handle = str(
        provenance.get("docking") or provenance.get("receptor") or pose.receptor_handle
    )
    parents: list[str] = []
    for candidate in (source_handle, pose.receptor_handle):
        if candidate and "#" in candidate and candidate not in parents:
            parents.append(candidate)
    params = {
        "source": pose.source_ref,
        "source_handle": source_handle,
        "ligand_id": pose.ligand_id,
        "molecule": str(provenance.get("molecule") or ""),
        "pose_index": pose.pose_index,
        "coordinate_frame": pose.coordinate_frame,
        "ligand_fingerprint": fingerprint_text(pose.ligand_text),
        "cutoff": cutoff,
        "schema_version": pose_resolver.PROFILE_SCHEMA_VERSION,
        "algorithm_version": pose_resolver.PROFILE_ALGORITHM_VERSION,
    }
    meta = {
        "source_ref": pose.source_ref,
        "source_handle": source_handle,
        "evidence_class": pose.evidence_class,
        "ligand_id": pose.ligand_id,
        "pose_index": pose.pose_index,
        "cutoff": cutoff,
        "limitations": profile["quality"].get("limitations") or [],
    }
    try:
        handle, target, reused = pose_resolver.write_pose_profile(
            ledger,
            profile,
            source_handle=source_handle,
            evidence_class=pose.evidence_class,
            parents=parents,
            stem="pose-profile",
            meta=meta,
            params=params,
            summary=f"位姿画像 · {pose.ligand_id}（{pose.evidence_class}）",
        )
    except OSError as error:
        return ToolResult(output=f"写位姿画像产物失败：{error}", failed=True)
    return ToolResult(
        output=_render_pose_profile(profile, handle=handle, target=target, reused=reused),
        meta={
            "handle": handle,
            "kind": pose_resolver.PROFILE_KIND,
            "reused": reused,
            "source_ref": pose.source_ref,
            "evidence_class": pose.evidence_class,
            "ligand_id": pose.ligand_id,
            "pose_index": pose.pose_index,
            "contacts": profile["contacts"].get("count"),
            "clashes": profile["quality"].get("clashes"),
            "limitations": profile["quality"].get("limitations") or [],
        },
    )


def _run_contacts_from_source(
    ledger: SessionLedger,
    arguments: dict[str, Any],
    *,
    workspace: Any,
) -> ToolResult:
    try:
        cutoff = _number_argument(
            arguments, "cutoff", CONTACT_CUTOFF, MIN_CONTACT_CUTOFF, MAX_CONTACT_CUTOFF
        )
        want_hbond = arguments.get("hbond")
        if want_hbond is not None and not isinstance(want_hbond, bool):
            raise ToolError("参数 hbond 应当是 true / false")
        compute_hbond = True if want_hbond is None else want_hbond
        want_plip = arguments.get("interactions")
        if want_plip is not None and not isinstance(want_plip, bool):
            raise ToolError("参数 interactions 应当是 true / false")
        ref = pose_resolver.parse_pose_ref(arguments.get("source"), label="source")
        pose = pose_resolver.resolve_pose(ledger, workspace, ref)
    except ToolError as error:
        return ToolResult(output=str(error), failed=True)

    contacts = _contacts(pose.receptor_atoms, pose.ligand_atoms, cutoff)
    clashes = _clashes(pose.receptor_atoms, pose.ligand_atoms)
    hbonds = _hbonds(pose.receptor_atoms, pose.ligand_atoms) if compute_hbond else []
    fingerprint: dict[str, list[_PlipHit]] | None = None
    fingerprint_note = ""
    if want_plip:
        fingerprint, fingerprint_note = plip_fingerprint(
            pose.receptor_text, pose.ligand_text
        )
    molecule = str(
        pose.provenance.get("molecule") or pose.ligand_id or pose.source_ref
    )
    name = str(pose.provenance.get("ligand_label") or "")
    meta: dict[str, Any] = {
        "molecule": molecule,
        "source_ref": pose.source_ref,
        "evidence_class": pose.evidence_class,
        "contacts": len(contacts),
        "hbonds": len(hbonds),
        "clashes": len(clashes),
    }
    if want_plip:
        if fingerprint_note:
            meta["interactions_error"] = fingerprint_note
        else:
            meta["interactions"] = {
                kind: len(items) for kind, items in (fingerprint or {}).items() if items
            }
    return ToolResult(
        output=_render_pose(
            molecule=molecule,
            name=name,
            pose=pose.source_ref,
            contacts=contacts,
            hbonds=hbonds,
            clashes=clashes,
            cutoff=cutoff,
            fingerprint=fingerprint,
            fingerprint_note=fingerprint_note,
        ),
        meta=meta,
    )


class PoseTool(Tool):
    """按 action 分派单个位姿与整份产物的几种只读读法。"""

    spec = ToolSpec(
        name="pose",
        description=(
            "这个位姿靠什么撑住、还有没有别的摆法、整份产物挤在哪、高分是不是虚的？\n"
            "输入：action 选 list / contacts / alternatives / coverage / hydrophobic / profile；"
            "docking 填对接产物（contacts 与 profile 可改用 source 对象，字段 source / "
            "ligand_id / molecule / pose_index，与 docking/molecule 二选一）；"
            "contacts、alternatives、hydrophobic 还要 molecule，coverage、list 不要。\n"
            "输出：list 按分数分页；contacts 给接触残基、氢键与冲突；alternatives 按占据空间聚簇；"
            "coverage 给整份产物的残基接触频次表；hydrophobic 给疏水匹配与脱水账；"
            "profile 给配体、几何、接触、极性/芳香/疏水作用、占据、药效特征与质量九个模块，"
            "登记 pose_profile 产物并返回 handle，缺数据写 unavailable 与原因。\n"
            "边界：只读动作不登记；profile 写出产物明细；距离由代码算；"
            "单个位姿的相互作用指纹用 contacts，整批分子的口袋分布用 coverage。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list",
                        "contacts",
                        "alternatives",
                        "coverage",
                        "hydrophobic",
                        "profile",
                    ],
                    "description": (
                        "list 分页列分子；contacts 接触与氢键；alternatives 多模式聚簇；"
                        "coverage 整份产物的接触频次表；hydrophobic 疏水匹配；profile 位姿画像"
                    ),
                },
                "docking": {
                    "type": "string",
                    "description": "对接产物的 handle，如 artifact#3；profile/contacts 可用 source 代替",
                },
                "molecule": {
                    "type": "string",
                    "description": "分子 id（dock 产物里的 id 列）；coverage、list 不需要",
                },
                "source": {
                    "type": "object",
                    "description": "位姿来源：受体 handle、对接产物 handle 或 pose:对象 ID；与 docking/molecule 二选一",
                    "properties": {
                        "source": {
                            "type": "string",
                            "description": "受体 handle、对接产物 handle 或 pose:对象 ID",
                        },
                        "ligand_id": {
                            "type": "string",
                            "description": "共晶配体选择器，如 LIG 或 LIG:A:101",
                        },
                        "molecule": {
                            "type": "string",
                            "description": "对接位姿的分子 id",
                        },
                        "pose_index": {
                            "type": "integer",
                            "description": "对接位姿模式号，从 1 开始，默认 1",
                        },
                    },
                    "required": ["source"],
                    "additionalProperties": False,
                },
                "offset": {
                    "type": "integer",
                    "description": "action=list：从第几条开始，默认 0",
                },
                "limit": {
                    "type": "integer",
                    "description": f"action=list：本页几条，默认 {DEFAULT_POSE_LIST}",
                },
                "cutoff": {
                    "type": "number",
                    "description": (
                        f"接触判据（埃），默认 {CONTACT_CUTOFF:g}，"
                        f"范围 {MIN_CONTACT_CUTOFF:g}–{MAX_CONTACT_CUTOFF:g}；"
                        "contacts、alternatives、coverage 用"
                    ),
                },
                "hbond": {
                    "type": "boolean",
                    "description": "action=contacts：是否算氢键，默认 true",
                },
                "interactions": {
                    "type": "boolean",
                    "description": (
                        "action=contacts：是否加 PLIP 交互指纹（盐桥 / π 堆积 / 疏水 / "
                        "卤键 / 水桥 / 金属配位），默认 false"
                    ),
                },
                "max_poses": {
                    "type": "integer",
                    "description": f"action=alternatives：最多看几个模式，默认 {DEFAULT_POSE_MODES}",
                },
                "jaccard": {
                    "type": "number",
                    "description": (
                        f"action=alternatives：判同簇的体积重叠下限，默认 {DEFAULT_ALT_JACCARD}"
                    ),
                },
                "top": {
                    "type": "integer",
                    "description": (
                        "action=alternatives 列几簇；action=coverage 列几个残基；"
                        "默认取各自动作的小值"
                    ),
                },
                "radius": {
                    "type": "number",
                    "description": (
                        f"action=hydrophobic：接触半径（埃），默认 {DEFAULT_HYDROPHOBIC_RADIUS:g}，"
                        f"范围 {MIN_HYDROPHOBIC_RADIUS:g}–{MAX_HYDROPHOBIC_RADIUS:g}"
                    ),
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    evidence_key = ("molecule",)
    context_argument = "ledger"
    workspace_argument = "workspace"
    workspace_optional = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        action = str(arguments.get("action") or "").strip().lower()
        if action not in (
            "list",
            "contacts",
            "alternatives",
            "coverage",
            "hydrophobic",
            "profile",
        ):
            return ToolResult(
                output=(
                    "action 只认 list / contacts / alternatives / coverage / hydrophobic / profile："
                    "先看有哪些分子用 list，单看一个位姿用 contacts，比较多个摆法用 alternatives，"
                    "看整份产物的口袋分布用 coverage，判断高分靠什么撑住用 hydrophobic，"
                    "要完整位姿画像用 profile。"
                ),
                failed=True,
            )
        source_raw = arguments.get("source")
        has_source = source_raw is not None
        has_legacy = bool(
            str(arguments.get("docking") or "").strip()
            or str(arguments.get("molecule") or "").strip()
        )
        if has_source and has_legacy:
            return ToolResult(
                output=(
                    "source 与 docking/molecule 只能二选一：共晶配体或 pose 对象用 source，"
                    "对接位姿用 docking 加 molecule。"
                ),
                failed=True,
            )
        ledger = arguments.get("ledger")
        workspace = arguments.get("workspace")
        if action == "profile":
            if not isinstance(ledger, SessionLedger):
                return ToolResult(
                    output="内核装配问题：pose 需要一个会话登记表，但这次调用没有拿到。",
                    failed=True,
                )
            return await asyncio.to_thread(
                _run_pose_profile, ledger, arguments, workspace=workspace
            )
        if has_source:
            if action == "contacts":
                if not isinstance(ledger, SessionLedger):
                    return ToolResult(
                        output="内核装配问题：pose 需要一个会话登记表，但这次调用没有拿到。",
                        failed=True,
                    )
                return await asyncio.to_thread(
                    _run_contacts_from_source,
                    ledger,
                    arguments,
                    workspace=workspace,
                )
            return ToolResult(
                output=(
                    f"action={action} 还不支持 source；用 docking 加 molecule，"
                    "或 action=contacts / profile 配 source。"
                ),
                failed=True,
            )
        if action == "list":
            return await ListPosesTool().run(arguments)
        if action == "contacts":
            return await AnalyzePoseTool().run(arguments)
        if action == "alternatives":
            return await AlternativePosesTool().run(arguments)
        if action == "coverage":
            return await ContactMapTool().run(arguments)
        if action == "hydrophobic":
            return await AnalyzeHydrophobicTool().run(arguments)
        return ToolResult(output="不支持的 action", failed=True)


class PoseGeometryTool(Tool):
    """质心、盒子内外、与最优位姿的 RMSD 与接触数。只读。"""

    spec = ToolSpec(
        name="pose_geometry",
        description=(
            "这个分子的位姿落在盒子的哪一侧、离最优摆法有多远？\n"
            "输入：docking 与 molecule 必填；max_poses 控制看几个模式；cutoff 是接触判据。\n"
            "输出：每个模式的配体重原子质心、到盒子中心的距离、与最优位姿的 RMSD、"
            "接触残基数与几何状态（盒子内外、摆法是否接近、有没有接触）。\n"
            "边界：RMSD 只在同一分子的模式之间按原子顺序配对，不做对称等价原子校正；"
            "盒子信息取自对接产物，没记盒子时距离与内外判定留空；只读，不登记。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking": {"type": "string", "description": "对接产物的 handle，如 artifact#3"},
                "molecule": {"type": "string", "description": "分子 id（dock 产物里的 id 列，不是序号）"},
                "max_poses": {
                    "type": "integer",
                    "description": f"最多看几个模式，默认 {DEFAULT_POSE_MODES}，上限 {MAX_POSE_MODES}",
                },
                "cutoff": {
                    "type": "number",
                    "description": (
                        f"接触判据（埃），默认 {CONTACT_CUTOFF:g}，"
                        f"范围 {MIN_CONTACT_CUTOFF:g}–{MAX_CONTACT_CUTOFF:g}"
                    ),
                },
            },
            "required": ["docking", "molecule"],
            "additionalProperties": False,
        },
    )
    primary_argument = "docking"
    evidence_key = ("molecule",)
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：pose_geometry 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        molecule = str(arguments.get("molecule") or "").strip()
        if not molecule:
            return ToolResult(
                output="缺少参数 molecule。它是 dock 产物里的 id 列，不是序号。", failed=True
            )
        try:
            cutoff = _number_argument(
                arguments, "cutoff", CONTACT_CUTOFF, MIN_CONTACT_CUTOFF, MAX_CONTACT_CUTOFF
            )
            max_poses = _int_argument(
                arguments, "max_poses", DEFAULT_POSE_MODES, 1, MAX_POSE_MODES
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        entry, failure = _docking_entry(ledger, arguments, tool_name="pose_geometry")
        if failure is not None:
            return failure
        try:
            manifest = _read_manifest(entry, docking.MANIFEST_FILE)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        results = manifest.get("results") or []
        record = next(
            (item for item in results if str(item.get("id") or "") == molecule), None
        )
        if record is None:
            available = [str(item.get("id") or "") for item in results][:MAX_IDS_SHOWN]
            listing = "、".join(available) if available else "（这份产物里一条结果都没有）"
            return ToolResult(
                output=(
                    f"{entry.handle} 里没有 id 为 {molecule} 的分子。"
                    f"可用的 id：{listing}"
                    + ("……" if len(results) > MAX_IDS_SHOWN else "")
                ),
                failed=True,
            )

        relative = str(
            record.get("pose_pdbqt") or record.get("pose_pdb") or ""
        ).strip()
        if not relative:
            return ToolResult(
                output=(
                    f"{molecule} 这条没有记位姿文件（PDB 与 PDBQT 都没有），"
                    "分数还在，几何算不了。"
                ),
                failed=True,
            )
        path = Path(str(entry.path)) / relative
        if not path.is_file():
            return ToolResult(
                output=f"产物里记的位姿文件不在了：{path}（目录被移动或清过？）",
                failed=True,
            )
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            return ToolResult(output=f"读位姿文件失败：{error}", failed=True)

        poses: list[tuple[int, tuple[pdbtext.AtomRecord, ...]]] = []
        skipped: list[int] = []
        for index, block in enumerate(_split_pdbqt_models(text)[:max_poses], start=1):
            try:
                document = pdbtext.parse(block)
            except pdbtext.PdbEditError:
                skipped.append(index)
                continue
            atoms = tuple(atom for atom in document.atoms if pdbtext.is_heavy(atom))
            if not atoms:
                skipped.append(index)
                continue
            poses.append((index, atoms))
        if not poses:
            return ToolResult(
                output=f"{molecule} 的位姿文件里读不出任何重原子，几何算不了。",
                failed=True,
            )

        receptor, failure = _receptor_of(ledger, entry, manifest)
        if failure is not None:
            return failure

        box = (manifest.get("receptor") or {}).get("box") or {}
        center = box.get("center")
        size = box.get("size")
        has_center = _is_vector3(center)
        has_box = has_center and _is_vector3(size)
        reference_index, reference_atoms = poses[0]
        reference_centroid = _centroid(reference_atoms)

        lines = [
            f"{molecule} 的 {len(poses)} 个模式（受体 {receptor.entry.handle}；"
            + (
                f"盒子中心 {_vector_text(center)}，尺寸 {_vector_text(size)}）"
                if has_box
                else (
                    f"盒子中心 {_vector_text(center)}，尺寸没记）"
                    if has_center
                    else "产物没记盒子中心与尺寸，距离与内外判定跳过）"
                )
            )
        ]
        outside = 0
        without_contacts = 0
        for index, atoms in poses:
            centroid = _centroid(atoms)
            parts = [f"质心 {_vector_text(centroid)}"]
            distance = None
            inside: bool | None = None
            if has_center:
                distance = _distance(centroid, center)
                parts.append(f"距盒子中心 {distance:.2f} 埃")
            if has_box:
                inside = all(
                    abs(centroid[axis] - float(center[axis])) <= float(size[axis]) / 2
                    for axis in range(3)
                )
                parts.append("质心在盒子内" if inside else "质心在盒子外")
                if not inside:
                    outside += 1
            contact_count = len(_contacts(receptor.atoms, atoms, cutoff))
            parts.append(f"接触 {contact_count} 个残基" if contact_count else "没有残基接触")
            if not contact_count:
                without_contacts += 1
            if index == reference_index:
                parts.append("最优位姿作参照")
                rmsd = 0.0
            else:
                rmsd = _paired_rmsd(reference_atoms, atoms)
                if rmsd is None:
                    parts.append("与最优位姿的重原子数不同，RMSD 不可比")
                else:
                    verdict = "摆法接近" if rmsd <= GEOMETRY_RMSD_TOLERANCE else "摆法不同"
                    parts.append(f"RMSD {rmsd:.2f} 埃（与最优位姿{verdict}）")
            lines.append(f"- 模式 {index}：" + "，".join(parts))

        summary = [
            f"几何状态：{len(poses)} 个模式可读",
            f"{outside} 个质心在盒子外" if has_box else "",
            f"{without_contacts} 个没有残基接触" if without_contacts else "",
        ]
        lines.append("；".join(item for item in summary if item) + "。")
        lines.append(
            f"RMSD 以模式 {reference_index} 为参照，按重原子顺序配对，"
            "不做对称等价原子校正；只在同一分子的模式之间比，不跨分子。"
        )
        if skipped:
            lines.append(f"读不出的模式：{'、'.join(str(item) for item in skipped)}")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "molecule": molecule,
                "modes": len(poses) + len(skipped),
                "parsed": len(poses),
                "reference_mode": reference_index,
                "centroid": [round(value, 3) for value in reference_centroid],
                "box_center": list(center) if has_center else None,
                "box_size": list(size) if has_box else None,
                "outside": outside if has_box else None,
                "without_contacts": without_contacts,
                "skipped": skipped,
            },
        )


def _is_vector3(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 3
        and all(
            isinstance(item, (int, float)) and not isinstance(item, bool)
            for item in value
        )
    )


def _centroid(atoms: Sequence[pdbtext.AtomRecord]) -> tuple[float, float, float]:
    count = len(atoms)
    return (
        sum(atom.coord[0] for atom in atoms) / count,
        sum(atom.coord[1] for atom in atoms) / count,
        sum(atom.coord[2] for atom in atoms) / count,
    )


def _vector_text(value: Sequence[float]) -> str:
    return "(" + ", ".join(f"{float(item):.2f}" for item in value) + ")"


def _pose_source_handles(pose: Any) -> list[str]:
    provenance = dict(pose.provenance or {})
    handles: list[str] = []
    for item in (
        pose.source_ref,
        provenance.get("docking"),
        provenance.get("receptor"),
        pose.receptor_handle,
    ):
        text = str(item or "").strip()
        if text and "#" in text and text not in handles:
            handles.append(text)
    return handles


def _render_new_comparison(
    result: Mapping[str, Any],
    *,
    handle: str,
    target: Path,
    reused: bool,
    top: int,
) -> str:
    comparability = dict(result.get("comparability") or {})
    reference = dict(result.get("reference") or {})
    candidate = dict(result.get("candidate") or {})
    detail_hint = f"完整明细见 {handle} 的 {pose_compare.COMPARISON_FILE}"
    header = (
        f"位姿比较 · {reference.get('ligand_id') or reference.get('source_ref')} "
        f"vs {candidate.get('ligand_id') or candidate.get('source_ref')}"
    )
    if reused:
        header += " · 复用已有产物"
    lines = [header]
    lines.append(
        f"参考：{reference.get('source_ref')}（{reference.get('ligand_id')}，"
        f"证据 {reference.get('evidence_class')}）"
    )
    lines.append(
        f"候选：{candidate.get('source_ref')}（{candidate.get('ligand_id')}，"
        f"证据 {candidate.get('evidence_class')}）"
    )
    comparable = bool(comparability.get("comparable"))
    mode = str(comparability.get("mode") or "")
    identity = comparability.get("identity")
    coverage = comparability.get("coverage")
    identity_text = "—" if identity is None else f"{float(identity):.3f}"
    coverage_text = "—" if coverage is None else f"{float(coverage):.3f}"
    comparable_text = f"可比性：{'可比' if comparable else '不可比'}（{mode}），同一性 {identity_text}，覆盖度 {coverage_text}"
    if comparability.get("limited"):
        comparable_text += "，limited（同源蛋白口袋对应不足）"
    lines.append(comparable_text)
    reasons = list(comparability.get("reasons") or [])
    if reasons:
        lines.extend(
            pose_compare.bounded_lines(
                [f"  原因：{item}" for item in reasons],
                limit=5,
                hint=detail_hint,
            )
        )
    transform = comparability.get("transform")
    if transform:
        lines.append(
            f"叠合：{transform.get('mode')}，配对 {transform.get('paired')}，"
            f"RMSD {float(transform.get('rmsd') or 0.0):.3f} Å"
        )
    elif comparable:
        lines.append("叠合：同一坐标直接比较，不做变换")
    else:
        lines.append("叠合：不可比，未计算变换与依赖坐标的指标")
    if not comparable:
        lines.append(
            f"完整明细：{handle}（{target / pose_compare.COMPARISON_FILE}）"
        )
        return "\n".join(lines)

    metrics = dict(result.get("metrics") or {})
    shape = metrics.get("shape")
    if shape is not None:
        if shape.get("available", True):
            spacing = (shape.get("parameters") or {}).get("spacing")
            lines.append(
                f"空间重叠：Jaccard {float(shape.get('jaccard') or 0):.3f}，"
                f"Dice {float(shape.get('dice') or 0):.3f}，"
                f"参考覆盖 {float(shape.get('coverage_ref') or 0):.3f}，"
                f"候选覆盖 {float(shape.get('coverage_cand') or 0):.3f}"
                + (f"，网格间距 {spacing} Å" if spacing is not None else "")
            )
        else:
            lines.append(f"空间重叠：不可用（{shape.get('reason')}）")

    mapping = metrics.get("mapping")
    if mapping is not None:
        if mapping.get("available"):
            rmsd = mapping.get("rmsd")
            rmsd_text = "无可靠整体 RMSD" if rmsd is None else f"{float(rmsd):.3f} Å"
            lines.append(
                f"原子映射：{mapping.get('method')}，RMSD {rmsd_text}，"
                f"匹配 {mapping.get('matched_atoms')} 个原子，"
                f"参考覆盖 {float(mapping.get('coverage_ref') or 0):.3f}，"
                f"候选覆盖 {float(mapping.get('coverage_cand') or 0):.3f}"
            )
        else:
            lines.append(
                f"原子映射：不可用（{mapping.get('method') or '无'}；{mapping.get('reason')}）"
            )

    interaction = metrics.get("interaction")
    if interaction is not None:
        if interaction.get("available", True):
            counts = interaction.get("counts") or {}
            partial = "（PLIP 未算成，partial）" if interaction.get("partial") else ""
            lines.append(
                f"相互作用：IFP Jaccard {float(interaction.get('jaccard_ifp') or 0):.3f}，"
                f"参考覆盖 {float(interaction.get('ref_coverage') or 0):.3f}，"
                f"候选覆盖 {float(interaction.get('cand_coverage') or 0):.3f}；"
                f"保留 {counts.get('retained', 0)}、缺失 {counts.get('missing', 0)}、"
                f"变化 {counts.get('changed', 0)}、新增 {counts.get('new', 0)}{partial}"
            )

            def _feature_line(item: Mapping[str, Any]) -> str:
                residue = item.get("residue") or item.get("residue_key") or ""
                kind = item.get("kind") or ""
                role = item.get("role") or ""
                return f"  {residue} · {kind}" + (f" · {role}" if role else "")

            for key, label in (
                ("retained_interactions", "保留"),
                ("missing_interactions", "缺失"),
                ("changed_interactions", "变化"),
                ("new_interactions", "新增"),
            ):
                items = list(interaction.get(key) or [])
                if not items:
                    continue
                lines.extend(
                    pose_compare.bounded_lines(
                        [f"{label}："] + [_feature_line(item) for item in items],
                        limit=top,
                        hint=detail_hint,
                    )
                )
        else:
            lines.append(f"相互作用：不可用（{interaction.get('reason')}）")

    pharmacophore = metrics.get("pharmacophore")
    if pharmacophore is not None:
        if pharmacophore.get("available", True):
            lines.append(
                f"药效特征：匹配 {pharmacophore.get('matched_count')}/"
                f"{pharmacophore.get('ref_feature_count')}（候选 "
                f"{pharmacophore.get('cand_feature_count')} 个），"
                f"容差 {pharmacophore.get('tolerance')} Å，"
                f"未匹配 参考 {len(pharmacophore.get('unmatched_ref') or [])} / "
                f"候选 {len(pharmacophore.get('unmatched_cand') or [])}"
            )
        else:
            lines.append(f"药效特征：不可用（{pharmacophore.get('reason')}）")

    quality = metrics.get("quality")
    if quality is not None:
        reference_quality = dict(quality.get("reference") or {})
        candidate_quality = dict(quality.get("candidate") or {})
        lines.append(
            f"质量：参考冲突 {reference_quality.get('clashes')} 处（最近 "
            f"{reference_quality.get('nearest_receptor_distance')} Å），"
            f"候选冲突 {candidate_quality.get('clashes')} 处（最近 "
            f"{candidate_quality.get('nearest_receptor_distance')} Å），"
            f"构象应变 {((quality.get('strain') or {}).get('status'))}"
        )
        limitations = list(quality.get("limitations") or [])
        if limitations:
            lines.extend(
                pose_compare.bounded_lines(
                    [f"  限制：{item}" for item in limitations],
                    limit=6,
                    hint=detail_hint,
                )
            )

    occupancy = result.get("occupancy_changes") or {}
    if occupancy.get("available", True):
        lines.append(
            f"占据变化：参考独有 {float(occupancy.get('reference_only_fraction') or 0) * 100:.1f}%，"
            f"候选独有 {float(occupancy.get('candidate_only_fraction') or 0) * 100:.1f}%；"
            f"新增接触 {len(occupancy.get('added_contacts') or [])} 个，"
            f"丢失接触 {len(occupancy.get('lost_contacts') or [])} 个，"
            f"新进入区域残基 {len(occupancy.get('new_region_residues') or [])} 个"
        )
    lines.append(f"完整明细：{handle}（{target / pose_compare.COMPARISON_FILE}）")
    return "\n".join(lines)


def _run_legacy_compare(
    ledger: SessionLedger,
    arguments: dict[str, Any],
    *,
    cutoff: float,
    top: int,
) -> ToolResult:
    pose_a, failure = _resolve_pose(
        ledger,
        {
            "docking": arguments.get("docking_a"),
            "molecule": arguments.get("molecule_a"),
        },
        tool_name="compare_poses",
    )
    if failure is not None:
        return failure
    pose_b, failure = _resolve_pose(
        ledger,
        {
            "docking": arguments.get("docking_b"),
            "molecule": arguments.get("molecule_b"),
        },
        tool_name="compare_poses",
    )
    if failure is not None:
        return failure

    receptor_a = str(getattr(pose_a.receptor, "handle", ""))
    receptor_b = str(getattr(pose_b.receptor, "handle", ""))
    if receptor_a != receptor_b:
        return ToolResult(
            output=(
                f"两份对接用的受体不同（{receptor_a or '未知'} 与 {receptor_b or '未知'}），"
                "坐标系不同，RMSD 与接触差异都没有意义。"
                "换用同一受体的两份对接再比。"
            ),
            failed=True,
        )

    lines = [
        f"两个位姿（受体 {receptor_a}）："
        f"a={pose_a.entry.handle}/{pose_a.molecule}，"
        f"b={pose_b.entry.handle}/{pose_b.molecule}"
    ]
    rmsd = _paired_rmsd(pose_a.ligand_atoms, pose_b.ligand_atoms)
    if rmsd is None:
        lines.append(
            f"配体原子数不同（a {len(pose_a.ligand_atoms)}、b {len(pose_b.ligand_atoms)}），"
            "不给整体 RMSD；下面只比接触与氢键。"
        )
    else:
        lines.append(
            f"配体 RMSD：{rmsd:.3f} 埃（同一坐标系直接量，按原子顺序配对，"
            "未做对称等价原子校正）"
        )

    contacts_a = {item.label: item for item in _contacts(
        pose_a.receptor_atoms, pose_a.ligand_atoms, cutoff
    )}
    contacts_b = {item.label: item for item in _contacts(
        pose_b.receptor_atoms, pose_b.ligand_atoms, cutoff
    )}
    shared = sorted(set(contacts_a) & set(contacts_b))
    only_a = sorted(set(contacts_a) - set(contacts_b))
    only_b = sorted(set(contacts_b) - set(contacts_a))
    lines.append(
        f"接触残基：共有 {len(shared)} 个，只在 a 有 {len(only_a)} 个，"
        f"只在 b 有 {len(only_b)} 个"
    )
    if shared:
        lines.append("  共有：" + "、".join(shared[:top]) + ("……" if len(shared) > top else ""))
    if only_a:
        lines.append("  只在 a：" + "、".join(only_a[:top]) + ("……" if len(only_a) > top else ""))
    if only_b:
        lines.append("  只在 b：" + "、".join(only_b[:top]) + ("……" if len(only_b) > top else ""))

    bonds_a = _hbonds(pose_a.receptor_atoms, pose_a.ligand_atoms)
    bonds_b = _hbonds(pose_b.receptor_atoms, pose_b.ligand_atoms)
    keys_a = {(bond.donor_label, bond.acceptor_label) for bond in bonds_a}
    keys_b = {(bond.donor_label, bond.acceptor_label) for bond in bonds_b}
    shared_bonds = sorted(keys_a & keys_b)
    only_bonds_a = sorted(keys_a - keys_b)
    only_bonds_b = sorted(keys_b - keys_a)
    lines.append(
        f"氢键：a {len(bonds_a)} 条、b {len(bonds_b)} 条，共有 {len(shared_bonds)} 条"
    )
    for label, items in (
        ("共有", shared_bonds),
        ("只在 a", only_bonds_a),
        ("只在 b", only_bonds_b),
    ):
        if not items:
            continue
        shown = "、".join(f"{donor}–{acceptor}" for donor, acceptor in items[:top])
        lines.append(f"  {label}：{shown}" + ("……" if len(items) > top else ""))
    lines.append(
        "只看两个具体的位姿；同一分子的多个摆法用 pose(action=alternatives)，"
        "整批的接触频次用 pose(action=coverage)。"
    )
    return ToolResult(
        output="\n".join(lines),
        meta={
            "receptor": receptor_a,
            "a": f"{pose_a.entry.handle}/{pose_a.molecule}",
            "b": f"{pose_b.entry.handle}/{pose_b.molecule}",
            "rmsd": None if rmsd is None else round(rmsd, 3),
            "shared_contacts": shared,
            "only_a": only_a,
            "only_b": only_b,
            "shared_hbonds": [f"{d}–{a}" for d, a in shared_bonds],
        },
    )


MAX_BATCH_REFERENCES = 12
MAX_BATCH_CANDIDATES = 24
MAX_BATCH_PAIRS = 24


def _pose_ref_schema(description: str, *, with_molecules: bool = False) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "source": {
            "type": "string",
            "description": "受体、对接产物或 pose:对象",
        },
        "ligand_id": {
            "type": "string",
            "description": "共晶配体选择器，如 LIG 或 LIG:A:101",
        },
        "molecule": {"type": "string", "description": "对接位姿分子 id"},
        "pose_index": {
            "type": "integer",
            "description": "对接位姿模式号，从 1 开始",
        },
    }
    if with_molecules:
        properties["molecules"] = {
            "type": "array",
            "items": {"type": "string"},
            "description": "对接产物里的分子 id 数组，可展开为多个候选",
        }
    return {
        "type": "object",
        "description": description,
        "properties": properties,
        "required": ["source"],
        "additionalProperties": False,
    }


def _compare_options(
    ledger: SessionLedger, arguments: dict[str, Any]
) -> tuple[dict[str, Any] | None, ToolResult | None]:
    alignment = str(arguments.get("alignment") or "auto").strip().lower()
    if alignment not in ("auto", "chain", "pocket"):
        return None, ToolResult(
            output=f"alignment 只认 auto / chain / pocket，收到 {alignment!r}",
            failed=True,
        )
    metrics_arg = arguments.get("metrics")
    if metrics_arg is not None:
        if not isinstance(metrics_arg, list):
            return None, ToolResult(output="metrics 要写成数组", failed=True)
        metrics_list: list[str] | None = [str(item) for item in metrics_arg]
    else:
        metrics_list = None
    pocket_handle = str(arguments.get("pocket") or "").strip()
    pocket_residues: list[dict[str, Any]] | None = None
    if pocket_handle:
        try:
            pocket_entry = ledger.get(pocket_handle)
        except Exception as error:
            return None, ToolResult(output=str(error), failed=True)
        pocket_info = align.pocket_residues_of(pocket_entry, ledger)
        if not pocket_info.get("residues"):
            return None, ToolResult(
                output=(
                    f"{pocket_handle} 里没有可用的口袋残基："
                    f"{pocket_info.get('note') or '没有残基列表'}"
                ),
                failed=True,
            )
        pocket_residues = list(pocket_info["residues"])
    return {
        "alignment": alignment,
        "metrics": metrics_list,
        "pocket_handle": pocket_handle,
        "pocket_residues": pocket_residues,
    }, None


def _pose_ref_dict(ref: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"source": ref.source}
    if ref.ligand_id is not None:
        item["ligand_id"] = ref.ligand_id
    if ref.molecule is not None:
        item["molecule"] = ref.molecule
    if ref.pose_index is not None:
        item["pose_index"] = ref.pose_index
    return item


def _pose_ref_label(ref: Any) -> str:
    return str(ref.molecule or ref.ligand_id or ref.source)


def _batch_pair_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    comparability = dict(result.get("comparability") or {})
    metrics = dict(result.get("metrics") or {})
    shape = dict(metrics.get("shape") or {})
    mapping = dict(metrics.get("mapping") or {})
    interaction = dict(metrics.get("interaction") or {})
    quality_block = dict(metrics.get("quality") or {})
    issues: list[str] = []
    if quality_block:
        for side, item in (
            ("参考", dict(quality_block.get("reference") or {})),
            ("候选", dict(quality_block.get("candidate") or {})),
        ):
            if item.get("clashes"):
                issues.append(f"{side}碰撞 {item.get('clashes')} 处")
        for item in quality_block.get("limitations") or []:
            text = str(item)
            if text not in issues:
                issues.append(text)
    return {
        "comparable": bool(comparability.get("comparable")),
        "mode": str(comparability.get("mode") or ""),
        "shape_jaccard": shape.get("jaccard") if shape.get("available", True) else None,
        "shape_available": bool(shape.get("available", True)) if shape else False,
        "mapping_rmsd": mapping.get("rmsd"),
        "mapping_available": bool(mapping.get("available")),
        "mapping_coverage_ref": mapping.get("coverage_ref"),
        "mapping_coverage_cand": mapping.get("coverage_cand"),
        "ifp_jaccard": interaction.get("jaccard_ifp"),
        "ifp_available": bool(interaction.get("available")),
        "ifp_partial": bool(interaction.get("partial")),
        "quality_issues": issues[:5],
    }


def _render_batch_comparison(
    records: Sequence[Mapping[str, Any]],
    *,
    handle: str,
    reused: bool,
    top: int,
    reference_count: int,
    candidate_count: int,
) -> str:
    header = (
        f"批量位姿比较 · {reference_count} 个参考 × {candidate_count} 个候选 · "
        f"{len(records)} 对"
    )
    if reused:
        header += " · 复用已有产物"
    lines = [header]
    lines.append(
        "候选              参考              可比性  shape  RMSD(覆盖)          IFP    质量"
    )
    for record in records[:top]:
        candidate_label = str(record.get("candidate_label") or "")[:16]
        reference_label = str(record.get("reference_label") or "")[:16]
        if record.get("status") != "ok":
            lines.append(
                f"  {candidate_label:<16}{reference_label:<16}失败："
                f"{record.get('error') or '未知错误'}"
            )
            continue
        summary = dict(record.get("summary") or {})
        comparable = "可比" if summary.get("comparable") else "不可比"
        shape = summary.get("shape_jaccard")
        shape_text = f"{float(shape):.3f}" if isinstance(shape, (int, float)) else "—"
        rmsd = summary.get("mapping_rmsd")
        if isinstance(rmsd, (int, float)):
            coverage_ref = summary.get("mapping_coverage_ref")
            coverage_cand = summary.get("mapping_coverage_cand")
            coverage = (
                f"{float(coverage_ref):.2f}/{float(coverage_cand):.2f}"
                if isinstance(coverage_ref, (int, float))
                and isinstance(coverage_cand, (int, float))
                else "—"
            )
            rmsd_text = f"{float(rmsd):.3f}({coverage})"
        else:
            rmsd_text = "—"
        ifp = summary.get("ifp_jaccard")
        ifp_text = f"{float(ifp):.3f}" if isinstance(ifp, (int, float)) else "—"
        if summary.get("ifp_partial"):
            ifp_text += "?"
        issues = summary.get("quality_issues") or []
        quality_text = "；".join(str(item) for item in issues[:2]) or "正常"
        lines.append(
            f"  {candidate_label:<16}{reference_label:<16}{comparable:<8}"
            f"{shape_text:<7}{rmsd_text:<20}{ifp_text:<7}{quality_text}"
        )
    if len(records) > top:
        lines.append(
            f"……另有 {len(records) - top} 对未显示（调大 top 或看产物 {handle} 的 pairs）。"
        )
    lines.append(f"完整矩阵与逐对明细见 {handle}（{pose_compare.BATCH_KIND}）。")
    return "\n".join(lines)


def _run_batch_compare(
    ledger: SessionLedger,
    workspace: Any,
    arguments: dict[str, Any],
    *,
    cutoff: float,
    top: int,
    options: Mapping[str, Any],
) -> ToolResult:
    raw_references = arguments.get("references")
    raw_candidates = arguments.get("candidates")
    if not isinstance(raw_references, list) or not raw_references:
        return ToolResult(
            output="references 要写成非空来源对象数组。", failed=True
        )
    if not isinstance(raw_candidates, list) or not raw_candidates:
        return ToolResult(
            output="candidates 要写成非空对象数组。", failed=True
        )
    if len(raw_references) > MAX_BATCH_REFERENCES:
        return ToolResult(
            output=(
                f"references 最多 {MAX_BATCH_REFERENCES} 个，收到 "
                f"{len(raw_references)} 个；按参考分批调用。"
            ),
            failed=True,
        )
    reference_entries: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_references):
        try:
            ref = pose_resolver.parse_pose_ref(raw, label=f"references[{index}]")
            pose = pose_resolver.resolve_pose(ledger, workspace, ref)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        reference_entries.append({"index": index, "ref": ref, "pose": pose})

    candidate_refs: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_candidates):
        if not isinstance(raw, Mapping):
            return ToolResult(
                output=(
                    f"candidates[{index}] 要写成对象，字段 source 与 molecules "
                    "或来源字段。"
                ),
                failed=True,
            )
        if "molecules" in raw:
            if "molecule" in raw or "ligand_id" in raw:
                return ToolResult(
                    output=(
                        f"candidates[{index}] 里 molecules 与 molecule / ligand_id "
                        "只能二选一。"
                    ),
                    failed=True,
                )
            source = str(raw.get("source") or "").strip()
            if not source:
                return ToolResult(
                    output=f"candidates[{index}].source 不能为空。", failed=True
                )
            raw_molecules = raw.get("molecules")
            if not isinstance(raw_molecules, list) or not raw_molecules:
                return ToolResult(
                    output=(
                        f"candidates[{index}].molecules 要写成非空分子 id 数组。"
                    ),
                    failed=True,
                )
            pose_index = raw.get("pose_index")
            for molecule_raw in raw_molecules:
                molecule = str(molecule_raw or "").strip()
                if not molecule:
                    return ToolResult(
                        output=(
                            f"candidates[{index}].molecules 里每一项都要是非空 id。"
                        ),
                        failed=True,
                    )
                item_payload: dict[str, Any] = {
                    "source": source,
                    "molecule": molecule,
                }
                if pose_index is not None:
                    item_payload["pose_index"] = pose_index
                try:
                    ref = pose_resolver.parse_pose_ref(
                        item_payload, label=f"candidates[{index}]"
                    )
                except ToolError as error:
                    return ToolResult(output=str(error), failed=True)
                candidate_refs.append({"ref": ref, "raw": item_payload})
        else:
            try:
                ref = pose_resolver.parse_pose_ref(raw, label=f"candidates[{index}]")
            except ToolError as error:
                return ToolResult(output=str(error), failed=True)
            candidate_refs.append({"ref": ref, "raw": dict(raw)})

    if len(candidate_refs) > MAX_BATCH_CANDIDATES:
        return ToolResult(
            output=(
                f"candidates 展开后最多 {MAX_BATCH_CANDIDATES} 个，收到 "
                f"{len(candidate_refs)} 个；按候选分批调用。"
            ),
            failed=True,
        )
    pair_count = len(reference_entries) * len(candidate_refs)
    if pair_count > MAX_BATCH_PAIRS:
        return ToolResult(
            output=(
                f"参考 × 候选最多 {MAX_BATCH_PAIRS} 对组合，收到 {pair_count} 对；"
                "减少参考或候选，分批调用。"
            ),
            failed=True,
        )

    candidate_entries: list[dict[str, Any]] = []
    for index, item in enumerate(candidate_refs):
        try:
            pose = pose_resolver.resolve_pose(ledger, workspace, item["ref"])
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        candidate_entries.append(
            {"index": index, "ref": item["ref"], "raw": item["raw"], "pose": pose}
        )

    cache: dict[str, Any] = {}
    records: list[dict[str, Any]] = []
    parent_handles: list[str] = []

    def remember_parents(pose: Any) -> None:
        for handle in _pose_source_handles(pose):
            if handle and handle not in parent_handles:
                parent_handles.append(handle)

    for reference_entry in reference_entries:
        reference_ref = reference_entry["ref"]
        reference_pose = reference_entry["pose"]
        remember_parents(reference_pose)
        reference_handles = _pose_source_handles(reference_pose)
        reference_handle = (
            reference_handles[0] if reference_handles else reference_pose.receptor_handle
        )
        for candidate_entry in candidate_entries:
            candidate_ref = candidate_entry["ref"]
            candidate_pose = candidate_entry["pose"]
            remember_parents(candidate_pose)
            candidate_handles = _pose_source_handles(candidate_pose)
            candidate_handle = (
                candidate_handles[0] if candidate_handles else candidate_pose.receptor_handle
            )
            record: dict[str, Any] = {
                "reference_index": reference_entry["index"],
                "candidate_index": candidate_entry["index"],
                "reference": _pose_ref_dict(reference_ref),
                "candidate": _pose_ref_dict(candidate_ref),
                "reference_label": _pose_ref_label(reference_ref),
                "candidate_label": _pose_ref_label(candidate_ref),
                "reference_handle": reference_handle,
                "candidate_handle": candidate_handle,
            }
            try:
                result = pose_compare.compare(
                    reference_pose,
                    candidate_pose,
                    alignment=str(options["alignment"]),
                    pocket_residues=options["pocket_residues"],
                    metrics=options["metrics"],
                    cutoff=cutoff,
                    cache=cache,
                )
            except Exception as error:
                record.update({"status": "failed", "error": str(error)})
            else:
                record.update(
                    {
                        "status": "ok",
                        "summary": _batch_pair_summary(result),
                        "result": result,
                    }
                )
            records.append(record)

    requested_metrics = (
        list(options["metrics"])
        if options["metrics"] is not None
        else list(pose_compare.METRICS)
    )
    reference_dicts = [_pose_ref_dict(item["ref"]) for item in reference_entries]
    candidate_dicts = [item["raw"] for item in candidate_entries]
    params = {
        "references": reference_dicts,
        "candidates": candidate_dicts,
        "alignment": str(options["alignment"]),
        "pocket": str(options["pocket_handle"] or ""),
        "metrics": requested_metrics,
        "cutoff": cutoff,
        "schema_version": pose_compare.SCHEMA_VERSION,
        "algorithm_version": pose_compare.ALGORITHM_VERSION,
    }
    failed_count = sum(1 for item in records if item["status"] != "ok")
    payload = {
        "schema_version": pose_compare.SCHEMA_VERSION,
        "algorithm_version": pose_compare.ALGORITHM_VERSION,
        "references": [
            {
                "index": item["index"],
                "source": _pose_ref_dict(item["ref"]),
                "handle": (
                    _pose_source_handles(item["pose"]) or [item["pose"].receptor_handle]
                )[0],
            }
            for item in reference_entries
        ],
        "candidates": [
            {
                "index": item["index"],
                "source": item["raw"],
                "handle": (
                    _pose_source_handles(item["pose"]) or [item["pose"].receptor_handle]
                )[0],
            }
            for item in candidate_entries
        ],
        "alignment": str(options["alignment"]),
        "pocket": str(options["pocket_handle"] or "") or None,
        "metrics": requested_metrics,
        "cutoff": cutoff,
        "pairs": records,
        "failed_count": failed_count,
        "limitations": [
            "批量比较只给逐对确定性指标，不排名、不给综合分数；不同骨架不给整体 RMSD。",
        ],
    }
    try:
        handle, target, reused = products.write_artifact(
            ledger,
            pose_compare.pose_comparisons_dir(),
            "pose-comparison-batch",
            params,
            pose_compare.BATCH_FILE,
            payload,
            kind=pose_compare.BATCH_KIND,
            summary=(
                f"批量位姿比较 · {len(reference_entries)} 参考 × "
                f"{len(candidate_entries)} 候选"
            ),
            parents=tuple(parent_handles),
            meta={
                "kind": pose_compare.BATCH_KIND,
                "stage": "comparison",
                "tool": "compare_poses",
                "schema_version": pose_compare.SCHEMA_VERSION,
                "algorithm_version": pose_compare.ALGORITHM_VERSION,
                "reference_count": len(reference_entries),
                "candidate_count": len(candidate_entries),
                "pair_count": len(records),
                "failed_count": failed_count,
                "alignment": str(options["alignment"]),
                "pocket": str(options["pocket_handle"] or "") or None,
                "metrics": requested_metrics,
            },
        )
    except OSError as error:
        return ToolResult(output=f"写批量位姿比较产物失败：{error}", failed=True)
    return ToolResult(
        output=_render_batch_comparison(
            records,
            handle=handle,
            reused=reused,
            top=top,
            reference_count=len(reference_entries),
            candidate_count=len(candidate_entries),
        ),
        meta={
            "handle": handle,
            "kind": pose_compare.BATCH_KIND,
            "reused": reused,
            "references": len(reference_entries),
            "candidates": len(candidate_entries),
            "pairs": len(records),
            "failed": failed_count,
            "schema_version": pose_compare.SCHEMA_VERSION,
            "algorithm_version": pose_compare.ALGORITHM_VERSION,
        },
    )


class ComparePosesTool(Tool):
    """两个位姿在同一受体坐标系里差在哪：配体 RMSD、接触残基、氢键。只读。"""

    spec = ToolSpec(
        name="compare_poses",
        description=(
            "同一个受体里，两个位姿差在哪？\n"
            "输入：旧写法 docking_a / molecule_a 与 docking_b / molecule_b 各一组；"
            "新写法 reference 与 candidate 各给来源对象（source / ligand_id / molecule / "
            "pose_index，受体、对接产物或 pose:对象）；批量写法 references 与 candidates"
            "（candidates 可给 molecules 展开）。可加 alignment（auto/chain/pocket）、"
            "pocket 口袋 handle、metrics 选 shape/mapping/interaction/pharmacophore/quality，"
            "省略时全部计算；三种写法互斥。\n"
            "输出：旧写法给配体 RMSD、接触残基与氢键差异；单对给可比性、叠合方式、空间重叠、"
            "原子映射、相互作用差异、药效特征匹配、质量限制与 pose_comparison 产物 handle；"
            "批量给逐对汇总表与 pose_comparison_batch 产物 handle；不同骨架不给整体 RMSD。\n"
            "边界：比较的是蛋白坐标系里的空间关系，不做配体自由叠合；只给比较证据，不给综合分数。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "docking_a": {"type": "string", "description": "旧写法：第一份对接产物的 handle"},
                "molecule_a": {"type": "string", "description": "旧写法：第一份里的分子 id"},
                "docking_b": {"type": "string", "description": "旧写法：第二份对接产物的 handle"},
                "molecule_b": {"type": "string", "description": "旧写法：第二份里的分子 id"},
                "reference": {
                    "type": "object",
                    "description": "新写法：参考位姿来源对象，字段 source / ligand_id / molecule / pose_index",
                    "properties": {
                        "source": {
                            "type": "string",
                            "description": "受体 handle、对接产物 handle 或 pose:对象 ID",
                        },
                        "ligand_id": {
                            "type": "string",
                            "description": "共晶配体选择器，如 LIG 或 LIG:A:101",
                        },
                        "molecule": {
                            "type": "string",
                            "description": "对接位姿的分子 id",
                        },
                        "pose_index": {
                            "type": "integer",
                            "description": "对接位姿模式号，从 1 开始，默认 1",
                        },
                    },
                    "required": ["source"],
                    "additionalProperties": False,
                },
                "candidate": {
                    "type": "object",
                    "description": "新写法：候选位姿来源对象，字段同 reference",
                    "properties": {
                        "source": {
                            "type": "string",
                            "description": "受体 handle、对接产物 handle 或 pose:对象 ID",
                        },
                        "ligand_id": {
                            "type": "string",
                            "description": "共晶配体选择器，如 LIG 或 LIG:A:101",
                        },
                        "molecule": {
                            "type": "string",
                            "description": "对接位姿的分子 id",
                        },
                        "pose_index": {
                            "type": "integer",
                            "description": "对接位姿模式号，从 1 开始，默认 1",
                        },
                    },
                    "required": ["source"],
                    "additionalProperties": False,
                },
                "alignment": {
                    "type": "string",
                    "enum": ["auto", "chain", "pocket"],
                    "description": "叠合方式：auto 自动选择，chain 整链 CA，pocket 局部口袋；默认 auto",
                },
                "pocket": {
                    "type": "string",
                    "description": "口袋产物 handle，用于局部口袋叠合与占据变化；可省略",
                },
                "metrics": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["shape", "mapping", "interaction", "pharmacophore", "quality"],
                    },
                    "description": "要算的模块，省略时全部计算",
                },
                "cutoff": {
                    "type": "number",
                    "description": (
                        f"接触判据（埃），默认 {CONTACT_CUTOFF:g}，"
                        f"范围 {MIN_CONTACT_CUTOFF:g}–{MAX_CONTACT_CUTOFF:g}"
                    ),
                },
                "top": {
                    "type": "integer",
                    "description": f"每类差异最多列几条，默认 {MAX_IDS_SHOWN}",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    )
    context_argument = "ledger"
    workspace_argument = "workspace"
    workspace_optional = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：compare_poses 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        try:
            cutoff = _number_argument(
                arguments, "cutoff", CONTACT_CUTOFF, MIN_CONTACT_CUTOFF, MAX_CONTACT_CUTOFF
            )
            top = _int_argument(arguments, "top", MAX_IDS_SHOWN, 1, MAX_IDS_SHOWN)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        workspace = arguments.get("workspace")
        old_present = any(
            str(arguments.get(name) or "").strip()
            for name in ("docking_a", "molecule_a", "docking_b", "molecule_b")
        )
        batch_present = any(
            arguments.get(name) is not None for name in ("references", "candidates")
        )
        single_present = any(
            arguments.get(name) is not None
            for name in ("reference", "candidate", "alignment", "pocket", "metrics")
        )
        if old_present and (single_present or batch_present):
            return ToolResult(
                output=(
                    "旧写法（docking_a/molecule_a/docking_b/molecule_b）与"
                    "新写法（reference/candidate 或 references/candidates，"
                    "含 alignment/pocket/metrics）只能二选一。"
                ),
                failed=True,
            )
        if old_present:
            return await asyncio.to_thread(
                _run_legacy_compare, ledger, arguments, cutoff=cutoff, top=top
            )
        if batch_present and (
            arguments.get("reference") is not None
            or arguments.get("candidate") is not None
        ):
            return ToolResult(
                output="批量写法 references/candidates 与单对 reference/candidate 只能二选一。",
                failed=True,
            )
        if not single_present and not batch_present:
            return ToolResult(
                output=(
                    "缺少参数：用 reference 与 candidate 两个来源对象，"
                    "或 references 与 candidates 批量比较，"
                    "或旧写法 docking_a/molecule_a 与 docking_b/molecule_b。"
                ),
                failed=True,
            )
        options, failure = await asyncio.to_thread(
            _compare_options, ledger, arguments
        )
        if failure is not None:
            return failure
        if batch_present:
            return await asyncio.to_thread(
                _run_batch_compare,
                ledger,
                workspace,
                arguments,
                cutoff=cutoff,
                top=top,
                options=options,
            )
        alignment = str(options["alignment"])
        metrics_list = options["metrics"]
        pocket_handle = str(options["pocket_handle"])
        pocket_residues = options["pocket_residues"]

        try:
            reference_ref = pose_resolver.parse_pose_ref(
                arguments.get("reference"), label="reference"
            )
            candidate_ref = pose_resolver.parse_pose_ref(
                arguments.get("candidate"), label="candidate"
            )
            reference_pose = await asyncio.to_thread(
                pose_resolver.resolve_pose, ledger, workspace, reference_ref
            )
            candidate_pose = await asyncio.to_thread(
                pose_resolver.resolve_pose, ledger, workspace, candidate_ref
            )
            result = await asyncio.to_thread(
                pose_compare.compare,
                reference_pose,
                candidate_pose,
                alignment=alignment,
                pocket_residues=pocket_residues,
                metrics=metrics_list,
                cutoff=cutoff,
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        reference_handles = _pose_source_handles(reference_pose)
        candidate_handles = _pose_source_handles(candidate_pose)
        reference_handle = (
            reference_handles[0] if reference_handles else reference_pose.receptor_handle
        )
        candidate_handle = (
            candidate_handles[0] if candidate_handles else candidate_pose.receptor_handle
        )
        parents: list[str] = []
        for handle in [*reference_handles, *candidate_handles]:
            if handle and handle not in parents:
                parents.append(handle)
        params = {
            "reference_handle": reference_handle,
            "candidate_handle": candidate_handle,
            "reference_source": reference_pose.source_ref,
            "candidate_source": candidate_pose.source_ref,
            "reference_coordinate_frame": reference_pose.coordinate_frame,
            "candidate_coordinate_frame": candidate_pose.coordinate_frame,
            "reference_ligand_fingerprint": fingerprint_text(reference_pose.ligand_text),
            "candidate_ligand_fingerprint": fingerprint_text(candidate_pose.ligand_text),
            "alignment": alignment,
            "pocket": pocket_handle,
            "metrics": list((result.get("parameters") or {}).get("metrics") or []),
            "cutoff": cutoff,
            "schema_version": pose_compare.SCHEMA_VERSION,
            "algorithm_version": pose_compare.ALGORITHM_VERSION,
        }
        try:
            handle, target, reused = await asyncio.to_thread(
                pose_compare.write_comparison,
                ledger,
                result,
                reference_handle=reference_handle,
                candidate_handle=candidate_handle,
                parents=parents,
                stem="pose-comparison",
                meta={
                    "alignment": alignment,
                    "pocket": pocket_handle or None,
                    "metrics": list((result.get("parameters") or {}).get("metrics") or []),
                },
                params=params,
                summary=(
                    f"位姿比较 · {reference_pose.ligand_id} vs {candidate_pose.ligand_id}"
                ),
            )
        except OSError as error:
            return ToolResult(output=f"写位姿比较产物失败：{error}", failed=True)
        comparability = dict(result.get("comparability") or {})
        return ToolResult(
            output=_render_new_comparison(
                result, handle=handle, target=target, reused=reused, top=top
            ),
            meta={
                "handle": handle,
                "kind": pose_compare.COMPARISON_KIND,
                "reused": reused,
                "reference_handle": reference_handle,
                "candidate_handle": candidate_handle,
                "comparable": bool(comparability.get("comparable")),
                "mode": str(comparability.get("mode") or ""),
                "schema_version": pose_compare.SCHEMA_VERSION,
                "algorithm_version": pose_compare.ALGORITHM_VERSION,
            },
        )


def _paired_rmsd(
    left: Sequence[pdbtext.AtomRecord],
    right: Sequence[pdbtext.AtomRecord],
) -> float | None:
    """按原子顺序配对算 RMSD。原子数不同时返回 None——那种数没有意义。"""
    if not left or len(left) != len(right):
        return None
    total = sum(
        _distance(one.coord, other.coord) ** 2 for one, other in zip(left, right)
    )
    return math.sqrt(total / len(left))


def domain_tools() -> list[Tool]:
    return [
        RankCandidatesTool(),
        AnnotateCandidatesTool(),
        ParetoFrontTool(),
        PoseTool(),
        PoseGeometryTool(),
        EfficiencyProfileTool(),
        ValidateDockingTool(),
        ComparePosesTool(),
        CompareComputationsTool(),
        InteractionKnowledgeTool(),
    ]


if __name__ == "__main__":  # pragma: no cover
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
