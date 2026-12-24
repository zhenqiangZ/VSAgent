"""配体数据与对齐：数据清洗、目录导入服务和配体叠合工具。

本模块保留供消费者复用的配体清洗/构象接口、PDB 目录导入服务
（`run_ingest_direct`）和 `align_ligands` 工具；具体制备、筛选与参考集
实现位于 `vsagent.core.preparation`。它不读受体、不调对接引擎。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from vsagent.core.agent.state.ledger import (
    LigandSetHandle,
    SessionLedger,
    expect_handle,
    fingerprint_path,
)
from ..compute import protocol as compute_protocol
from ...preparation import batch as batch_service
from ...preparation import conversion as prep_conversion
from ..tools import DependencyError, Tool, ToolError, ToolResult, ToolSpec
from ...file_log import record as log_read
from . import jobs, products
from .chemistry import require_chem

RAW_DIR = "raw"
PREPARED_DIR = "prepared"
MANIFEST_FILE = "manifest.json"
PARAMS_FILE = products.PARAMS_FILE
CSV_FILE = "ligands.csv"
PDBQT_DIR = "ligands"

CSV_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "smiles",
    "input_smiles",
    "heavy_atoms",
    "pchembl_value",
    "source_index",
)

# 后缀 → 内部格式名。`.sd` 是 `.sdf` 的常见别名。
FORMAT_BY_SUFFIX: dict[str, str] = {
    ".sdf": "sdf",
    ".sd": "sdf",
    ".smi": "smi",
    ".csv": "csv",
}

DEFAULT_IMPORT_LIMIT = 20_000
MAX_IMPORT_LIMIT = 50_000
MAX_IMPORT_BYTES = 64 * 1024 * 1024
MAX_RECORDS = 50_000
MAX_SKIPPED_INLINE = 5

DEFAULT_PREPARE_LIMIT = 200
MAX_PREPARE_LIMIT = 2_000
# offset 是「去重后的第几条」，上限跟导入上限同量级（库最多 5 万条）。
# 不跟 limit 同量级：`limit ⊆ 2000` 说的是「一批多大」，offset 说的是「库有多深」，
# 两者绑在一起会让 1000 条之后的分子永远取不到——那正是这次要修的问题。
MAX_OFFSET = MAX_IMPORT_LIMIT
DEFAULT_SEED = 42
MAX_SEED = 2_147_483_647
DEFAULT_PREPARE_JOBS = 4
MAX_PREPARE_JOBS = 64

PREVIEW_SAMPLE = 32
COMPLEX_HEAVY_ATOMS = int(compute_protocol.DEFAULT_POLICY["normal_max_heavy_atoms"])
OVERSIZED_HEAVY_ATOMS = int(compute_protocol.DEFAULT_POLICY["complex_max_heavy_atoms"])

OBABEL_ENV = "VSA_OBABEL_BIN"
OBABEL_INSTALL_HINT = (
    "本机没有找到 Open Babel。装一个 3.x 的 obabel 可执行文件并放进 PATH，"
    f"或用 {OBABEL_ENV} 指向它的绝对路径。PDB 转 PDBQT 要用它补键级。"
)
PDB_SUFFIX = batch_service.PDB_SUFFIX
DEFAULT_INGEST_LIMIT = batch_service.DEFAULT_INGEST_LIMIT
MAX_INGEST_LIMIT = batch_service.MAX_INGEST_LIMIT
INGEST_WORKERS = min(8, os.cpu_count() or 1)
CONVERT_TIMEOUT = prep_conversion.CONVERT_TIMEOUT


class LigandError(ValueError):
    """配体解析/清洗中的可预期失败；文本会进 `manifest.skipped`，不是给用户看的堆栈。"""


class EmbedError(LigandError):
    """3D 构象生成失败；与 Meeko 失败分开计数，方便判断该换 seed 还是换分子。"""


class MeekoError(LigandError):
    """Meeko 参数化失败（没有 setup、或 PDBQT 没写出来）。"""


# 批量熔断与质量/错误口径只认 PR-01/批量服务那一份（不在本模块另起）。
INGEST_BREAKER_THRESHOLD = batch_service.INGEST_BREAKER_THRESHOLD
BREAKER_KINDS = batch_service.BREAKER_KINDS

QUALITY_OK = batch_service.QUALITY_OK
QUALITY_DEGRADED = batch_service.QUALITY_DEGRADED
QUALITY_FAILED = batch_service.QUALITY_FAILED
QUALITY_SKIPPED = batch_service.QUALITY_SKIPPED
QUALITY_UNVERIFIED = batch_service.QUALITY_UNVERIFIED
QUALITY_STATUSES: tuple[str, ...] = batch_service.QUALITY_STATUSES

ERROR_MOLECULE = batch_service.ERROR_MOLECULE
ERROR_FORMAT = batch_service.ERROR_FORMAT
ERROR_TOOL = batch_service.ERROR_TOOL
ERROR_ENVIRONMENT = batch_service.ERROR_ENVIRONMENT
ERROR_RESOURCE = batch_service.ERROR_RESOURCE


class PdbConversionError(LigandError):
    """带故障类别的转换失败；类别写进清单，供熔断与故障统计使用。"""

    def __init__(self, message: str, *, kind: str = ERROR_MOLECULE) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True, slots=True)
class RawLigand:
    """文件里读出来的一行，还没做化学清洗。"""

    index: int
    id: str
    name: str
    smiles: str
    source_ref: str
    pchembl_value: float | None = None
    problem: str = ""  # 读取阶段就知道坏掉的记录（如 SDF 解析失败）


@dataclass(frozen=True, slots=True)
class Cleaned:
    """去盐、canonical 化之后的一条。"""

    input_smiles: str
    smiles: str
    heavy_atoms: int
    fragments_removed: int
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PrepItem:
    """准备阶段的一条：化学清洗结果 + 它在源里的身份。"""

    id: str
    name: str
    source_index: int
    cleaned: Cleaned


@dataclass(frozen=True, slots=True)
class PreparedMolecule:
    """Meeko 参数化之后的一条。"""

    pdbqt: str
    heavy_atoms: int
    forcefield: str
    setups: int
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PdbConversion:
    """一个 PDB 文件转换出来的结果。

    `route` 记的是实际走通的那条路：主路线经 mol2 与 Meeko，回退路线由 obabel
    直转。回退产物的电荷与残基名沿用原文件，`quality` 标成 degraded，交付时
    要和正常产物分开报数。
    """

    pdbqt: str
    route: str
    quality: str
    heavy_atoms: int
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LoadedLigands:
    records: tuple[dict[str, Any], ...]
    skipped: tuple[dict[str, Any], ...]
    counts: dict[str, int]
    format: str
    sha256: str
    size: int
    path: str


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------
def ligands_dir() -> Path:
    """配体产物的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / "ligands"


def raw_ligandset_dir() -> Path:
    return ligands_dir() / RAW_DIR


def prepared_ligandset_dir() -> Path:
    return ligands_dir() / PREPARED_DIR


def compute_jobs_dir() -> Path:
    """计算任务的工作目录；断点续跑靠它，不靠最终产物目录。"""
    return ligands_dir().parent / "compute" / "jobs"


