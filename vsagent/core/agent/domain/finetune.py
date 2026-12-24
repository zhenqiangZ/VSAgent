"""靶点内微调：用已测活性把 VCrossFormer 适配到当前受体。

这个模块是领域工具里**第三个调外部进程**的，也是最重的一个：训练在主环境里跑
（torch + dgl），CPU 上 5–10 分钟。主仓一行都不 import 它们。

## 什么时候该用

只有一种情形：**这个靶点上已经有几十到几百个实测活性，而便宜的 2D 模型给不出结构上的解释。**

回顾性实验（`docs/review.md` §4.4）在 PTP1B 上的读数：

| 训练化合物 | 测试集 ρ（26 个留出骨架） | 验证 RMSE |
|---|---|---|
| 零样本 | +0.077 | 1.66 |
| 100 | +0.036 | 0.53 |
| 300 | +0.178 | 0.49 |
| 726 | **+0.385**（3 种子 0.384 ± 0.017） | 0.50 |

表里的「零样本」一行是基线读数。当前流程固定走「微调 → 推理」，零样本不作为一条通道。

三件事必须同时记住：

1. **排序随数据量单调变好，但只有全量微调拿得到。** head-only（只训 `affinity_mlp`）
   把 RMSE 从 1.66 压到 1.16，ρ 却从 0.077 掉到 0.045——它学的是「这个靶点的活性
   大概在什么档位」，不是「谁比谁强」。
2. **它不会超过便宜的 2D 模型。** 微调后与 ECFP + LightGBM 打平（Δρ −0.024，
   CI [−0.27, +0.26]），而后者训练只要几秒。所以「几百个化合物、只要能排序」这个问题，
   先试 2D；微调的价值在于它给的是**结构模型**（可解释、可看口袋、可与对接共用坐标）。
3. **只对训练的这个口袋有效。** 一个靶点一份口袋，换靶点必须重训。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from vsagent.core.agent.state.ledger import (
    LedgerError,
    LigandSetHandle,
    ReceptorHandle,
    SessionLedger,
    expect_handle,
    fingerprint_parts,
)
from ..compute import device as compute_device
from ..compute import lease as compute_lease
from ..compute import limits as compute_limits
from ..compute import manager as compute_manager
from ..compute import protocol as compute_protocol
from ..tools import FailureKind, Tool, ToolError, ToolResult, ToolSpec
from .affinity_checks import validate_binding_ki
from . import affinity, downstream, ligand, pdbtext, products
from .compatibility import box_of, check_pocket_receptor, frame_of
from .docking import read_box

CONFORMER_SEED = 42
POCKET_RADIUS = 10.0
"""与训练一致：残基任一原子落在配体 10 Å 内就整条保留。改它模型就见另一个分布。"""

MIN_COMPOUNDS = 40
"""少于这个数直接拒绝。实验里 100 个训练点才是 ρ=0.04 的水平，40 个只够跑通流程。"""

DEFAULT_EPOCHS = 20
DEFAULT_LR = 1e-5
DEFAULT_BATCH = 32
DEFAULT_SPLIT = "scaffold"
DEFAULT_CONFORMER_JOBS = 4
MAX_CONFORMER_JOBS = 64
TRAIN_TIMEOUT = 5400.0
VAL_FRACTION = 0.2


def work_root() -> Path:
    """一次微调的全部产物。与 `score_affinity` 的产物同处一个家目录。"""
    return Path.home() / ".vsagent" / "finetune"


def conformer_cache_dir(items: Sequence[dict[str, Any]]) -> Path:
    """同一组配体与种子共用一份构象，不随训练设备/超参重算。

    旧布局把构象放在各次微调的工作目录里；这里按内容找一份已有的，找不到
    才建新目录。构象只由结构决定，与切分方式和设备无关。
    """
    canonical = [
        {"id": str(item.get("id") or ""), "smiles": str(item.get("smiles") or "")}
        for item in sorted(items, key=lambda row: str(row.get("id") or ""))
    ]
    key = fingerprint_parts(
        {"seed": CONFORMER_SEED, "stage": "fit_affinity", "items": canonical},
        length=16,
    )
    target = work_root() / "conformers" / key
    if (target / "result.json").is_file():
        return target
    for job_path in sorted(work_root().glob("*/conformers/job.json")):
        try:
            job = json.loads(job_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        params = job.get("params") or {}
        if params.get("stage") != "fit_affinity":
            continue
        if int(params.get("seed") or 0) != CONFORMER_SEED:
            continue
        existing = [
            {
                "id": str(item.get("id") or ""),
                "smiles": str(item.get("smiles") or ""),
            }
            for item in job.get("items") or []
        ]
        if sorted(existing, key=lambda row: row["id"]) == canonical:
            return job_path.parent
    return target


# ---------------------------------------------------------------------------
# 数据准备（与实验脚本共用同一份实现）
# ---------------------------------------------------------------------------
def cut_pocket(
    doc: "pdbtext.PdbDocument",
    ligand: Sequence[tuple[float, float, float]],
    radius: float = POCKET_RADIUS,
) -> tuple[str, int, int]:
    """按训练时的规则截口袋：**残基的任一原子落在配体 radius 内，就整条保留**。

    不能用「以质心为球心的球」：细长配体上两者差一倍（实测 1YPK 的 42 重原子配体，
    质心球留 217 个原子、配体表面留 602 个，而训练口袋的原子数中位数是 630）。
    """
    kept: set[Any] = set()
    for atom in doc.atoms:
        if atom.is_hetero:
            continue
        for x, y, z in ligand:
            if (
                abs(atom.x - x) <= radius
                and abs(atom.y - y) <= radius
                and abs(atom.z - z) <= radius
                and ((atom.x - x) ** 2 + (atom.y - y) ** 2 + (atom.z - z) ** 2)
                <= radius * radius
            ):
                kept.add(atom.key)
                break
    doomed = [
        line.index
        for line in doc.lines
        if line.atom is not None and line.atom.key not in kept
    ]
    trimmed = doc.drop(doomed)
    return trimmed.text, len(kept), len(trimmed.atoms)


def cut_box(
    doc: "pdbtext.PdbDocument",
    center: tuple[float, float, float],
    size: tuple[float, float, float],
) -> tuple[str, int, int]:
    """按口袋盒子截：残基的任一原子落在盒内，就整条保留。

    盒子来自定义口袋，与共晶配体那条路截出的不是同一份分布；只有用户明确
    指定口袋时才走这里，否则仍按共晶配体截。
    """
    cx, cy, cz = center
    hx, hy, hz = size[0] / 2, size[1] / 2, size[2] / 2
    inside: set[Any] = set()
    for atom in doc.atoms:
        if atom.is_hetero:
            continue
        if (
            abs(atom.x - cx) <= hx
            and abs(atom.y - cy) <= hy
            and abs(atom.z - cz) <= hz
        ):
            inside.add(atom.key)
    doomed = [
        line.index
        for line in doc.lines
        if line.atom is not None
        and (line.atom.is_hetero or line.atom.key not in inside)
    ]
    trimmed = doc.drop(doomed)
    return trimmed.text, len(inside), len(trimmed.atoms)


@dataclass(frozen=True)
class ReceptorInputs:
    """准备受体与口袋合起来决定的截取方式；两者只能走一条。"""

    pdb: Path
    center: tuple[float, float, float]
    ligand_coords: tuple[tuple[float, float, float], ...] = ()
    size: tuple[float, float, float] | None = None
    site: str = ""
    frame: str = ""


def embed_conformers(
    records: Sequence[dict[str, Any]], directory: Path, *, seed: int = CONFORMER_SEED
) -> tuple[dict[str, Path], list[str]]:
    """每个分子生成一个 3D 构象落盘；已有且 SMILES 没变就复用。

    **必须落盘**：训练脚本是子进程，只能读文件。ETKDGv3 嵌一次、MMFF 优化一次
    （没有 MMFF 参数时退 UFF，再不行就用嵌入出来的构象——模型要的是坐标，不要求
    构象是能量极小点）。
    """
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        manifest = {}

    paths: dict[str, Path] = {}
    failed: list[str] = []
    for record in records:
        cid = str(record["id"])
        smiles = str(record["smiles"])
        cached = manifest.get(cid) or {}
        target = directory / f"{_safe_name(cid)}.sdf"
        if cached.get("smiles") == smiles and target.is_file():
            paths[cid] = target
            continue

        written = embed_conformer_one(record, directory, seed=seed)
        if written is None:
            failed.append(cid)
            continue
        manifest[cid] = {"smiles": smiles, "file": written.name}
        paths[cid] = written

    products.write_json_atomic(manifest_path, manifest)
    return paths, failed


def embed_conformer_one(
    record: dict[str, Any], directory: Path, *, seed: int = CONFORMER_SEED
) -> Path | None:
    """给一条记录生成一个构象并返回落盘路径；失败返回 None。"""
    from rdkit import Chem
    from rdkit.Chem import AllChem

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    cid = str(record["id"])
    smiles = str(record["smiles"])
    target = directory / f"{_safe_name(cid)}.sdf"

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    mol = Chem.AddHs(mol)
    params = AllChem.ETKDGv3()
    params.randomSeed = seed
    if AllChem.EmbedMolecule(mol, params) != 0:
        params.useRandomCoords = True
        if AllChem.EmbedMolecule(mol, params) != 0:
            return None
    try:
        AllChem.MMFFOptimizeMolecule(mol, maxIters=200)
    except Exception:  # 没有 MMFF 参数：退 UFF，再不行保留嵌入构象
        try:
            AllChem.UFFOptimizeMolecule(mol, maxIters=200)
        except Exception:
            pass
    writer = Chem.SDWriter(str(target))
    writer.write(mol)
    writer.close()
    return target


def _safe_name(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in text)


def _smiles_id(smiles: str) -> str:
    """没有 ChEMBL 编号时给分子起一个安全又能区分的名字。

    原先直接拿 SMILES 当编号：里面的 `/` 会让训练数据的路径多切一层，
    互为镜像的两种写法（`C/C=C/C` 与 `C\\C=C\\C`）清洗之后还是同一个名字，
    标签与三维坐标错配，而训练全程不报错。指纹按 SMILES 算，两者都能避免。
    """
    return f"lig-{hashlib.sha1(smiles.encode('utf-8')).hexdigest()[:10]}"


def read_actives(path: Path) -> list[dict[str, Any]]:
    """从配体集里取 (id, SMILES, pChEMBL)，保留单位/关系符与来源列。

    两种布局都收：单个 CSV（如 ChEMBL actives），或产物目录（表在目录里的
    `ligands.csv`）。只认有 `pchembl_value` 列的表；缺列返回空表，由调用方给提示。
    读取走 `downstream.read_activity_table`（PR-02B 读取契约），不再手开 CSV。
    """
    class _CsvEntry:
        def __init__(self, p: Path) -> None:
            self.path = p
            self.handle = p.name
            self.meta: dict[str, Any] = {}

    try:
        table, _columns = downstream.read_activity_table(_CsvEntry(Path(path)))
    except downstream.ReadProblem as problem:
        raise ToolError(f"配体表读不出来：{problem.message}") from problem
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(table, start=1):
        pk = item["pchembl"]
        validate_binding_ki(item["row"], pk, item["source_index"] or index)
        identifier = item["chembl_id"]
        rows.append({
            "id": identifier or _smiles_id(item["smiles"]),
            "chembl_id": identifier,
            "smiles": item["smiles"],
            "pchembl": pk,
            "unit": item["unit"],
            "relation": item["relation"],
            "source_id": item["source_id"],
            "source_index": item["source_index"],
            "row": dict(item["row"]),
        })
    return rows


def dedupe_actives(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一个 SMILES 只留一行，重复测定的 pK 取中位数。

    ChEMBL 里一个化合物常有多条测定记录；按行训练等于给重复测定的化合物加权重，
    骨架切分也会把它们分到两侧。中位数对离群值不敏感，适合先合并再切分。

    没有 ChEMBL 编号的行只有一个按结构算出的占位编号。同一个结构后面出现真
    编号时，用它替换占位的那一个：名称决定训练数据目录与报告里的追查入口。
    """
    groups: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for record in records:
        smiles = str(record.get("smiles") or "").strip()
        if not smiles:
            continue
        chembl_id = str(record.get("chembl_id") or "")
        item = groups.get(smiles)
        if item is None:
            groups[smiles] = {
                "id": chembl_id or str(record.get("id") or "") or _smiles_id(smiles),
                "named": bool(chembl_id),
                "smiles": smiles,
                "values": [float(record["pchembl"])],
            }
            order.append(smiles)
        else:
            item["values"].append(float(record["pchembl"]))
            if chembl_id and not item["named"]:
                item["id"] = chembl_id
                item["named"] = True
    out: list[dict[str, Any]] = []
    for smiles in order:
        item = groups[smiles]
        values = sorted(item["values"])
        middle = len(values) // 2
        pk = (
            values[middle]
            if len(values) % 2
            else (values[middle - 1] + values[middle]) / 2
        )
        out.append({"id": item["id"], "smiles": smiles, "pchembl": pk})
    return out


