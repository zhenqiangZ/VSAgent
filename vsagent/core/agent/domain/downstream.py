"""下游消费者读取制备/科研产物的契约层（PR-02B）。

目标：用「每个消费者真正读取的字段」定义验收，解除消费者对旧工具名、
私有方法（`ligand._source_cleaned`、`screen._smiles_of`）与各自手拼路径的依赖。

本模块只读：不改写产物、不登记、不调用旧工具。约定：

- 产物目录来自 `entry.path`；manifest 一律用 `manifest.json`。
- 产物内相对路径一律**相对产物根**解析（`resolve_product_path`），拒绝绝对路径、
  越界（`..`、符号链接逃逸）与目录本身；同一路径不再叠第二层（例如 `ligands/`）。
- 读取失败抛 `ReadProblem(code, message)`，`code` 是稳定类别。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

MANIFEST_FILE = "manifest.json"
CSV_FILE = "ligands.csv"
PARAMS_FILE = "params.json"
PDBQT_DIR = "ligands"
POSE_PDBQT_FIELD = "pose_pdbqt"
POSE_PDB_FIELD = "pose_pdb"

NOT_PREPARED = "not_prepared"
STAGE_MISMATCH = "stage_mismatch"
DIRECTORY_MISSING = "directory_missing"
MANIFEST_MISSING = "manifest_missing"
MANIFEST_INVALID = "manifest_invalid"
FILE_MISSING = "file_missing"
PATH_ESCAPES = "path_escapes"
BAD_NAME = "bad_name"
UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class ReadProblem(Exception):
    """读取失败：`code` 是稳定类别，`message` 是给人看的诊断。"""

    code: str
    message: str

    def __str__(self) -> str:
        return self.message


def product_root(entry: Any) -> Path:
    """条目的产物根目录；不在或不是目录时给 `DIRECTORY_MISSING`。"""
    raw = getattr(entry, "path", None)
    if raw is None or str(raw).strip() == "":
        raise ReadProblem(
            DIRECTORY_MISSING,
            f"{getattr(entry, 'handle', entry)} 没有产物路径；重新准备并登记产物。",
        )
    root = Path(raw)
    if not root.is_dir():
        raise ReadProblem(
            DIRECTORY_MISSING,
            f"{getattr(entry, 'handle', entry)} 的产物目录不在了：{root}；重新准备并登记产物。",
        )
    return root


def _manifest(entry: Any) -> dict[str, Any]:
    """读产物根的 manifest.json（对象）；缺失/坏 JSON 分别报类别。"""
    root = product_root(entry)
    path = root / MANIFEST_FILE
    if not path.is_file():
        raise ReadProblem(
            MANIFEST_MISSING,
            f"{getattr(entry, 'handle', entry)} 缺少 {MANIFEST_FILE}：{root}",
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ReadProblem(
            MANIFEST_INVALID,
            f"读 {path} 失败（{type(error).__name__}：{error}）",
        ) from error
    if not isinstance(payload, dict):
        raise ReadProblem(MANIFEST_INVALID, f"{path} 不是 JSON 对象")
    return payload


def resolve_product_path(root: Path, relative: Any) -> Path:
    """把产物内相对路径解析到 `root` 之下。

    只接受非空相对路径；绝对路径、盘符、`..`、解析后逃出 root（含符号链接）
    一律 `PATH_ESCAPES`；路径必须指向已存在的普通文件，否则 `FILE_MISSING`。
    返回解析后的真实路径；调用方不得再拼 `ligands/` 等前缀。
    """
    root = Path(root)
    text = str(relative or "").strip()
    if not text:
        raise ReadProblem(BAD_NAME, "产物里的相对路径为空")
    if Path(text).is_absolute() or (len(text) > 1 and text[1] == ":"):
        raise ReadProblem(PATH_ESCAPES, f"产物里的路径必须是相对路径：{text}")
    parts = [part for part in text.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts or len(parts) > 16:
        raise ReadProblem(BAD_NAME, f"产物里的路径不合法：{text}")
    if any(part == ".." for part in parts):
        raise ReadProblem(PATH_ESCAPES, f"产物里的路径越界（含 ..）：{text}")
    base = root.resolve()
    resolved = (base / Path(*parts)).resolve()
    try:
        resolved.relative_to(base)
    except ValueError as error:
        raise ReadProblem(PATH_ESCAPES, f"产物里的路径越界：{text}") from error
    if not resolved.is_file():
        raise ReadProblem(FILE_MISSING, f"产物文件不在：{resolved}")
    return resolved


def resolve_single_name(root: Path, name: Any, *, default: str, label: str) -> Path:
    """meta 里的单文件名（`pdb_file`/`pdbqt_file`/`box_file`/`ligand_file`）解析。

    只允许纯文件名：带目录分隔符或 `..` 时 `BAD_NAME`（明确拒绝目录穿越）。
    """
    text = str(name or default).strip() or default
    if text in (".", "..") or "/" in text or "\\" in text or Path(text).name != text:
        raise ReadProblem(BAD_NAME, f"受体 meta 里的 {label} 不是文件名：{text}")
    return resolve_product_path(root, text)


@dataclass(frozen=True, slots=True)
class ReceptorFiles:
    """受体读取结果：只给出路径与 meta，不替消费者判断盒子。"""

    root: Path
    meta: Mapping[str, Any]
    pdb: Path | None = None
    pdbqt: Path | None = None
    ligand: Path | None = None
    box_file: Path | None = None


def read_receptor_inputs(
    entry: Any,
    *,
    require_pdbqt: bool = False,
    require_ligand: bool = False,
    require_pdb: bool = True,
) -> ReceptorFiles:
    """受体 prepared 产物的读取契约。

    检查条目类型、`meta.stage == "prepared"`、产物目录、`pdb_file`/`pdbqt_file`/
    `ligand_file`/`box_file` 的单文件名与存在性。`box_file` 只解析路径；盒子内容
    仍由 `docking.read_box` 校验（消费者各自决定是否回退到 meta.params）。
    """
    if getattr(getattr(entry, "handle", None), "kind", "") != "receptor":
        raise ReadProblem(UNSUPPORTED, f"{getattr(entry, 'handle', entry)} 不是受体条目")
    meta = dict(getattr(entry, "meta", None) or {})
    if str(meta.get("stage") or "") != "prepared":
        raise ReadProblem(
            NOT_PREPARED,
            f"受体 {getattr(entry, 'handle', '')} 尚未满足输入要求"
            f"（当前 stage={meta.get('stage') or '未知'}）。",
        )
    root = product_root(entry)
    pdb = None
    if require_pdb or meta.get("pdb_file"):
        pdb = resolve_single_name(
            root, meta.get("pdb_file"), default="receptor.pdb", label="pdb_file"
        )
    pdbqt = None
    if meta.get("pdbqt_file"):
        pdbqt = resolve_single_name(
            root, meta.get("pdbqt_file"), default="receptor.pdbqt", label="pdbqt_file"
        )
    elif require_pdbqt:
        pdbqt = resolve_single_name(root, None, default="receptor.pdbqt", label="pdbqt_file")
    ligand = None
    if meta.get("ligand_file"):
        ligand = resolve_single_name(
            root, meta.get("ligand_file"), default="ligand.pdb", label="ligand_file"
        )
    box_file = None
    if meta.get("box_file"):
        box_file = resolve_single_name(
            root, meta.get("box_file"), default="box.txt", label="box_file"
        )
    if require_pdbqt and pdbqt is None:
        raise ReadProblem(FILE_MISSING, f"受体缺少 PDBQT：{root}")
    if require_ligand and ligand is None:
        raise ReadProblem(FILE_MISSING, f"受体没有留下共晶配体 ligand_file：{root}")
    return ReceptorFiles(
        root=root, meta=meta, pdb=pdb, pdbqt=pdbqt, ligand=ligand, box_file=box_file
    )


# ---------------------------------------------------------------------------
# 配体
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class LigandInput:
    """配体读取结果：records 是消费者可直接使用的行。"""

    kind: str  # prepared / docking / ligandset
    root: Path
    manifest: Mapping[str, Any]
    records: tuple[dict[str, Any], ...]
    known_ids: tuple[str, ...] = ()
    unusable_ids: tuple[str, ...] = ()


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _float_or_none(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _records_of_prepared(entry: Any) -> LigandInput:
    manifest = _manifest(entry)
    if str(manifest.get("stage") or "") != "prepared":
        raise ReadProblem(
            STAGE_MISMATCH,
            f"配体集 {getattr(entry, 'handle', '')} 的 manifest 不是 prepared 状态"
            f"（stage={manifest.get('stage') or '未知'}）",
        )
    root = product_root(entry)
    records: list[dict[str, Any]] = []
    known: list[str] = []
    unusable: list[str] = []
    for index, record in enumerate(manifest.get("records") or [], start=1):
        if not isinstance(record, Mapping):
            continue
        identifier = str(record.get("id") or f"LIG-{index:04d}")
        known.append(identifier)
        if str(record.get("status") or "") != "ok":
            unusable.append(identifier)
            continue
        try:
            source = resolve_product_path(root, record.get("pdbqt"))
        except ReadProblem:
            unusable.append(identifier)
            continue
        records.append(
            {
                "id": identifier,
                "name": str(record.get("name") or identifier),
                "smiles": str(record.get("smiles") or ""),
                "heavy_atoms": _as_int(record.get("heavy_atoms")),
                "quality_status": str(record.get("quality_status") or ""),
                "source_index": _as_int(record.get("source_index")),
                "pdbqt": str(record.get("pdbqt") or ""),
                "path": source,
            }
        )
    return LigandInput(
        kind="prepared",
        root=root,
        manifest=manifest,
        records=tuple(records),
        known_ids=tuple(known),
        unusable_ids=tuple(unusable),
    )


def _records_of_docking(entry: Any) -> LigandInput:
    manifest = _manifest(entry)
    root = product_root(entry)
    records: list[dict[str, Any]] = []
    unusable: list[str] = []
    for result in manifest.get("results") or []:
        if not isinstance(result, Mapping):
            continue
        identifier = str(result.get("id") or "")
        if str(result.get("status") or "") != "ok":
            unusable.append(identifier)
            continue
        try:
            source = resolve_product_path(root, result.get(POSE_PDBQT_FIELD))
        except ReadProblem:
            unusable.append(identifier)
            continue
        records.append(
            {
                "id": identifier or source.stem,
                "name": str(result.get("name") or identifier),
                "smiles": str(result.get("smiles") or ""),
                "score": result.get("score"),
                "path": source,
            }
        )
    return LigandInput(
        kind="docking",
        root=root,
        manifest=manifest,
        records=tuple(records),
        unusable_ids=tuple(unusable),
    )


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    import csv

    try:
        with Path(path).open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise ReadProblem(MANIFEST_INVALID, f"配体表没有表头：{path}")
            return [dict(row) for row in reader]
    except OSError as error:
        raise ReadProblem(FILE_MISSING, f"读 {path} 失败（{type(error).__name__}：{error}）") from error
    except UnicodeDecodeError as error:
        raise ReadProblem(MANIFEST_INVALID, f"读 {path} 失败（编码不是 UTF-8：{error}）") from error


def _records_of_ligand_table(entry: Any) -> LigandInput:
    """配体集（原始/精选/参考/ADMET 等）：目录里的 ligands.csv 或直接文件。"""
    raw = getattr(entry, "path", None)
    if raw is None:
        raise ReadProblem(DIRECTORY_MISSING, f"{getattr(entry, 'handle', entry)} 没有产物路径")
    path = Path(raw)
    csv_path = path / CSV_FILE if path.is_dir() else path
    if not csv_path.is_file():
        raise ReadProblem(
            FILE_MISSING, f"{getattr(entry, 'handle', entry)} 的配体表读不出来：{csv_path} 不是文件"
        )
    rows = _read_csv_rows(csv_path)
    records: list[dict[str, Any]] = []
    for index, row in enumerate(rows, start=1):
        smiles = str(row.get("smiles") or "").strip()
        if not smiles:
            continue
        identifier = str(row.get("id") or row.get("molecule_chembl_id") or "").strip() or f"LIG-{index:04d}"
        name = str(row.get("name") or row.get("molecule_pref_name") or "").strip() or identifier
        records.append(
            {
                "id": identifier,
                "name": name,
                "smiles": smiles,
                "input_smiles": str(row.get("input_smiles") or smiles),
                "heavy_atoms": _as_int(row.get("heavy_atoms")),
                "source_index": _as_int(row.get("source_index")) or index,
                "pchembl_value": _float_or_none(row.get("pchembl_value")),
            }
        )
    return LigandInput(kind="ligandset", root=path, manifest={}, records=tuple(records))


def read_ligand_records(entry: Any, *, kind: str | None = None) -> LigandInput:
    """配体读取契约。

    - `kind="prepared"`：manifest stage=prepared，每条 status=ok 且 `pdbqt` 可解析到
      产物根下的真实文件（`ligands/x.pdbqt` 形式，不再拼 `pdbqt_dir`）。
    - `kind="docking"`：`results[*].status == "ok"` 且 `pose_pdbqt` 可解析。
    - `kind="ligandset"`：目录里的 `ligands.csv`（或文件本身）。
    - 不给 `kind`：按条目类型推断：`meta.kind == "docking"` → docking；
      `meta.kind == "ligandset"` → prepared（有 manifest）或 ligandset（只有 csv）。
    """
    meta = dict(getattr(entry, "meta", None) or {})
    if kind is None:
        if str(meta.get("kind") or "") == "docking":
            kind = "docking"
        elif str(meta.get("stage") or "") == "prepared":
            kind = "prepared"
        else:
            kind = "ligandset"
    if kind == "docking":
        return _records_of_docking(entry)
    if kind == "prepared":
        return _records_of_prepared(entry)
    if kind == "ligandset":
        return _records_of_ligand_table(entry)
    raise ReadProblem(UNSUPPORTED, f"不认识的配体读取种类：{kind!r}")


def read_ligand_table(entry: Any) -> list[dict[str, str]]:
    """配体集的原始行（`ligands.csv` 或条目指向的 CSV 文件），保留全部列。"""
    raw = getattr(entry, "path", None)
    if raw is None:
        raise ReadProblem(DIRECTORY_MISSING, f"{getattr(entry, 'handle', entry)} 没有产物路径")
    path = Path(raw)
    csv_path = path / CSV_FILE if path.is_dir() else path
    if not csv_path.is_file():
        raise ReadProblem(
            FILE_MISSING, f"{getattr(entry, 'handle', entry)} 的配体表读不出来：{csv_path} 不是文件"
        )
    return _read_csv_rows(csv_path)


def read_activity_table(entry: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """活性表：只收带 `pchembl_value` 的行（保留单位、关系符、来源列）。

    返回 `(rows, columns)`；缺 `pchembl_value` 列时返回 `([], columns)`，由调用方提示。
    """
    rows = read_ligand_table(entry)
    if not rows:
        return [], []
    columns = list(rows[0].keys())
    if "pchembl_value" not in columns:
        return [], columns
    out: list[dict[str, Any]] = []
    for index, row in enumerate(rows, start=1):
        smiles = str(row.get("smiles") or "").strip()
        try:
            pk = float(row.get("pchembl_value"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if not smiles or pk != pk:
            continue
        out.append(
            {
                "id": str(row.get("id") or row.get("molecule_chembl_id") or f"LIG-{index:04d}").strip(),
                "chembl_id": str(
                    row.get("molecule_chembl_id") or row.get("parent_molecule_chembl_id") or ""
                ).strip(),
                "name": str(row.get("name") or "").strip(),
                "smiles": smiles,
                "pchembl": pk,
                "pchembl_value": pk,
                "unit": str(row.get("unit") or "").strip(),
                "relation": str(row.get("relation") or "").strip(),
                "source_id": str(row.get("source_id") or "").strip(),
                "record_id": str(row.get("record_id") or "").strip(),
                "source_index": _as_int(row.get("source_index")) or index,
                "row": dict(row),
            }
        )
    return out, columns


def read_reference_records(entry: Any) -> list[dict[str, Any]]:
    """参考集/活性来源：与 `read_activity_table` 同形，保留标签、单位与来源。

    来源可以是配体集目录（`ligands.csv`）或单个 CSV 文件（如 ChEMBL actives）。
    """
    rows, _columns = read_activity_table(entry)
    return rows


def read_candidate_rows(entry: Any) -> list[dict[str, str]]:
    """候选表 `candidates.json` 的 rows（id/name/smiles）；坏表给稳定类别。"""
    root = product_root(entry)
    path = root / "candidates.json"
    if not path.is_file():
        raise ReadProblem(FILE_MISSING, f"{getattr(entry, 'handle', entry)} 缺少 candidates.json：{root}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ReadProblem(MANIFEST_INVALID, f"读 {path} 失败（{type(error).__name__}：{error}）") from error
    if not isinstance(payload, dict):
        raise ReadProblem(MANIFEST_INVALID, f"{path} 不是 JSON 对象")
    rows: list[dict[str, str]] = []
    for item in payload.get("rows") or []:
        if not isinstance(item, Mapping):
            continue
        identifier = str(item.get("id") or "").strip()
        smiles = str(item.get("smiles") or "").strip()
        if identifier and smiles:
            rows.append({"id": identifier, "name": str(item.get("name") or ""), "smiles": smiles})
    return rows


def read_pose_files(
    entry: Any,
    *,
    field: str = POSE_PDBQT_FIELD,
    wanted: Iterable[str] | None = None,
) -> tuple[dict[str, Path], dict[str, ReadProblem]]:
    """对接产物 `results[*].<field>` → 产物根下的真实文件。

    返回 `(ok, problems)`：ok 是 `{id: path}`；缺文件/越界的记录进 problems，
    由调用方决定跳过还是报错。`field` 取 `pose_pdbqt`（打分）或 `pose_pdb`
    （形状体积、接触图等只读 PDB 的消费者）。
    """
    root = product_root(entry)
    manifest = _manifest(entry)
    wanted_set = set(wanted) if wanted is not None else None
    ok: dict[str, Path] = {}
    problems: dict[str, ReadProblem] = {}
    for item in manifest.get("results") or []:
        if not isinstance(item, Mapping):
            continue
        identifier = str(item.get("id") or "")
        if wanted_set is not None and identifier not in wanted_set:
            continue
        if str(item.get("status") or "") not in ("", "ok"):
            problems[identifier] = ReadProblem(
                FILE_MISSING, f"{identifier} 的对接状态是 {item.get('status')}"
            )
            continue
        try:
            ok[identifier] = resolve_product_path(root, item.get(field))
        except ReadProblem as problem:
            problems[identifier] = problem
    return ok, problems


__all__ = [
    "MANIFEST_FILE", "CSV_FILE", "PARAMS_FILE", "PDBQT_DIR",
    "ReadProblem", "ReceptorFiles", "LigandInput",
    "NOT_PREPARED", "STAGE_MISMATCH", "DIRECTORY_MISSING", "MANIFEST_MISSING",
    "MANIFEST_INVALID", "FILE_MISSING", "PATH_ESCAPES", "BAD_NAME", "UNSUPPORTED",
    "product_root", "resolve_product_path", "resolve_single_name",
    "read_receptor_inputs", "read_ligand_records", "read_ligand_table",
    "read_activity_table", "read_reference_records", "read_candidate_rows",
    "read_pose_files",
]