# ---------------------------------------------------------------------------
# 化学清洗
# ---------------------------------------------------------------------------
def canonicalize_smiles(raw: str) -> Cleaned:
    """SMILES → 去盐后的单分子 + canonical isomeric SMILES。

    只留最大片段（按重原子数，重原子数相同再按精确分子量）；盐、溶剂、抗衡离子
    都在这一步丢掉。重原子少于 3 的片段不当配体——它对接不出有意义的结果。
    """
    from rdkit import Chem, rdBase
    from rdkit.Chem import Descriptors

    text = str(raw).strip()
    if not text:
        raise LigandError("SMILES 为空")

    # RDKit 默认把解析失败打到 stderr。TUI 里那会直接糊在画面上，而这条失败
    # 本来就要作为 `skipped` 回灌给模型——日志只留一份，不要漏到终端。
    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(text)
        if mol is None:
            raise LigandError("SMILES 解析失败")

        try:
            fragments = list(Chem.GetMolFrags(mol, asMols=True, sanitizeFrags=True))
        except Exception as error:  # RDKit 的异常类型不稳定，统一转成可回灌的文本
            raise LigandError(f"拆片段失败（{type(error).__name__}：{error}）") from error

        removed = 0
        warnings: list[str] = []
        if len(fragments) > 1:
            def key(item: Any) -> tuple[int, float]:
                heavy = int(item.GetNumHeavyAtoms())
                try:
                    mass = float(Descriptors.ExactMolWt(item))
                except Exception:
                    mass = 0.0
                return heavy, mass

            main = max(fragments, key=key)
            removed = len(fragments) - 1
            warnings.append(f"去掉了 {removed} 个片段（盐/溶剂）")
        else:
            main = mol

        heavy_atoms = int(main.GetNumHeavyAtoms())
        if heavy_atoms < 3:
            raise LigandError(f"重原子数只有 {heavy_atoms}，不像可对接的配体")

        try:
            smiles = Chem.MolToSmiles(main, isomericSmiles=True, canonical=True)
        except Exception as error:
            raise LigandError(
                f"canonical SMILES 生成失败（{type(error).__name__}：{error}）"
            ) from error
        if not smiles:
            raise LigandError("canonical SMILES 为空")

    return Cleaned(
        input_smiles=text,
        smiles=smiles,
        heavy_atoms=heavy_atoms,
        fragments_removed=removed,
        warnings=tuple(warnings),
    )


def prepare_molecule(cleaned: Cleaned, *, seed: int) -> PreparedMolecule:
    """SMILES → ETKDGv3 3D 构象 → MMFF94（不可用回退 UFF）→ Meeko PDBQT。

    `seed=0` 表示随机（转成 RDKit 的 `-1`）；其它值固定，保证同一组参数可复现。
    嵌入失败会再用 `useRandomCoords` 试一次——有些大环/柔性分子第一次嵌不进去。
    """
    from meeko import MoleculePreparation, PDBQTWriterLegacy
    from rdkit import Chem, rdBase
    from rdkit.Chem import AllChem

    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(cleaned.smiles)
        if mol is None:
            raise LigandError("SMILES 解析失败")
        try:
            mol = Chem.AddHs(mol)
        except Exception as error:
            raise LigandError(f"加显式氢失败（{type(error).__name__}：{error}）") from error

        random_seed = -1 if seed == 0 else int(seed)
        params = AllChem.ETKDGv3()
        params.randomSeed = random_seed
        params.clearConfs = True
        if AllChem.EmbedMolecule(mol, params) == -1:
            params.useRandomCoords = True
            params.randomSeed = -1 if random_seed == -1 else random_seed + 1
            if AllChem.EmbedMolecule(mol, params) == -1:
                raise EmbedError("3D 构象生成失败（ETKDGv3 两次都没嵌进去）")

        forcefield = "none"
        try:
            if AllChem.MMFFHasAllMoleculeParams(mol):
                if AllChem.MMFFOptimizeMolecule(mol, maxIters=200) >= 0:
                    forcefield = "MMFF94"
            if forcefield == "none":
                if AllChem.UFFOptimizeMolecule(mol, maxIters=200) >= 0:
                    forcefield = "UFF"
        except Exception:
            # 力场优化失败不阻断：ETKDG 的坐标已经可用，只是没走到局部极小。
            forcefield = "none"

        try:
            setups = MoleculePreparation().prepare(mol)
        except Exception as error:
            raise MeekoError(f"Meeko 准备失败（{type(error).__name__}：{error}）") from error
        if not setups:
            raise MeekoError("Meeko 没有生成任何 setup")
        try:
            pdbqt, ok, error = PDBQTWriterLegacy.write_string(setups[0])
        except Exception as raised:
            raise MeekoError(
                f"Meeko 写 PDBQT 失败（{type(raised).__name__}：{raised}）"
            ) from raised
        if not ok or not pdbqt.strip():
            raise MeekoError(error or "Meeko 没有写出 PDBQT 内容")

    warnings = list(cleaned.warnings)
    if len(setups) > 1:
        warnings.append(f"Meeko 生成了 {len(setups)} 个 setup，只用了第一个")
    return PreparedMolecule(
        pdbqt=pdbqt,
        heavy_atoms=cleaned.heavy_atoms,
        forcefield=forcefield,
        setups=len(setups),
        warnings=tuple(warnings),
    )