@dataclass(frozen=True)
class SplitInfo:
    scaffolds: int
    degraded: bool
    method: str = "scaffold"


DEGRADED_NOTE = (
    "注意：骨架太少，切分退化成按分子切，训练与验证的骨架不再互斥，"
    "验证指标会虚高。"
)
"""退化切分的提醒。预演与结果各说一次，用同一句话，免得两处慢慢走散。"""


def scaffold_split(
    records: Sequence[dict[str, Any]], *, fraction: float = VAL_FRACTION, seed: int = 42
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], SplitInfo]:
    """按 Murcko 骨架整组切开，取一份做验证集。

    **不能随机切。** 随机切会让同一骨架同时出现在两侧，验证指标虚高 0.11–0.51
    （实验 §5.5）。这里按骨架分组、整组进同一侧，验证数字才对得上「新骨架」。
    骨架太少、一侧为空时退回按分子切；`degraded` 把这个退化告诉调用方，
    免得报告仍写着「骨架互斥」。
    """
    from rdkit import Chem
    from rdkit.Chem.Scaffolds import MurckoScaffold

    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        mol = Chem.MolFromSmiles(str(record["smiles"]))
        key = "（无环）"
        if mol is not None:
            try:
                key = MurckoScaffold.MurckoScaffoldSmiles(mol=mol, includeChirality=False) or key
            except Exception:
                key = "（无环）"
        groups.setdefault(key, []).append(record)

    ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
    total = len(records)
    train: list[dict[str, Any]] = []
    val: list[dict[str, Any]] = []
    for _key, items in ordered:
        if len(val) < total * fraction:
            val.extend(items)
        else:
            train.extend(items)
    info = SplitInfo(scaffolds=len(groups), degraded=False)
    if not train or not val:  # 骨架太少时退化成按分子切，并让调用方知道
        ordered_records = sorted(records, key=lambda item: item["id"])
        cut = max(1, int(len(ordered_records) * (1 - fraction)))
        return (
            ordered_records[:cut],
            ordered_records[cut:],
            SplitInfo(scaffolds=info.scaffolds, degraded=True),
        )
    return train, val, info


def count_scaffolds(records: Sequence[dict[str, Any]]) -> int:
    from rdkit import Chem
    from rdkit.Chem.Scaffolds import MurckoScaffold

    keys: set[str] = set()
    for record in records:
        mol = Chem.MolFromSmiles(str(record["smiles"]))
        if mol is None:
            keys.add("（无环）")
            continue
        try:
            key = MurckoScaffold.MurckoScaffoldSmiles(
                mol=mol, includeChirality=False
            )
        except Exception:
            key = ""
        keys.add(key or "（无环）")
    return len(keys)


def random_split(
    records: Sequence[dict[str, Any]], *, fraction: float = VAL_FRACTION, seed: int = 42
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], SplitInfo]:
    """按分子随机切；只用于用户明确要求与旧实验对齐的场景。"""
    import random

    ordered = sorted(records, key=lambda item: str(item["id"]))
    random.Random(seed).shuffle(ordered)
    if len(ordered) < 2:
        return ordered, [], SplitInfo(
            scaffolds=count_scaffolds(ordered), degraded=True, method="random"
        )
    cut = min(max(1, int(len(ordered) * (1 - fraction))), len(ordered) - 1)
    return (
        ordered[:cut],
        ordered[cut:],
        SplitInfo(
            scaffolds=count_scaffolds(ordered), degraded=False, method="random"
        ),
    )