def _clean_records(
    raw_records: Sequence[RawLigand], *, limit: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """逐条清洗、按 canonical SMILES 去重，再按 `limit` 截断。

    截断放在去重之后：重复分子不该占名额。`accepted` 是**写进 CSV 的条数**，
    因此 `input == accepted + invalid + duplicate + truncated`。
    """
    records: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    invalid = 0
    duplicate = 0

    for item in raw_records:
        if item.problem:
            invalid += 1
            skipped.append(_skip(item, "sdf_parse_failed", item.problem))
            continue
        try:
            cleaned = canonicalize_smiles(item.smiles)
        except LigandError as error:
            invalid += 1
            skipped.append(_skip(item, "invalid_smiles", str(error)))
            continue

        if cleaned.smiles in seen:
            duplicate += 1
            skipped.append(
                _skip(
                    item,
                    "duplicate",
                    f"与 {seen[cleaned.smiles]} 的 canonical SMILES 相同",
                )
            )
            continue

        seen[cleaned.smiles] = item.id
        records.append(
            {
                "id": item.id,
                "name": item.name,
                "smiles": cleaned.smiles,
                "input_smiles": cleaned.input_smiles,
                "heavy_atoms": cleaned.heavy_atoms,
                "pchembl_value": item.pchembl_value,
                "source_index": item.index,
                "fragments_removed": cleaned.fragments_removed,
                "warnings": list(cleaned.warnings),
            }
        )

    total_valid = len(records)
    kept = records[:limit]
    remaining = total_valid - len(kept)
    return kept, skipped, {
        "input": len(raw_records),
        "accepted": len(kept),
        "invalid": invalid,
        "duplicate": duplicate,
        "truncated": remaining,
        "remaining": remaining,
    }


def _skip(item: RawLigand, reason: str, detail: str) -> dict[str, Any]:
    return {
        "index": item.index,
        "id": item.id,
        "raw": item.smiles[:120],
        "source_ref": item.source_ref,
        "reason": reason,
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# 文件读取
# ---------------------------------------------------------------------------
def load_ligand_file(
    path: Path,
    *,
    smiles_column: str = "",
    limit: int = DEFAULT_IMPORT_LIMIT,
) -> LoadedLigands:
    """读一份配体文件并清洗。失败抛 `LigandError`，调用方转成 `failed=True`。"""
    source = Path(path).expanduser()
    if not source.is_file():
        log_read(source, purpose="import.ligands", ok=False, detail="文件不存在或不是普通文件")
        raise LigandError(f"找不到这个文件，或它不是普通文件：{source}")

    suffix = source.suffix.lower()
    if suffix not in FORMAT_BY_SUFFIX:
        log_read(source, purpose="import.ligands", ok=False, detail=f"不支持的格式：{suffix}")
        raise LigandError(
            f"不支持的配体文件格式：{suffix or '（没有扩展名）'}；"
            "支持 .sdf / .sd / .smi / .csv"
        )

    payload = source.read_bytes()
    log_read(source, purpose="import.ligands", size=len(payload))
    if not payload:
        raise LigandError("文件是空的")
    if len(payload) > MAX_IMPORT_BYTES:
        raise LigandError(
            f"文件 {len(payload) / 1024 / 1024:.1f} MB，超过 64 MB 上限；先拆分或先用 chembl(action=analogs) 缩小集合"
        )
    if b"\x00" in payload:
        raise LigandError("文件里有 NUL 字节，看起来不是文本格式")

    fmt = FORMAT_BY_SUFFIX[suffix]
    if fmt == "sdf":
        raw_records = _read_sdf(source)
    else:
        text = _decode_text(payload)
        raw_records = _read_csv(text, smiles_column=smiles_column) if fmt == "csv" else _read_smi(text)

    records, skipped, counts = _clean_records(raw_records, limit=limit)
    return LoadedLigands(
        records=tuple(records),
        skipped=tuple(skipped),
        counts=counts,
        format=fmt,
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
        path=str(source.resolve()),
    )


def _decode_text(payload: bytes) -> str:
    """中文用户给的 CSV 常见 GBK；先 UTF-8，再 GBK，都不行就明说。"""
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return payload.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise LigandError("文件不是 UTF-8 或 GBK 编码的文本")


def _read_csv(text: str, *, smiles_column: str) -> list[RawLigand]:
    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = "\t" if "\t" in first_line and "," not in first_line else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    fieldnames = [name for name in (reader.fieldnames or []) if name]
    if not fieldnames:
        raise LigandError("CSV 没有表头")
    lookup = {name.strip().lower(): name for name in fieldnames}

    if smiles_column:
        smiles_key = lookup.get(smiles_column.strip().lower())
        if smiles_key is None:
            raise LigandError(
                f"CSV 里没有指定的 SMILES 列 {smiles_column!r}；实际表头：{', '.join(fieldnames)}"
            )
    else:
        smiles_key = _pick(lookup, ("smiles", "canonical_smiles", "smiles_std"))
        if smiles_key is None:
            raise LigandError(
                f"CSV 里找不到 SMILES 列；实际表头：{', '.join(fieldnames)}。"
                "用 smiles_column 指定列名，或把列改名为 smiles"
            )

    id_key = _pick(lookup, ("molecule_chembl_id", "chembl_id", "id", "ligand_id"))
    name_key = _pick(lookup, ("molecule_pref_name", "name", "pref_name", "title"))
    value_key = _pick(lookup, ("pchembl_value", "pic50", "activity"))

    records: list[RawLigand] = []
    for data_index, row in enumerate(reader, start=1):
        if data_index > MAX_RECORDS:
            raise LigandError(f"记录超过 {MAX_RECORDS} 条；先拆分文件")
        line_no = data_index + 1
        smiles = str(row.get(smiles_key) or "").strip()
        identifier = str(row.get(id_key) or "").strip() if id_key else ""
        name = str(row.get(name_key) or "").strip() if name_key else ""
        identifier = identifier or f"LIG-{data_index:04d}"
        records.append(
            RawLigand(
                index=data_index,
                id=identifier,
                name=name or identifier,
                smiles=smiles,
                source_ref=f"第 {line_no} 行",
                pchembl_value=_as_float(row.get(value_key)) if value_key else None,
            )
        )
    return records


def _read_smi(text: str) -> list[RawLigand]:
    records: list[RawLigand] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(records) >= MAX_RECORDS:
            raise LigandError(f"记录超过 {MAX_RECORDS} 条；先拆分文件")
        parts = stripped.split(maxsplit=1)
        smiles = parts[0]
        name = parts[1].strip() if len(parts) > 1 else ""
        index = len(records) + 1
        identifier = name or f"LIG-{index:04d}"
        records.append(
            RawLigand(
                index=index,
                id=identifier,
                name=name or identifier,
                smiles=smiles,
                source_ref=f"第 {line_no} 行",
            )
        )
    return records


def _read_sdf(path: Path) -> list[RawLigand]:
    from rdkit import Chem, rdBase

    records: list[RawLigand] = []
    # 同 canonicalize_smiles：坏记录要在 skipped 里说，不要让 RDKit 先往 stderr 打一份。
    with rdBase.BlockLogs():
        try:
            supplier = Chem.SDMolSupplier(str(path), removeHs=True, sanitize=True)
        except Exception as error:
            raise LigandError(f"SDF 打不开（{type(error).__name__}：{error}）") from error

        for index, mol in enumerate(supplier, start=1):
            if index > MAX_RECORDS:
                raise LigandError(f"记录超过 {MAX_RECORDS} 条；先拆分文件")
            if mol is None:
                records.append(
                    RawLigand(
                        index=index,
                        id=f"LIG-{index:04d}",
                        name="",
                        smiles="",
                        source_ref=f"第 {index} 条记录",
                        problem="SDF 记录解析失败（sanitize 没通过）",
                    )
                )
                continue
            problem = ""
            try:
                smiles = Chem.MolToSmiles(mol, isomericSmiles=True)
            except Exception:
                smiles = ""
                problem = "SDF 记录转不成 SMILES"
            name = mol.GetProp("_Name").strip() if mol.HasProp("_Name") else ""
            identifier = ""
            for key in ("molecule_chembl_id", "chembl_id", "id"):
                if mol.HasProp(key):
                    identifier = mol.GetProp(key).strip()
                    break
            identifier = identifier or name or f"LIG-{index:04d}"
            records.append(
                RawLigand(
                    index=index,
                    id=identifier,
                    name=name or identifier,
                    smiles=smiles,
                    source_ref=f"第 {index} 条记录",
                    problem=problem,
                )
            )
    return records


def _pick(lookup: dict[str, str], candidates: Sequence[str]) -> str | None:
    for candidate in candidates:
        key = lookup.get(candidate.strip().lower())
        if key is not None:
            return key
    return None


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _source_cleaned(entry: Any) -> tuple[list[PrepItem], str]:
    """把 ligandset 条目读成待准备的清单。

    - raw 产物目录：读 `manifest.json` + `ligands.csv`（导入时已经去盐/去重）
    - ChEMBL 那种直接落 CSV 的条目：走 `load_ligand_file`，读的时候顺手清洗
    """
    path = getattr(entry, "path", None)
    if path is None:
        raise LigandError("这条配体集没有产物路径")
    path = Path(path)
    if path.is_dir():
        manifest_path = path / MANIFEST_FILE
        csv_path = path / CSV_FILE
        if not manifest_path.is_file() or not csv_path.is_file():
            raise LigandError(
                f"配体集目录不完整：需要 {MANIFEST_FILE} 与 {CSV_FILE}（{path}）"
            )
        try:
            manifest = products.read_json(manifest_path)
        except (OSError, json.JSONDecodeError) as error:
            raise LigandError(f"读 {MANIFEST_FILE} 失败（{type(error).__name__}：{error}）") from error
        stage = str(manifest.get("stage") or "")
        if stage == "prepared":
            raise LigandError("这条配体集已经准备过；直接把它给 dock，不要重复准备")
        try:
            with csv_path.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
        except OSError as error:
            raise LigandError(f"读 {CSV_FILE} 失败（{type(error).__name__}：{error}）") from error

        items: list[PrepItem] = []
        for index, row in enumerate(rows, start=1):
            smiles = str(row.get("smiles") or "").strip()
            if not smiles:
                continue
            identifier = str(row.get("id") or "").strip() or f"LIG-{index:04d}"
            items.append(
                PrepItem(
                    id=identifier,
                    name=str(row.get("name") or "").strip() or identifier,
                    source_index=_as_int(row.get("source_index")) or index,
                    cleaned=Cleaned(
                        input_smiles=str(row.get("input_smiles") or smiles),
                        smiles=smiles,
                        heavy_atoms=_as_int(row.get("heavy_atoms")),
                        fragments_removed=0,
                    ),
                )
            )
        return items, "raw"

    if path.is_file():
        loaded = load_ligand_file(path, limit=MAX_IMPORT_LIMIT)
        items = [
            PrepItem(
                id=str(row["id"]),
                name=str(row["name"]),
                source_index=_as_int(row.get("source_index")),
                cleaned=Cleaned(
                    input_smiles=str(row["input_smiles"]),
                    smiles=str(row["smiles"]),
                    heavy_atoms=_as_int(row.get("heavy_atoms")),
                    fragments_removed=_as_int(row.get("fragments_removed")),
                ),
            )
            for row in loaded.records
        ]
        return items, loaded.format

    raise LigandError(f"配体集的产物不在：{path}")


# ---------------------------------------------------------------------------
# 产物
# ---------------------------------------------------------------------------


def _prepared_meta(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "ligandset",
        "stage": "prepared",
        "tool": str(manifest.get("tool") or "prepare_ligands"),
        "source": manifest.get("source") or {},
        "counts": manifest.get("counts") or {},
        "engine": manifest.get("engine") or {},
        "params": manifest.get("params") or {},
        "file": MANIFEST_FILE,
        "pdbqt_dir": PDBQT_DIR,
    }


def _prepared_entry_complete(entry: Any) -> bool:
    """登记表里那条 prepared 条目的产物是否真的齐全。

    内容指纹只看文件内容，不看目录名：同参数的 `-2` 目录与基准目录内容可以完全
    相同，指纹也就相同。若基准目录被删掉了 `params.json`（上一次崩在写盘中间），
    这时不能把旧 handle 当成可复用——它指着一个半成品。
    """
    if str(getattr(entry, "status", "active") or "active") != "active":
        return False
    if str(getattr(entry, "file_state", "ok") or "ok") != "ok":
        return False
    path = getattr(entry, "path", None)
    if path is None:
        return False
    directory = Path(path)
    if not directory.is_dir():
        return False
    if not (directory / MANIFEST_FILE).is_file() or not (directory / PARAMS_FILE).is_file():
        return False
    return any((directory / PDBQT_DIR).glob("*.pdbqt"))


def _register_prepared(
    ledger: SessionLedger,
    *,
    target: Path,
    fingerprint: str,
    summary: str,
    manifest: dict[str, Any],
    parents: Sequence[str] = (),
) -> tuple[str, bool]:
    existing = ledger.find(
        kind="ligandset", fingerprint=fingerprint, include_archived=True
    )
    for candidate in existing:
        if _prepared_entry_complete(candidate):
            return str(candidate.handle), True
    entry = ledger.add(
        "ligandset",
        path=target,
        summary=summary,
        fingerprint=fingerprint,
        parents=list(parents),
        meta=_prepared_meta(manifest),
        link_current_receptor=False,
    )
    return str(entry.handle), False


def _failure_digest(
    records: Sequence[dict[str, Any]], *, limit: int = MAX_SKIPPED_INLINE
) -> str:
    failed = [item for item in records if item.get("status") != "ok"]
    if not failed:
        return ""
    lines = ["没准备成功的："]
    for item in failed[:limit]:
        lines.append(
            f"  · {item.get('id') or '（空）'}：{item.get('status')}：{item.get('error') or ''}"
        )
    rest = len(failed) - limit
    if rest > 0:
        lines.append(f"  还有 {rest} 条，完整记录见 {MANIFEST_FILE}。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# PDB 目录接入
# ---------------------------------------------------------------------------
def _resolve_obabel() -> str:
    """薄委托：实现只认 PR-01 的 conversion（保留旧测试的 patch 接缝）。"""
    return prep_conversion.resolve_obabel()


def _obabel_version(binary: str) -> str:
    return prep_conversion.obabel_version(binary)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _ingest_registration_paths() -> tuple[Path, Path]:
    return prepared_ligandset_dir(), compute_jobs_dir()


def _ingest_stage_dir(job_id: str, attempt_id: str) -> Path:
    """本服务的内部暂存目录：绝不放进产物根；取消/成功后清理。"""
    if job_id:
        return jobs.job_path(job_id).parent / "stages" / f"{job_id}-{attempt_id}"
    import tempfile

    return Path(tempfile.mkdtemp(prefix="vsagent-ingest-stage-"))


def run_ingest_direct(
    plan: batch_service.BatchPlan,
    *,
    ledger: SessionLedger,
    name: str,
    job_id: str = "",
    resumed: bool = False,
    previous: dict[str, Any] | None = None,
    engine: dict[str, str] | None = None,
    output_root: Path | None = None,
) -> ToolResult:
    """目录导入的执行入口（非 Tool 服务）：首次、resume、retry 共用。

    转换、进度、错误分类和停止条件走 ``P/batch`` + PR-01 的 ``convert_pdb``；
    本函数只做登记边界与作业记录适配。恢复先经 ``batch.revalidate_attempt``
    重核输入版本、参数、方法版本、已完成输出与本次授权，再只跑剩余记录。
    """
    try:
        obabel = _resolve_obabel()
    except DependencyError as error:
        return error.as_result()
    try:
        require_chem()
    except ToolError as error:
        return error.as_result()

    obabel_version = _obabel_version(obabel)
    engine = dict(engine or batch_service.engine_versions(obabel_version))
    params = batch_service.batch_params(plan, engine)
    default_root, _jobs_root = _ingest_registration_paths()
    output_root = Path(output_root) if output_root is not None else Path(default_root)
    fresh_auth = _attempt_authorization(ledger, job_id)

    if not resumed:
        existing_reused = False
        existing = Path(output_root)
        if existing.is_dir():
            existing, existing_reused = products.content_dir(
                output_root, name, params,
                (batch_service.MANIFEST_FILE, batch_service.PARAMS_FILE),
            )
        if existing_reused:
            manifest = batch_service.reusable_manifest(existing)
            if manifest is None:
                return ToolResult(
                    output=(
                        f"同参数的产物目录不完整，不能当成品复用：{existing}。"
                        "换一个 name 再跑，或先清理这一份。"
                    ),
                    failed=True,
                )
            return _reuse_ingest_result(existing, ledger, name=name, plan=plan)

    prior = dict(previous or {}) if resumed else {}
    base_records: list[dict[str, Any]] = []
    prev_target = ""
    prev_stage = ""
    full_plan = plan
    remaining = list(plan.selected)
    if resumed:
        if not fresh_auth:
            return ToolResult(
                output="授权已失效或缺失：恢复需要有效的会话登记表身份，不能沿用旧授权。",
                failed=True,
            )
        problem = batch_service.revalidate_attempt(
            prior,
            source=plan.source,
            params=params,
            engine=engine,
            authorization=fresh_auth,
            name=name,
            output_root=str(output_root),
        )
        if problem:
            return ToolResult(output=problem, failed=True)
        base_records = list(prior.get("records") or [])
        prev_target = str(prior.get("target") or "")
        prev_stage = str(prior.get("stage_dir") or "")
        remaining = batch_service.resume_record(prior, plan.selected)
        if not remaining:
            if prev_target and (
                Path(prev_target) / batch_service.MANIFEST_FILE
            ).is_file():
                return _reuse_ingest_result(
                    Path(prev_target), ledger, name=name, plan=full_plan
                )
            return ToolResult(
                output="没有可恢复的已完成输出。",
                failed=True,
                meta={"failed": 0, "remaining": plan.remaining},
            )

    attempt_id = batch_service.new_attempt_id()
    stage_dir = _ingest_stage_dir(job_id, attempt_id)
    if resumed:
        source_root = batch_service.attempt_output_root(prior)
        for row in base_records:
            if row.get("status") != "ok":
                continue
            rel = str(row.get("pdbqt") or "")
            if source_root is None or not rel or not (source_root / rel).is_file():
                return ToolResult(
                    output="已完成输出被改动或缺失，不能恢复旧进度。", failed=True
                )
            products.write_text_atomic(
                stage_dir / rel,
                (source_root / rel).read_text(encoding="utf-8"),
            )

    new_records: list[dict[str, Any]] = []

    def _merged_now() -> list[dict[str, Any]]:
        return batch_service.complete_records(
            batch_service.merge_records(base_records, new_records), full_plan
        )

    def report_progress() -> None:
        if not job_id:
            return
        merged_now = _merged_now()
        by_id = {str(row.get("id") or ""): row for row in merged_now}
        remaining_ids = [
            path.stem
            for path in full_plan.selected
            if path.stem not in by_id
            or by_id[path.stem].get("conversion_status") == "not_attempted"
        ]
        jobs.update_job(
            job_id,
            progress={
                "total": len(full_plan.selected),
                "done": sum(
                    1
                    for row in merged_now
                    if row.get("conversion_status") != "not_attempted"
                ),
                "offset": full_plan.offset,
                "next_offset": batch_service.next_offset_after(
                    merged_now, full_plan
                ),
                "remaining_ids": remaining_ids,
            },
        )

    def on_record(record: dict[str, Any]) -> None:
        new_records.append(record)
        if not job_id:
            return
        merged_now = _merged_now()
        _write_attempt_to_job(
            job_id,
            batch_service._attempt_record(
                attempt_id, plan.source, params, engine, fresh_auth,
                merged_now, batch_service.summarize_counts(merged_now, full_plan),
                prev_target, status="running",
                output_digest=batch_service.output_digest(stage_dir, merged_now),
                next_offset=batch_service.next_offset_after(merged_now, full_plan),
                name=name, output_root=str(output_root), stage_dir=str(stage_dir),
            ),
        )
        report_progress()

    if job_id:
        _write_attempt_to_job(
            job_id,
            batch_service._attempt_record(
                attempt_id, plan.source, params, engine, fresh_auth,
                batch_service.complete_records(base_records, full_plan),
                batch_service.summarize_counts(base_records, full_plan),
                prev_target, status="running",
                output_digest=batch_service.output_digest(stage_dir, base_records),
                next_offset=batch_service.next_offset_after(base_records, full_plan),
                name=name, output_root=str(output_root), stage_dir=str(stage_dir),
            ),
        )
        report_progress()

    run_plan = batch_service.with_selected(plan, remaining)
    result = batch_service.run_directory_import(
        run_plan,
        obabel=obabel,
        obabel_version=obabel_version,
        progress_path=None,
        should_cancel=(lambda: jobs.cancel_requested(job_id)) if job_id else None,
        on_record=on_record,
        workers=INGEST_WORKERS,
        staging_dir=stage_dir,
    )

    if result.cancelled:
        batch_service.remove_stage(stage_dir)
        if prev_stage and str(prev_stage) != str(stage_dir):
            batch_service.remove_stage(prev_stage)
        cancel_records: list[dict[str, Any]] = []
        cancel_counts: dict[str, Any] = {}
        cancel_target = ""
        cancel_digest = ""
        if resumed and prev_target and Path(prev_target).is_dir():
            cancel_records = list(prior.get("records") or [])
            cancel_counts = dict(prior.get("counts") or {})
            cancel_target = prev_target
            cancel_digest = batch_service.output_digest(
                Path(prev_target), cancel_records
            )
        if job_id:
            _write_attempt_to_job(
                job_id,
                batch_service._attempt_record(
                    attempt_id, plan.source, params, engine, fresh_auth,
                    cancel_records, cancel_counts, cancel_target,
                    status="cancelled", output_digest=cancel_digest,
                    name=name, output_root=str(output_root), stage_dir="",
                ),
            )
        return ToolResult(
            output=(
                f"作业在完成前被取消：本批已转换 {result.counts.get('attempted', 0)} 个，"
                f"未写盘、未登记；重新提交时带上同样的 offset={plan.offset} 与 limit={plan.limit}。"
            ),
            failed=True,
            meta={
                "cancelled": True,
                "not_attempted": len(plan.selected)
                - int(result.counts.get("attempted", 0)),
                "offset": plan.offset,
                "limit": plan.limit,
                "next_offset": result.counts.get("next_offset"),
                "remaining": plan.remaining,
            },
        )

    if result.environment_blocked:
        batch_service.remove_stage(stage_dir)
        merged = batch_service.complete_records(
            batch_service.merge_records(base_records, result.records), full_plan
        )
        counts = batch_service.summarize_counts(merged, full_plan)
        target_text = (
            prev_target if prev_target and Path(prev_target).is_dir() else ""
        )
        if job_id:
            _write_attempt_to_job(
                job_id,
                batch_service._attempt_record(
                    attempt_id, plan.source, params, engine, fresh_auth,
                    merged, counts, target_text, status="failed",
                    output_digest=(
                        batch_service.output_digest(Path(target_text), merged)
                        if target_text else ""
                    ),
                    next_offset=batch_service.next_offset_after(merged, full_plan),
                    name=name, output_root=str(output_root), stage_dir="",
                ),
            )
        return ToolResult(
            output=(
                f"环境预检没有通过：{result.preflight_error}。"
                f"本批 {len(plan.selected)} 个分子都没有转换，全部记 not_attempted；"
                "修好环境后带同样的 offset 与 limit 重跑，只处理未完成的部分。"
            ),
            failed=True,
            meta={
                "environment_blocked": True,
                "error_kind": result.preflight_kind,
                "not_attempted": len(plan.selected),
                "offset": plan.offset,
                "limit": plan.limit,
                "remaining": plan.remaining,
            },
        )

    merged = batch_service.complete_records(
        batch_service.merge_records(base_records, result.records), full_plan
    )
    nxt = batch_service.next_offset_after(merged, full_plan)
    counts = batch_service.summarize_counts(merged, full_plan, next_offset=nxt)
    paused_now = any(
        row.get("conversion_status") == "not_attempted" for row in merged
    )
    ok_rows = [row for row in merged if row.get("status") == "ok"]
    if not ok_rows:
        batch_service.remove_stage(stage_dir)
        if job_id:
            _write_attempt_to_job(
                job_id,
                batch_service._attempt_record(
                    attempt_id, plan.source, params, engine, fresh_auth,
                    merged, counts, "", status="failed", next_offset=nxt,
                    name=name, output_root=str(output_root), stage_dir="",
                ),
            )
        return ToolResult(
            output=(
                f"没有转换出任何 PDBQT：{len(plan.selected)} 个 PDB 都失败。\n"
                "整批失败，没有登记产物。"
            ),
            failed=True,
            meta={"failed": counts.get("failed", 0), "remaining": plan.remaining},
        )

    manifest = batch_service._prepared_manifest(
        tool="ingest_ligand_directory",
        source={
            "path": str(plan.source),
            "format": "pdb-dir",
            "listing_sha256": plan.listing_hash,
            "source_sha256": plan.source_hash,
            "count": len(plan.paths),
        },
        engine=engine,
        counts=counts,
        params=params,
        records=merged,
    )
    result.ok = True
    result.records = merged
    result.counts = counts
    result.manifest = manifest
    try:
        result.pdbqt_files = batch_service.collect_pdbqt_files(
            merged, [stage_dir], result.pdbqt_files
        )
        target_override = (
            Path(prev_target) if prev_target and Path(prev_target).is_dir() else None
        )
        target, content_reused = batch_service.commit_directory_import(
            result,
            root=output_root,
            name=name,
            params=params,
            target=target_override,
        )
    except (OSError, batch_service.BatchError) as error:
        batch_service.remove_stage(stage_dir)
        return ToolResult(
            output=f"写配体集失败（{type(error).__name__}：{error}）", failed=True
        )

    if content_reused:
        existing_manifest = batch_service.reusable_manifest(target)
        if existing_manifest is None:
            batch_service.remove_stage(stage_dir)
            return ToolResult(
                output=(
                    f"同参数的产物目录不完整，不能当成品复用：{target}。"
                    "换一个 name 再跑，或先清理这一份。"
                ),
                failed=True,
            )
        manifest = existing_manifest
        merged = list(existing_manifest.get("records") or merged)
        counts = dict(existing_manifest.get("counts") or counts)

    batch_service.remove_stage(stage_dir)
    if prev_stage and str(prev_stage) != str(stage_dir):
        batch_service.remove_stage(prev_stage)

    if job_id:
        final_state = batch_service._attempt_record(
            attempt_id, plan.source, params, engine, fresh_auth, merged,
            counts, str(target), status="paused" if paused_now else "done",
            output_digest=batch_service.output_digest(target, merged),
            next_offset=nxt, name=name, output_root=str(output_root),
            stage_dir="",
        )
        _write_attempt_to_job(job_id, final_state)
        report_progress()

    fingerprint = fingerprint_path(target)
    handle, ledger_reused = _register_prepared(
        ledger,
        target=target,
        fingerprint=fingerprint,
        summary=f"已准备配体集 · {name} · {counts.get('prepared', 0)} 个（PDB 目录）",
        manifest=manifest,
    )
    if content_reused or ledger_reused:
        output = f"登记表里已有同一份：{handle}（未重复转换）。"
    else:
        output = f"已转换 {counts.get('prepared', 0)} 个配体，登记为 {handle}。"
    output += f"\n来源：{plan.source}（{counts.get('input', len(plan.paths))} 个 PDB）。"
    digest = _failure_digest(merged)
    if digest:
        output += "\n" + digest
    meta: dict[str, Any] = {
        "handle": handle,
        "fingerprint": fingerprint,
        "count": counts.get("prepared", 0),
        "failed": counts.get("failed", 0),
        "degraded": counts.get("degraded", counts.get("via_obabel", 0)),
        "skipped": counts.get("skipped", 0),
        "pdbqt_usable_rate": counts.get("pdbqt_usable_rate", 0.0),
        "degraded_ids": counts.get("degraded_ids", []),
        "remaining": counts.get("remaining", plan.remaining),
        "next_offset": counts.get("next_offset", plan.next_offset),
        "reused": bool(content_reused or ledger_reused),
    }
    if paused_now:
        meta.update(
            {
                "paused": True,
                "not_attempted": counts.get("not_attempted", 0),
                "environment_blocked": True,
            }
        )
    return ToolResult(output=output, meta=meta)


def _reuse_ingest_result(
    target: Path, ledger: SessionLedger, *, name: str, plan: batch_service.BatchPlan
) -> ToolResult:
    manifest = batch_service.reusable_manifest(target)
    if manifest is None:
        return ToolResult(
            output=(
                f"同参数的产物目录不完整，不能当成品复用：{target}。"
                "换一个 name 再跑，或先清理这一份。"
            ),
            failed=True,
        )
    records = list(manifest.get("records") or [])
    counts: dict[str, Any] = {
        "input": len(plan.paths),
        "selected": len(plan.selected),
        "offset": plan.offset,
        "prepared": 0,
        "via_meeko": 0,
        "via_obabel": 0,
        "failed": 0,
        "remaining": plan.remaining,
        "next_offset": plan.next_offset,
    }
    counts.update(manifest.get("counts") or {})
    fingerprint = fingerprint_path(target)
    handle, ledger_reused = _register_prepared(
        ledger,
        target=target,
        fingerprint=fingerprint,
        summary=f"已准备配体集 · {name} · {counts.get('prepared', 0)} 个（PDB 目录）",
        manifest=manifest,
    )
    output = (
        f"登记表里已有同一份：{handle}（未重复转换）。\n"
        f"来源：{plan.source}（{counts.get('input', len(plan.paths))} 个 PDB）。"
    )
    digest = _failure_digest(records)
    if digest:
        output += "\n" + digest
    return ToolResult(
        output=output,
        meta={
            "handle": handle,
            "fingerprint": fingerprint,
            "count": counts.get("prepared", 0),
            "failed": counts.get("failed", 0),
            "degraded": counts.get("degraded", counts.get("via_obabel", 0)),
            "skipped": counts.get("skipped", 0),
            "pdbqt_usable_rate": counts.get("pdbqt_usable_rate", 0.0),
            "degraded_ids": counts.get("degraded_ids", []),
            "remaining": counts.get("remaining", plan.remaining),
            "next_offset": counts.get("next_offset", plan.next_offset),
            "reused": True,
        },
    )


def _write_attempt_to_job(job_id: str, attempt: dict[str, Any]) -> None:
    """把本次尝试写回作业记录；旧尝试保留在 attempts 里。"""
    if not job_id:
        return
    try:
        record = jobs.read_job(job_id)
    except (OSError, ValueError):
        return
    previous = record.get("attempt") or {}
    attempts = list(record.get("attempts") or [])
    if previous and previous.get("attempt_id") != attempt.get("attempt_id"):
        if not any(
            item.get("attempt_id") == previous.get("attempt_id")
            for item in attempts
        ):
            attempts.append(previous)
    jobs.update_job(job_id, attempt=attempt, attempts=attempts)


def _attempt_authorization(ledger: SessionLedger, job_id: str) -> str:
    """本次尝试的授权凭据：本次调用实际持有的登记表实例 + 作业编号。

    每次新尝试现生成（含随机段），旧尝试写下的凭据不会通过校验；拿不到登记表
    实例就没有凭据。
    """
    if not isinstance(ledger, SessionLedger) or not job_id:
        return ""
    session_id = str(getattr(ledger, "session_id", "") or "inline")
    return f"{session_id}:{job_id}:{secrets.token_hex(4)}"


# ---------------------------------------------------------------------------
# 待筛库的第一道闸：PAINS / Brenk / 去重 / 性质窗口
# ---------------------------------------------------------------------------
CURATED_DIR = "curated"
CURATED_COLUMNS: tuple[str, ...] = CSV_COLUMNS + ("flags",)

DEFAULT_MAX_MW = 500.0
MAX_MW_LIMIT = 2000.0
DEDUPE_MODES = ("none", "canonical", "inchikey", "scaffold")
MODE_MODES = ("drop", "flag")
MAX_DROP_EXAMPLES = 5
INCHIKEY_SKELETON = 14


# ---------------------------------------------------------------------------
# 叠合：把一组分子放进同一个参考系
# ---------------------------------------------------------------------------
ALIGNED_DIR = "aligned"
ALIGNED_SDF = "aligned.sdf"
DEFAULT_ALIGN_RMSD = 2.5
MIN_ALIGN_ATOMS = 6


def aligned_ligandset_dir() -> Path:
    """叠合产物的根。测试替换它，避免写用户家目录。"""
    return ligands_dir() / ALIGNED_DIR


def embed_smiles(smiles: str, *, seed: int = DEFAULT_SEED) -> tuple[Any, str]:
    """从 SMILES 生成一个 3D 构象，返回 `(分子, 失败原因)`。种子固定，两次跑同一套坐标。"""
    from rdkit import Chem
    from rdkit.Chem import AllChem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None, "SMILES 解析失败"
    mol = Chem.AddHs(mol)
    params = AllChem.ETKDGv3()
    params.randomSeed = seed
    if AllChem.EmbedMolecule(mol, params) != 0:
        return None, "生成 3D 构象失败"
    return Chem.RemoveHs(mol), ""


def align_to_reference(
    reference: Any,
    mol: Any,
    *,
    min_atoms: int = MIN_ALIGN_ATOMS,
    max_rmsd: float = DEFAULT_ALIGN_RMSD,
) -> tuple[Any, float, str]:
    """按最大公共子结构把 `mol` 叠到 `reference` 上（原地改构象）。

    返回 `(分子, rmsd, 失败原因)`。失败时不抛——叠不上是很正常的事（不是同一个系列），
    调用方要逐条记下来而不是整批失败。
    """
    from rdkit import Chem, rdBase
    from rdkit.Chem import rdFMCS, rdMolAlign

    with rdBase.BlockLogs():
        try:
            mcs = rdFMCS.FindMCS(
                [reference, mol], timeout=5, ringMatchesRingOnly=True, completeRingsOnly=True
            )
        except Exception as error:
            return mol, 0.0, f"MCS 搜索失败（{type(error).__name__}）"
    if mcs.numAtoms < min_atoms:
        return mol, 0.0, f"与参考分子的公共骨架只有 {mcs.numAtoms} 个原子"
    pattern = Chem.MolFromSmarts(mcs.smartsString)
    if pattern is None:
        return mol, 0.0, "MCS 的 SMARTS 解析不了"
    probe = mol.GetSubstructMatch(pattern)
    target = reference.GetSubstructMatch(pattern)
    if not probe or not target:
        return mol, 0.0, "公共骨架在这两个分子里都对不上"
    try:
        rmsd = float(
            rdMolAlign.AlignMol(mol, reference, atomMap=list(zip(probe, target)))
        )
    except Exception as error:
        return mol, 0.0, f"叠合失败（{type(error).__name__}）"
    if rmsd > max_rmsd:
        return mol, rmsd, f"叠合后 RMSD {rmsd:.2f} Å 超过 {max_rmsd:g} Å"
    return mol, rmsd, ""


def _align_items(
    rows: Sequence[PrepItem],
    reference: Any,
    *,
    min_atoms: int,
    cutoff: float,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[float]]:
    aligned: list[dict[str, Any]] = []
    dropped: list[dict[str, str]] = []
    rmsds: list[float] = []
    for item in rows:
        mol, reason = embed_smiles(item.cleaned.smiles)
        if mol is None:
            dropped.append({"id": item.id, "reason": reason})
            continue
        if reference is None:
            reference = mol
            aligned.append({"id": item.id, "name": item.name, "mol": mol, "rmsd": 0.0,
                            "smiles": item.cleaned.smiles,
                            "input_smiles": item.cleaned.input_smiles,
                            "heavy_atoms": item.cleaned.heavy_atoms,
                            "source_index": item.source_index})
            continue
        mol, rmsd, why = align_to_reference(
            reference, mol, min_atoms=min_atoms, max_rmsd=float(cutoff)
        )
        if why:
            dropped.append({"id": item.id, "reason": why})
            continue
        rmsds.append(rmsd)
        aligned.append({"id": item.id, "name": item.name, "mol": mol, "rmsd": rmsd,
                        "smiles": item.cleaned.smiles,
                        "input_smiles": item.cleaned.input_smiles,
                        "heavy_atoms": item.cleaned.heavy_atoms,
                        "source_index": item.source_index})
    return aligned, dropped, rmsds


def _render_aligned(
    *, handle: str, kept: int, dropped: Sequence[dict[str, str]], mean_rmsd: float | None,
    target: Path,
) -> str:
    lines = [f"叠合完成，登记为 {handle}。"]
    lines.append(
        f"{kept} 个分子叠到同一个参考系里"
        + (f"，平均 RMSD {mean_rmsd:.2f} Å。" if mean_rmsd is not None else "。")
    )
    if dropped:
        lines.append(f"{len(dropped)} 个没叠上（不是同一个系列）：")
        for item in dropped[:3]:
            lines.append(f"  · {item['id']}：{item['reason']}")
    lines.append(f"产物目录：{target}")
    lines.append(f"下一步：build_pharmacophore(actives={handle}) 直接用这份坐标，不再重新叠合。")
    return "\n".join(lines)


class AlignLigandsTool(Tool):
    """把一组配体叠到同一个参考系里。"""

    spec = ToolSpec(
        name="align_ligands",
        description=(
            "这组配体能不能叠到同一个参考分子上？\n"
            "输入：ligands 填配体集；reference 指定参考分子；rmsd_cutoff 与 min_atoms 控制接受条件。\n"
            "输出：状态 aligned 的配体集（aligned.sdf 与 ligands.csv），可直接交给 build_pharmacophore。\n"
            "边界：叠不上的逐条列出原因，不静默丢掉；它们本来就不是同一个系列，叠出来的药效团没有意义。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "ligands": {"type": "string", "description": "待叠合的配体集 handle"},
                "reference": {
                    "type": "string",
                    "description": "可选：用哪个分子当参考（另一个配体集 handle）；默认用第一个能叠的分子",
                },
                "rmsd_cutoff": {
                    "type": "number",
                    "description": f"叠合后 RMSD 上限（埃），默认 {DEFAULT_ALIGN_RMSD:g}",
                },
                "min_atoms": {
                    "type": "integer",
                    "description": f"公共骨架至少多少个原子，默认 {MIN_ALIGN_ATOMS}",
                },
                "name": {"type": "string", "description": "显示名，只影响产物目录名"},
            },
            "required": ["ligands"],
            "additionalProperties": False,
        },
    )
    primary_argument = "ligands"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：align_ligands 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw = str(arguments.get("ligands") or "").strip()
        if not raw:
            return ToolResult(output="缺少参数 ligands。", failed=True)
        try:
            entry = ledger.get(raw)
            expect_handle(entry, LigandSetHandle, "ligands")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        cutoff = arguments.get("rmsd_cutoff", DEFAULT_ALIGN_RMSD)
        min_atoms = arguments.get("min_atoms", MIN_ALIGN_ATOMS)
        if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not 0.1 <= cutoff <= 10:
            return ToolResult(output="参数 rmsd_cutoff 要在 0.1 到 10 之间", failed=True)
        if isinstance(min_atoms, bool) or not isinstance(min_atoms, int) or not 3 <= min_atoms <= 50:
            return ToolResult(output="参数 min_atoms 要在 3 到 50 之间", failed=True)

        try:
            require_chem()
        except ToolError as error:
            return error.as_result()
        try:
            rows = (await asyncio.to_thread(_source_cleaned, entry))[0]
        except LigandError as error:
            return ToolResult(output=str(error), failed=True)
        if len(rows) < 2:
            return ToolResult(output="少于两个分子，没有可叠合的对象。", failed=True)

        reference_mol = None
        raw_reference = str(arguments.get("reference") or "").strip()
        if raw_reference:
            try:
                reference_entry = ledger.get(raw_reference)
                expect_handle(reference_entry, LigandSetHandle, "reference")
                reference_rows = (await asyncio.to_thread(_source_cleaned, reference_entry))[0]
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            if not reference_rows:
                return ToolResult(output="参考配体集里没有分子。", failed=True)
            reference_mol, reason = await asyncio.to_thread(
                embed_smiles, reference_rows[0].cleaned.smiles
            )
            if reference_mol is None:
                return ToolResult(output=f"参考分子生成 3D 失败：{reason}", failed=True)

        from rdkit import Chem

        aligned, dropped, rmsds = await asyncio.to_thread(
            _align_items, rows, reference_mol, min_atoms=min_atoms, cutoff=float(cutoff)
        )
        if len(aligned) < 2:
            return ToolResult(
                output=(
                    f"只有 {len(aligned)} 个分子叠上了（至少要有 2 个）。"
                    + "".join(f"\n  · {item['id']}：{item['reason']}" for item in dropped[:5])
                ),
                failed=True,
            )

        params = {
            "source": str(entry.handle),
            "reference": raw_reference,
            "rmsd_cutoff": float(cutoff),
            "min_atoms": min_atoms,
        }
        stem = str(arguments.get("name") or "aligned")
        try:
            target, reused = await asyncio.to_thread(
                products.content_dir,
                aligned_ligandset_dir(),
                stem,
                params,
                (MANIFEST_FILE, CSV_FILE, ALIGNED_SDF, PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(output=f"建产物目录失败：{error}", failed=True)

        handle = ""
        if reused:
            target_fingerprint = await asyncio.to_thread(fingerprint_path, target)
            existing = await asyncio.to_thread(
                ledger.find,
                kind="ligandset",
                fingerprint=target_fingerprint,
                include_archived=True,
            )
            for candidate in existing:
                if str((candidate.meta or {}).get("stage") or "") == "aligned":
                    handle = str(candidate.handle)
                    break
        mean_rmsd = sum(rmsds) / len(rmsds) if rmsds else None
        if not handle:
            manifest = {
                "kind": "ligandset",
                "stage": "aligned",
                "tool": "align_ligands",
                "source": {"handle": str(entry.handle)},
                "reference": raw_reference,
                "params": params,
                "counts": {"input": len(rows), "aligned": len(aligned),
                           "dropped": len(dropped)},
                "mean_rmsd": None if mean_rmsd is None else round(mean_rmsd, 3),
                "results": [
                    {"id": item["id"], "rmsd": round(item["rmsd"], 3),
                     "atoms": item["heavy_atoms"]}
                    for item in aligned
                ],
                "dropped": dropped,
                "file": ALIGNED_SDF,
            }
            try:
                def _persist_aligned() -> None:
                    # content_dir 只建了根目录：SDWriter 不会替我们建叶子目录
                    target.mkdir(parents=True, exist_ok=True)
                    writer = Chem.SDWriter(str(target / ALIGNED_SDF))
                    try:
                        for item in aligned:
                            item["mol"].SetProp("_Name", item["id"])
                            writer.write(item["mol"])
                    finally:
                        writer.close()
                    # 多一列 align_rmsd：`_csv_text` 的列是固定的（CSV_COLUMNS），这里自己写，
                    # 否则那一列会被静默丢掉——而它正是「这个分子叠得好不好」的唯一记录。
                    columns = list(CSV_COLUMNS) + ["align_rmsd"]
                    buffer = io.StringIO()
                    writer_csv = csv.DictWriter(
                        buffer, fieldnames=columns, lineterminator="\n", extrasaction="ignore"
                    )
                    writer_csv.writeheader()
                    for item in aligned:
                        writer_csv.writerow(
                            {
                                "id": item["id"],
                                "name": item["name"],
                                "smiles": item["smiles"],
                                "input_smiles": item["input_smiles"],
                                "heavy_atoms": item["heavy_atoms"],
                                "source_index": item["source_index"],
                                "align_rmsd": round(item["rmsd"], 3),
                            }
                        )
                    products.write_text_atomic(target / CSV_FILE, buffer.getvalue())
                    products.write_json_atomic(target / MANIFEST_FILE, manifest)
                    products.write_json_atomic(target / PARAMS_FILE, params)

                await asyncio.to_thread(_persist_aligned)
            except OSError as error:
                return ToolResult(output=f"写产物失败：{error}", failed=True)
            fingerprint = await asyncio.to_thread(fingerprint_path, target)
            registered = await asyncio.to_thread(
                ledger.add,
                "ligandset",
                path=target,
                summary=f"叠合后的配体集 · {len(aligned)} 个（{stem}）",
                fingerprint=fingerprint,
                parents=[entry.handle],
                meta={
                    "kind": "ligandset",
                    "stage": "aligned",
                    "tool": "align_ligands",
                    "counts": manifest["counts"],
                    "mean_rmsd": manifest["mean_rmsd"],
                    "sdf": ALIGNED_SDF,
                    "file": CSV_FILE,
                    "manifest": MANIFEST_FILE,
                },
                link_current_receptor=False,
            )
            handle = str(registered.handle)

        return ToolResult(
            output=_render_aligned(
                handle=handle, kept=len(aligned), dropped=dropped,
                mean_rmsd=None if mean_rmsd is None else round(mean_rmsd, 3),
                target=target,
            ),
            meta={"handle": handle, "count": len(aligned), "dropped": len(dropped),
                  "reused": bool(handle) and reused},
        )


def domain_tools() -> list[Tool]:
    """这组模块登记的全部工具。"""
    return [AlignLigandsTool()]


if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