def write_index(path: Path, records: Sequence[dict[str, Any]]) -> None:
    """写 PDBbind INDEX 格式：第一列 id、第四列 pK、行里带 `Ki=` 标注。"""
    lines = ["# 单靶点微调数据集（fit_affinity 生成）"]
    for record in records:
        pk = float(record["pchembl"])
        lines.append(
            f"{record['id']}  2.00  2020  {pk:.3f}  Ki={10 ** (-pk) * 1e9:.1f}nM      "
            f"// {record['id']}.pdf (LIG)"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class FitAffinityTool(Tool):
    """在某个靶点上微调 VCrossFormer。"""

    spec = ToolSpec(
        name="fit_affinity",
        description=(
            "这个靶点的实测活性够不够微调一个亲和力模型？\n"
            "输入：receptor 填已准备的受体，ligands 填带实测结合 Ki 的活性配体集，pocket 填定义好的口袋；confirm=true 才真训。\n"
            "输出：kind=model 的 artifact，之后交给 score_affinity 推理。\n"
            "边界：至少要 40 个去重后的化合物，重复测定先取中位数合并；不给 pocket 时受体必须留了共晶配体；给了 pocket 时按它的中心与盒子边长截，要求口袋与受体在同一条结构线上、坐标参照一致、来源结构指纹相同，不兼容直接报错，不改用共晶配体，也不自动换口袋；只对训练时的受体与口袋有效，训练单位固定 Ki，换受体、换口袋或换单位都要重训；40–100 个活性时排序力有限，结论要报样本量。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "receptor": {
                    "type": "string",
                    "description": (
                        "已准备的受体 handle（receptor#2）；没给 pocket 时要留了共晶配体"
                    ),
                },
                "pocket": {
                    "type": "string",
                    "description": (
                        "定义好的口袋 handle（pocket#4）；给了就按它的中心与盒子边长截受体，"
                        "受体可以没有共晶配体"
                    ),
                },
                "ligands": {
                    "type": "string",
                    "description": (
                        "带实测活性的配体集 handle（ligandset#3，含 pchembl_value 列）；"
                        "需要 pchembl_value、standard_type=Ki、standard_units=nM、assay_type=B"
                    ),
                },
                "mode": {
                    "type": "string",
                    "enum": ["full", "head"],
                    "description": (
                        "full=训全部参数（默认，能恢复排序）；"
                        "head=只训最后一层（只修绝对尺度，排序不变好）"
                    ),
                },
                "epochs": {
                    "type": "integer",
                    "description": f"训练轮数，默认 {DEFAULT_EPOCHS}；600 个化合物约 20 轮收敛",
                },
                "lr": {
                    "type": "number",
                    "description": f"学习率，默认 {DEFAULT_LR:g}；再大一点就会把预训练权重冲掉",
                },
                "seed": {"type": "integer", "description": "训练种子，默认 444"},
                "split": {
                    "type": "string",
                    "enum": ["scaffold", "random"],
                    "description": (
                        "训练/验证切分方式，默认 scaffold（骨架互斥，指标更可信）；"
                        "random 只用于与旧实验对齐"
                    ),
                },
                "batch": {
                    "type": "integer",
                    "description": f"训练批大小，默认 {DEFAULT_BATCH}",
                },
                "conformer_jobs": {
                    "type": "integer",
                    "description": (
                        f"生成构象时并行的工作进程数，默认 {DEFAULT_CONFORMER_JOBS}；"
                        "不得超过 VSA_COMPUTE_CPU_BUDGET（默认 8）"
                    ),
                },
                "device": {
                    "type": "string",
                    "enum": ["auto", "cpu", "cuda"],
                    "description": (
                        "训练设备，默认 auto（DTA 的 torch 能用 CUDA 就用，否则 CPU）；"
                        "显式 cuda 不可用时直接失败"
                    ),
                },
                "gpu_id": {
                    "type": "integer",
                    "description": "cuda 时用哪张卡，默认 0；同一张卡同一时刻只跑一个 GPU 任务",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "false（默认）只预演并报告将训练多少条；true 才真跑",
                },
            },
            "required": ["receptor", "ligands"],
            "additionalProperties": False,
        },
    )
    primary_argument = "receptor"
    # 训练用的是「受体 × 配体集 × 超参」这一组东西，换任何一项都是另一条证据。
    evidence_key = ("ligands",)
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：fit_affinity 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        raw_receptor = str(arguments.get("receptor") or "").strip()
        raw_ligands = str(arguments.get("ligands") or "").strip()
        raw_pocket = str(arguments.get("pocket") or "").strip()
        if not raw_receptor or not raw_ligands:
            return ToolResult(
                output="缺少参数：receptor 与 ligands 都要给。"
                       "先查看会话里已有的受体与配体集，再填它们的编号。",
                failed=True,
            )

        mode = str(arguments.get("mode") or "full").strip().lower()
        if mode not in ("full", "head"):
            return ToolResult(output=f"mode 只能是 full / head，收到 {mode!r}", failed=True)
        conformer_jobs = arguments.get("conformer_jobs")
        if conformer_jobs is None:
            try:
                conformer_jobs = min(
                    DEFAULT_CONFORMER_JOBS, compute_limits.cpu_budget()
                )
            except ValueError as error:
                return ToolResult(output=str(error), failed=True)
        try:
            epochs = int(arguments.get("epochs") or DEFAULT_EPOCHS)
            lr = float(arguments.get("lr") or DEFAULT_LR)
            seed = int(arguments.get("seed") or 444)
            conformer_jobs = int(conformer_jobs)
            gpu_id = int(arguments.get("gpu_id") or 0)
            batch = int(arguments.get("batch") or DEFAULT_BATCH)
        except (TypeError, ValueError) as error:
            return ToolResult(output=f"参数不是数字：{error}", failed=True)
        device = str(arguments.get("device") or "auto").strip().lower()
        if device not in ("auto", "cpu", "cuda"):
            return ToolResult(
                output=f"device 只能是 auto / cpu / cuda，收到 {device!r}", failed=True
            )
        if not 0 <= gpu_id <= 15:
            return ToolResult(output=f"gpu_id 要在 0 到 15 之间（现在是 {gpu_id}）", failed=True)
        split_name = str(arguments.get("split") or DEFAULT_SPLIT).strip().lower()
        if split_name not in ("scaffold", "random"):
            return ToolResult(
                output=f"split 只能是 scaffold / random，收到 {split_name!r}",
                failed=True,
            )
        if not 1 <= batch <= 512:
            return ToolResult(output=f"batch 要在 1 到 512 之间（现在是 {batch}）", failed=True)
        if not 1 <= epochs <= 200:
            return ToolResult(output=f"epochs 要在 1–200 之间（现在是 {epochs}）", failed=True)
        if not 1e-6 <= lr <= 1e-2:
            return ToolResult(output=f"lr 要在 1e-6 到 1e-2 之间（现在是 {lr}）", failed=True)
        if not 1 <= conformer_jobs <= MAX_CONFORMER_JOBS:
            return ToolResult(
                output=(
                    f"conformer_jobs 要在 1 到 {MAX_CONFORMER_JOBS} 之间"
                    f"（现在是 {conformer_jobs}）"
                ),
                failed=True,
            )
        confirm = bool(arguments.get("confirm"))

        report = await asyncio.to_thread(
            _preflight, ledger, raw_receptor, raw_ligands, raw_pocket
        )
        if report.problems:
            head = "还不能开始训练：" if not confirm else "confirm=true 被拒绝，训练没有启动："
            tail = (
                "补齐后再加 confirm=true 真跑。"
                if not confirm
                else "补齐后重新调用；这一轮没有写盘、没有占用 GPU。"
            )
            lines = [item.text for item in report.problems]
            if report.pocket_state == "invalid":
                lines.append(
                    "这次调用已经给了 pocket，训练不会改用共晶配体，也不会自动寻找其他口袋。"
                )
            return ToolResult(
                output=head + "\n- " + "\n- ".join(lines) + "\n" + tail,
                failed=confirm,
                meta={"problem_codes": [item.code for item in report.problems]},
            )

        receptor = report.receptor
        ligands = report.ligands
        receptor_inputs = report.receptor_inputs
        actives = report.actives
        raw_count = report.raw_count
        pocket = report.pocket
        try:
            if split_name == "random":
                train, val, split = await asyncio.to_thread(
                    random_split, actives, seed=seed
                )
            else:
                train, val, split = await asyncio.to_thread(
                    scaffold_split, actives, seed=seed
                )
        except ImportError as error:
            return ToolResult(
                output=f"切分骨架需要化学库（{error}）。pip install -r requirements.txt",
                failed=True,
                failure_kind=FailureKind.DEPENDENCY,
            )

        if not confirm:
            values = [item["pchembl"] for item in actives]
            split_label = (
                "随机切分" if split.method == "random" else "按骨架切开"
            )
            notes = [
                f"预演：{ligands.handle} 原始 {raw_count} 条，去重后 "
                f"{len(actives)} 个化合物"
                f"（pK {min(values):.2f}–{max(values):.2f}，中位 "
                f"{sorted(values)[len(values) // 2]:.2f}），"
                f"{split.scaffolds} 个 Murcko 骨架，受体 {receptor.handle}。",
                f"{split_label}：{len(train)} 训练 / {len(val)} 验证"
                "（构象生成后可能再少几条）。",
            ]
            if pocket is not None:
                notes.append(
                    f"口袋用 {pocket.handle}（{pocket.meta.get('site') or '未命名位点'}），"
                    "按它的中心与盒子边长截受体；"
                    "截出的分布与共晶配体那条路不同。"
                )
            if split.degraded:
                notes.append(DEGRADED_NOTE)
            if split.method == "random":
                notes.append("随机切分会让同一骨架落在两侧，验证指标会虚高；只用于与旧实验对齐。")
            notes.append(
                f"模式 {mode}、{epochs} 轮、lr {lr:g}、batch {batch}、种子 {seed}；"
                f"构象并行 {conformer_jobs} 个进程，CPU 上预计 5–10 分钟。"
            )
            notes.append("确认无误后用同一个调用加 confirm=true 真跑。")
            return ToolResult(output="\n".join(notes))

        return await self._fit(
            ledger,
            receptor=receptor,
            ligands=ligands,
            receptor_inputs=receptor_inputs,
            pocket=pocket,
            actives=actives,
            train=train,
            val=val,
            split=split,
            raw_count=raw_count,
            mode=mode,
            epochs=epochs,
            lr=lr,
            seed=seed,
            conformer_jobs=conformer_jobs,
            device=device,
            gpu_id=gpu_id,
            split_name=split_name,
            batch=batch,
        )

    async def _fit(
        self,
        ledger: SessionLedger,
        *,
        receptor: Any,
        ligands: Any,
        receptor_inputs: ReceptorInputs,
        pocket: Any,
        actives: Sequence[dict[str, Any]],
        train: Sequence[dict[str, Any]],
        val: Sequence[dict[str, Any]],
        split: SplitInfo,
        raw_count: int,
        mode: str,
        epochs: int,
        lr: float,
        seed: int,
        conformer_jobs: int,
        device: str,
        gpu_id: int,
        split_name: str,
        batch: int,
    ) -> ToolResult:
        try:
            ligand.require_chem()
        except ToolError as error:
            return error.as_result()
        for module_name, purpose in (
            ("torch", "微调训练（模型与优化器）"),
            ("dgl", "微调训练（图网络消息传递）"),
            ("rdkit",
             "构象生成、骨架切分与训练数据写盘"),
        ):
            try:
                __import__(module_name)
            except ImportError as error:
                return ToolResult(
                    output=(
                        f"微调缺少依赖 {module_name}（用于{purpose}）：{error}。"
                        "主环境需要 torch、dgl 与 rdkit 才能训练；装好后重试。"
                    ),
                    failed=True,
                    failure_kind=FailureKind.DEPENDENCY,
                )
        try:
            python = affinity.dta_python()
            dta = affinity.dta_root()
        except Exception as error:
            return ToolResult(
                output=f"微调需要 DTA 模型与主环境依赖：{error}",
                failed=True,
                failure_kind=FailureKind.DEPENDENCY,
            )

        device_note = ""
        try:
            resolved_device = await asyncio.to_thread(
                compute_device.resolve_device, device, gpu_id
            )
        except compute_device.DeviceError as error:
            return ToolResult(output=str(error), failed=True)
        if resolved_device == "cuda":
            ready, detail = await asyncio.to_thread(affinity.cuda_probe, python)
            if not ready:
                if device == "cuda":
                    return ToolResult(
                        output=(
                            f"主环境 Python 的 torch 不能用 CUDA（{detail}）。"
                            "显式指定 cuda 时不退回 CPU；装带 CUDA 的 torch 后重试，"
                            "或把 device 改成 auto / cpu。"
                        ),
                        failed=True,
                        failure_kind=FailureKind.DEPENDENCY,
                    )
                resolved_device = "cpu"
                device_note = (
                    f"nvidia-smi 看得到 GPU，但主环境的 torch 不能用 CUDA（{detail}），"
                    "本次在 CPU 上训练。\n"
                )

        fingerprint_inputs: dict[str, Any] = {
            "receptor": str(receptor.fingerprint or ""),
            "ligands": str(ligands.fingerprint or ""),
            "mode": mode,
            "epochs": epochs,
            "lr": lr,
            "seed": seed,
            "pocket_radius": POCKET_RADIUS,
        }
        if pocket is not None:
            # 换口袋就是换了一条科学条件；没给口袋时沿用旧指纹，已有模型还能复用。
            fingerprint_inputs["pocket"] = str(pocket.fingerprint or "")
        if resolved_device != "cpu":
            # CPU 训练沿用旧指纹，已有模型还能复用；GPU 是另一条科学条件。
            fingerprint_inputs["device"] = resolved_device
        fingerprint_inputs["label_policy"] = "binding_ki_nm_v1"
        if split_name != DEFAULT_SPLIT:
            fingerprint_inputs["split"] = split_name
        if batch != DEFAULT_BATCH:
            fingerprint_inputs["batch"] = batch
        fingerprint = fingerprint_parts(fingerprint_inputs, length=16)
        existing = [
            item
            for item in await asyncio.to_thread(
                ledger.find,
                kind="artifact",
                fingerprint=fingerprint,
                include_archived=True,
            )
            if str(item.meta.get("kind") or "") == "model"
        ]
        if existing:
            return ToolResult(
                output=(
                    f"同一组输入已经微调过：{existing[0].handle}（未重跑）。"
                    "换 epochs / lr / 种子才会得到另一份。"
                ),
                meta={"handle": str(existing[0].handle), "reused": True},
            )

        work = work_root() / fingerprint
        try:
            await asyncio.to_thread(work.mkdir, parents=True, exist_ok=True)
        except OSError as error:
            return ToolResult(output=f"建工作目录失败：{error}", failed=True)

        # 1) 口袋：给了口袋 artifact 就按它的盒子截，否则从共晶配体截
        def _cut_pocket() -> tuple[str, list[Any], int]:
            doc = pdbtext.parse(
                receptor_inputs.pdb.read_text(encoding="utf-8", errors="replace")
            )
            protein_only, _groups = pdbtext.strip_hetero(doc)
            if receptor_inputs.size is not None:
                return cut_box(protein_only, receptor_inputs.center, receptor_inputs.size)
            return cut_pocket(protein_only, receptor_inputs.ligand_coords)

        pocket_text, residues, atoms = await asyncio.to_thread(_cut_pocket)
        pocket_path = work / "pocket.pdb"
        if atoms == 0:
            return ToolResult(
                output="截出来的口袋是空的——检查受体坐标与口袋中心是否在同一坐标系。",
                failed=True,
            )
        try:
            await asyncio.to_thread(pocket_path.write_text, pocket_text, encoding="utf-8")
        except OSError as error:
            return ToolResult(output=f"写口袋文件失败：{error}", failed=True)

        # 2) 构象（切分在预演那一步已经算过，train/val 传进来）
        conformer_items = [
            {"id": str(item["id"]), "smiles": str(item["smiles"])}
            for item in train + val
        ]
        conformer_work = await asyncio.to_thread(conformer_cache_dir, conformer_items)
        try:
            conformers = await compute_manager.run(
                "conformers",
                conformer_work,
                {"seed": CONFORMER_SEED, "stage": "fit_affinity"},
                conformer_items,
                policy={
                    **compute_protocol.DEFAULT_POLICY,
                    "include_oversized": True,
                },
                seed=CONFORMER_SEED,
                jobs=min(conformer_jobs, len(conformer_items)),
            )
        except compute_manager.ComputeError as error:
            return ToolResult(
                output=f"生成构象的计算进程没能完成：{error}", failed=True
            )
        paths = {
            str(row["id"]): Path(str(row["sdf"]))
            for row in conformers.records
            if row.get("status") == "ok" and row.get("sdf")
        }
        failed = [
            str(row["id"])
            for row in conformers.records
            if row.get("status") != "ok"
        ]
        usable = [item for item in train + val if item["id"] in paths]
        train_ids = [item["id"] for item in train if item["id"] in paths]
        val_ids = [item["id"] for item in val if item["id"] in paths]
        if not train_ids or not val_ids:
            return ToolResult(output="构象生成后训练或验证集为空，放弃。", failed=True)

        data_dir = work / "data"
        index_path = work / "INDEX"
        split_path = work / "split.json"

        def _write_dataset() -> None:
            for item in usable:
                directory = data_dir / item["id"]
                directory.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(paths[item["id"]], directory / f"{item['id']}_ligand.sdf")
                shutil.copyfile(pocket_path, directory / f"{item['id']}_pocket.pdb")
            write_index(index_path, usable)
            products.write_json_atomic(
                split_path, {"train": train_ids, "val": val_ids, "test": []}
            )

        try:
            await asyncio.to_thread(_write_dataset)
        except OSError as error:
            return ToolResult(output=f"写训练数据目录失败：{error}", failed=True)

        spec = {
            "target": str(receptor.handle),
            "data_dir": str(data_dir),
            "index": str(index_path),
            "split": str(split_path),
            "pocket": str(pocket_path),
            "out_dir": str(work / "out"),
            "base_checkpoint": str(
                dta / "out" / "model" / "best_model_08-25-14-54-57_rmse.pth"
            ),
            "smiles": {item["id"]: item["smiles"] for item in usable},
            "epochs": epochs,
            "lr": lr,
            "batch": batch,
            "seed": seed,
            "head_only": mode == "head",
            "device": resolved_device,
        }
        spec_path = work / "spec.json"
        try:
            await asyncio.to_thread(products.write_json_atomic, spec_path, spec)
        except OSError as error:
            return ToolResult(output=f"写训练配置失败：{error}", failed=True)
        if not await asyncio.to_thread(Path(spec["base_checkpoint"]).is_file):
            return ToolResult(
                output=f"基座权重不在：{spec['base_checkpoint']}",
                failed=True,
            )

        # 3) 训练（子进程，主环境）
        #
        # 用可取消的子进程接口，不用线程里跑 `subprocess.run`：取消只结束等待，
        # 线程里的进程收不到信号，界面显示已中断而训练还在占 CPU、还在写同一
        # 份输出目录；超时上限是 90 分钟，这段时间足够把后面的重跑搅乱。
        script = Path(__file__).with_name("fit_train.py")
        gpu_lease: compute_lease.GpuLease | None = None
        if resolved_device == "cuda":
            try:
                gpu_lease = await compute_lease.acquire(
                    gpu_id, purpose="affinity_fit"
                )
            except compute_lease.LeaseError as error:
                return ToolResult(output=str(error), failed=True)
        train_log = work / "logs" / "train.log"
        try:
            run = await compute_manager.run_command(
                [python, str(script), str(spec_path)],
                cwd=work,
                timeout=TRAIN_TIMEOUT,
                log_path=train_log,
                env=_training_env(dta, gpu_lease.env if gpu_lease is not None else None),
            )
        except OSError as error:
            return ToolResult(output=f"起训练进程失败：{error}", failed=True)
        finally:
            if gpu_lease is not None:
                gpu_lease.release()

        output = run.output
        if run.timed_out:
            return ToolResult(
                output=(
                    f"训练超过 {TRAIN_TIMEOUT:g} 秒仍未结束，已放弃。"
                    f"产物在 {work}，日志：{run.log_path}。"
                ),
                failed=True,
            )
        returncode = run.returncode
        result = _parse_fit_result(output)
        if returncode != 0 or result is None or not result.get("checkpoint"):
            tail = "\n".join(output.strip().splitlines()[-8:])
            return ToolResult(
                output=(
                    f"训练失败（退出码 {returncode}）。日志尾部：\n{tail}\n"
                    f"完整产物在 {work}，日志：{run.log_path}"
                ),
                failed=True,
            )

        config = Path(result["config"]).parent / "config.infer.yaml"
        # 排序力才是这条通道的产出；RMSE 只说明绝对尺度。取不到就只报 RMSE。
        spearman = result.get("best_val_spearman")
        pks = [float(item["pchembl"]) for item in actives]
        summary = (
            f"微调完成：{len(train_ids)} 训练 / {len(val_ids)} 验证"
            f"（去重后 {len(actives)} 个化合物、{split.scaffolds} 个骨架），"
            f"验证 RMSE {result['best_val_rmse']}"
            + (f"、Spearman ρ {spearman}" if spearman is not None else "")
            + f"，模式 {mode}，{epochs} 轮。"
        )
        metrics = {"val_rmse": result["best_val_rmse"]}
        if spearman is not None:
            metrics["val_spearman"] = spearman
        entry = await asyncio.to_thread(
            ledger.add,
            "artifact",
            path=work,
            summary=summary,
            fingerprint=fingerprint,
            parents=[
                receptor.handle,
                ligands.handle,
                *([pocket.handle] if pocket is not None else []),
            ],
            site=receptor_inputs.site,
            frame=receptor_inputs.frame,
            meta={
                "kind": "model",
                "stage": "finetuned",
                "tool": "fit_affinity",
                "engine": {
                    "name": "vcrossformer",
                    "mode": mode,
                    "epochs": epochs,
                    "lr": lr,
                    "seed": seed,
                    "batch": batch,
                    "split": split.method,
                    "device": resolved_device,
                    "requested_device": device,
                    "gpu_id": gpu_id if resolved_device == "cuda" else None,
                },
                "checkpoint": str(result["checkpoint"]),
                "config": str(config),
                "pocket": str(pocket_path),
                "pocket_handle": str(pocket.handle) if pocket is not None else "",
                "pocket_fingerprint": str(pocket.fingerprint or "") if pocket is not None else "",
                "pocket_source": "defined" if pocket is not None else "co_crystal_ligand",
                # 计算位点只说这次按哪里截；实验位点要等人工审查归属后才写。
                "computational_site": receptor_inputs.site or "unknown",
                "experimental_site": "unknown",
                "site_assignment_evidence": "inference",
                "site_specificity": "not_established",
                "frame": receptor_inputs.frame,
                "receptor": {
                    "handle": str(receptor.handle),
                    "fingerprint": str(receptor.fingerprint or ""),
                },
                # 训练标签是 pChEMBL 换算出的 Ki；预测时换单位等于换了条件。
                "aff_unit": "Ki",
                "label_policy": "binding_ki_nm_v1",
                "training": {
                    "raw": raw_count,
                    "unique": len(actives),
                    "scaffolds": split.scaffolds,
                    "degraded": split.degraded,
                    "split": split.method,
                    "batch": batch,
                    "pchembl": [min(pks), max(pks)],
                },
                "counts": {"train": len(train_ids), "val": len(val_ids),
                           "skipped": len(failed)},
                "metrics": metrics,
                "pocket_atoms": atoms,
                "pocket_residues": residues,
            },
        )
        split_note = (
            f"{DEGRADED_NOTE}\n"
            if split.degraded
            else f"验证集是骨架互斥切出来的，但只有 {len(val_ids)} 个点，"
                 "RMSE 的波动不小——别拿它当精确指标；"
        )
        return ToolResult(
            output=(
                f"结论：{summary}登记为 {entry.handle}。\n"
                + device_note
                + f"训练规模：去重后 {len(actives)} 个化合物"
                f"（原始 {raw_count} 条，pK {min(pks):.2f}–{max(pks):.2f}），"
                f"{split.scaffolds} 个骨架。\n"
                f"用法：score_affinity(receptor=…, ligands=…, model={entry.handle})。\n"
                "提醒：这个模型只对本次的受体与口袋有效；换受体或换靶点要重训。\n"
                f"位点：以{receptor_inputs.site or '口袋'}结构为条件的计算模型，"
                "实验位点未确认。\n"
                + split_note
                + "排序好坏看 Spearman，不看 RMSE。"
            ),
            meta={
                "handle": str(entry.handle),
                "val_rmse": result["best_val_rmse"],
                "val_spearman": spearman,
                "train": len(train_ids),
                "val": len(val_ids),
                "mode": mode,
                "device": resolved_device,
                "gpu_id": gpu_id if resolved_device == "cuda" else None,
                "training": {
                    "unique": len(actives),
                    "scaffolds": split.scaffolds,
                    "degraded": split.degraded,
                },
            },
        )


# ---------------------------------------------------------------------------
# 输入
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PreflightIssue:
    code: str
    text: str


@dataclass
class PreflightReport:
    problems: list[PreflightIssue]
    receptor: Any
    ligands: Any
    receptor_inputs: ReceptorInputs | None
    actives: list[dict[str, Any]]
    raw_count: int
    pocket: Any
    pocket_state: str


@dataclass(frozen=True)
class _PreparedInputs:
    pdb: Path
    directory: Path
    meta: dict[str, Any]
    frame: str


def _preflight(
    ledger: SessionLedger,
    raw_receptor: str,
    raw_ligands: str,
    raw_pocket: str = "",
) -> PreflightReport:
    """一次核对全部前置条件，不遇错就返回。

    逐个检查会让用户补一项、再撞下一项；训练贵在构象生成与训练本身，
    把能提前看出来的缺口一次列完。
    """
    problems: list[PreflightIssue] = []
    receptor = ligands = pocket = None
    receptor_inputs = None
    actives: list[dict[str, Any]] = []
    raw_count = 0
    pocket_state = "absent"
    try:
        receptor = ledger.get(raw_receptor)
        expect_handle(receptor, ReceptorHandle, "receptor")
    except (LedgerError, ToolError) as error:
        problems.append(PreflightIssue("receptor_input", f"受体：{error}"))
        receptor = None
    try:
        ligands = ledger.get(raw_ligands)
        expect_handle(ligands, LigandSetHandle, "ligandset")
    except (LedgerError, ToolError) as error:
        problems.append(PreflightIssue("ligandset_input", f"配体集：{error}"))
        ligands = None

    if raw_pocket and receptor is not None:
        verdict = check_pocket_receptor(ledger, raw_pocket, receptor)
        if verdict.ok:
            pocket = ledger.get(raw_pocket)
            pocket_state = "valid"
        else:
            problems.append(
                PreflightIssue(verdict.code, f"口袋：{verdict.message}")
            )
            pocket_state = "invalid"
    elif raw_pocket:
        pocket_state = "invalid"

    prepared = None
    if receptor is not None:
        try:
            prepared = _prepared_inputs(receptor)
        except (ToolError, OSError) as error:
            problems.append(PreflightIssue("receptor_artifact", f"受体产物：{error}"))

    if prepared is not None:
        if pocket_state == "valid":
            try:
                receptor_inputs = _with_pocket(prepared, pocket)
            except ToolError as error:
                problems.append(
                    PreflightIssue("pocket_artifact", f"口袋产物：{error}")
                )
        elif pocket_state == "absent":
            try:
                receptor_inputs = _with_ligand(prepared, receptor)
            except (ToolError, OSError) as error:
                problems.append(
                    PreflightIssue("receptor_ligand", f"受体产物：{error}")
                )

    if ligands is not None:
        try:
            raw_actives = read_actives(Path(ligands.path))
        except (ToolError, OSError, ValueError) as error:
            code = "label_invalid" if "不能确认为结合 Ki" in str(error) else "ligandset_read"
            problems.append(PreflightIssue(code, f"配体集读数：{error}"))
            raw_actives = []
        raw_count = len(raw_actives)
        actives = dedupe_actives(raw_actives)
        if (
            not raw_actives
            and not any(item.code == "ligandset_read" for item in problems)
        ):
            problems.append(
                PreflightIssue(
                    "ligandset_empty",
                    f"{ligands.handle} 里没有可用的实测活性"
                    "（pchembl_value 列缺失，或整列为空）。"
                    "训练需要带实测活性（pChEMBL 标签）的配体表；只有结构的配体集没有活性值，"
                    "请提供含 pchembl_value 列的活性表。",
                )
            )
        elif raw_actives and not actives:
            problems.append(
                PreflightIssue(
                    "ligandset_empty",
                    f"{ligands.handle} 的活性记录去重后没有剩下可用化合物。",
                )
            )
        elif actives and len(actives) < MIN_COMPOUNDS:
            problems.append(
                PreflightIssue(
                    "ligandset_too_small",
                    f"{ligands.handle} 去重后只有 {len(actives)} 个带活性的化合物"
                    f"（原始 {len(raw_actives)} 条），少于 {MIN_COMPOUNDS} 个不做微调。"
                    "实验里 100 个训练点才到 ρ≈0.04，更少的量只会过拟合。",
                )
            )
    return PreflightReport(
        problems=problems,
        receptor=receptor,
        ligands=ligands,
        receptor_inputs=receptor_inputs,
        actives=actives,
        raw_count=raw_count,
        pocket=pocket,
        pocket_state=pocket_state,
    )


def _prepared_dir(entry: Any, meta: dict[str, Any]) -> Path:
    """旧私有入口保留为薄封装：交给 downstream 的受体契约。"""
    try:
        return downstream.read_receptor_inputs(entry).root
    except downstream.ReadProblem as problem:
        if problem.code == downstream.NOT_PREPARED:
            raise ToolError(
                "受体尚未满足训练输入要求：stage 不是 prepared。"
                "训练需要已制备的受体 PDB 与口袋来源；必要时交由 Prepare 补充制备。"
            ) from problem
        raise ToolError(problem.message) from problem


def _prepared_inputs(entry: Any) -> _PreparedInputs:
    """prepared 受体的读取契约（downstream）：pdb_file 相对产物根解析。"""
    try:
        files = downstream.read_receptor_inputs(entry)
    except downstream.ReadProblem as problem:
        if problem.code == downstream.NOT_PREPARED:
            raise ToolError(
                f"受体 {getattr(entry, 'handle', '')} 尚未满足训练输入要求（stage 不是 prepared）。"
                "训练需要已制备的受体 PDB 与口袋来源；必要时交由 Prepare 补充制备。"
            ) from problem
        raise ToolError(problem.message) from problem
    if files.pdb is None:
        raise ToolError(f"受体缺少 PDB 文件：{files.root}")
    return _PreparedInputs(
        pdb=files.pdb, directory=files.root, meta=dict(files.meta), frame=frame_of(entry)
    )


def _with_pocket(prepared: _PreparedInputs, pocket: Any) -> ReceptorInputs:
    pocket_meta = dict(pocket.meta or {})
    center, size = box_of(pocket)
    return ReceptorInputs(
        pdb=prepared.pdb,
        center=center,
        size=size,
        site=str(pocket_meta.get("site") or ""),
        frame=frame_of(pocket) or prepared.frame,
    )


def _with_ligand(prepared: _PreparedInputs, entry: Any) -> ReceptorInputs:
    """共晶参考路线：受体产物里的 ligand.pdb 提供重原子坐标，按盒心截取。"""
    meta = prepared.meta
    ligand_name = str(meta.get("ligand_file") or "")
    if not ligand_name or Path(ligand_name).name != ligand_name:
        raise ToolError(
            "这份准备受体没有留下共晶配体（ligand.pdb），截不出与训练一致的口袋。"
            "需要受体的共晶配体坐标，或在口袋列表里指定一个已定义的口袋。"
        )
    ligand_pdb = prepared.directory / ligand_name
    if not ligand_pdb.is_file():
        raise ToolError(f"受体目录里的 {ligand_name} 不见了；请检查共晶配体参考文件。")

    doc = pdbtext.parse(ligand_pdb.read_text(encoding="utf-8", errors="replace"))
    coords = tuple(
        (atom.x, atom.y, atom.z)
        for atom in doc.atoms
        if atom.is_hetero and pdbtext.is_heavy(atom)
    )
    if not coords:
        raise ToolError(f"{ligand_name} 里没有重原子，截不出口袋。")

    box = read_box(prepared.directory, meta)
    return ReceptorInputs(pdb=prepared.pdb, center=box.center, ligand_coords=coords)


def _pocket_inputs(ledger: SessionLedger, raw: str, receptor: Any) -> Any:
    """核对口袋 artifact：同一条结构线、同一坐标参照、同一来源结构。"""
    verdict = check_pocket_receptor(ledger, raw, receptor)
    if not verdict.ok:
        raise ToolError(verdict.message)
    return ledger.get(raw)


def _receptor_inputs(
    ledger: SessionLedger, entry: Any, pocket: Any = None
) -> ReceptorInputs:
    """从 prepared 受体取 PDB，并决定按口袋盒子还是共晶配体截。

    给了口袋就用口袋自己的中心与边长；没给时已制备受体必须留下了
    `ligand.pdb`——以盒子中心为球心那种截法与训练分布对不上，不退回那条路。
    """
    prepared = _prepared_inputs(entry)
    if pocket is None:
        return _with_ligand(prepared, entry)
    verdict = check_pocket_receptor(ledger, pocket, entry)
    if not verdict.ok:
        raise ToolError(verdict.message)
    return _with_pocket(prepared, pocket)


def _training_env(dta: Path, lease_env: dict[str, str] | None) -> dict[str, str]:
    """冻结包里 `fit_train.py` 的 `__file__` 在解包目录，按它推算不到源码里的 DTA。"""
    return {**(lease_env or {}), "VSA_DTA_ROOT": str(dta)}


def _parse_fit_result(stdout: str) -> dict[str, Any] | None:
    for line in reversed(stdout.splitlines()):
        if not line.startswith("FIT_RESULT "):
            continue
        try:
            payload = json.loads(line[len("FIT_RESULT "):])
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None
    return None


def domain_tools() -> list[Tool]:
    """这组模块登记的全部工具。"""
    return [FitAffinityTool()]


if __name__ == "__main__":  # pragma: no cover
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
