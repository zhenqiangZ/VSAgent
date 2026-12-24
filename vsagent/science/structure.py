"""结构档案读取与对象身份适配。

后端固定为 gemmi 0.7.5（延迟导入）。保留模型、链、作者编号、标准编号、插入码、
替代位置、元素与来源；坐标缺失记录为 ``None``，绝不补零。缺失残基只在声明序列
（实体/SEQRES）可核对时给出差值；资料不足时返回 ``None``（未知），不把未知说成 0。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import DependencyUnavailable, ScienceError


class StructureError(ScienceError):
    """结构文件或坐标文本无法按声明格式读取。"""


class MissingCoordinateError(StructureError):
    """选中的原子缺少坐标；不能用 0 代替。"""


@dataclass(frozen=True)
class AtomRecord:
    """一个原子记录，带统一索引与对象身份。"""

    index: int
    model: int
    chain: str
    number: int
    icode: str
    resname: str
    name: str
    altloc: str
    element: str
    hetero: bool
    coord: tuple[float, float, float] | None
    label_seq: int | None
    entity_type: str


@dataclass(frozen=True)
class ResidueRecord:
    """按 (模型, 链, 作者编号, 插入码, 残基名) 保留的残基对象。"""

    model: int
    chain: str
    number: int
    icode: str
    resname: str
    label_seq: int | None
    hetero: bool
    entity_type: str
    altlocs: tuple[str, ...]
    atom_indices: tuple[int, ...]


@dataclass(frozen=True)
class StructureRecord:
    """一次结构读取的不可变结果；``source`` 与格式随结果保留。"""

    source: str
    format: str
    models: int
    model_numbers: tuple[int, ...]
    atoms: tuple[AtomRecord, ...]
    residues: tuple[ResidueRecord, ...]
    declared_lengths: tuple[tuple[str, int], ...] = ()
    declared_sequences: tuple[tuple[str, str], ...] = ()
    notes: tuple[str, ...] = ()


def _gemmi() -> Any:
    try:
        import gemmi
    except Exception as error:  # 缺依赖或装坏都保留具体原因
        raise DependencyUnavailable(
            f"读取结构需要 gemmi（已核验 0.7.5）：{type(error).__name__}：{error}"
        ) from error
    return gemmi


def _normalize_format(raw: str | None, source: Path | None, text: str) -> str:
    value = str(raw or "").strip().lower()
    if value in {"pdb", "ent"}:
        return "pdb"
    if value in {"cif", "mmcif"}:
        return "mmcif"
    if value:
        raise StructureError(f"不支持的结构格式：{raw!r}（只支持 pdb / mmcif）")
    if source is not None:
        suffix = source.suffix.lower()
        if suffix in {".cif", ".mmcif"}:
            return "mmcif"
        if suffix in {".pdb", ".ent"}:
            return "pdb"
    head = text.lstrip()[:32].lower()
    return "mmcif" if head.startswith("data_") else "pdb"


def _clean_altloc(value: Any) -> str:
    text = str(value or "")
    if text in {"\x00", "\0"}:
        return ""
    return text.strip()


def _entity_kind(value: Any) -> str:
    name = getattr(value, "name", "")
    text = str(name or value or "").strip().lower()
    if text in {"polymer", "nonpolymer", "water"}:
        return text
    return "unknown"


def _read_text(
    source: str | Path, *, format: str | None, label: str
) -> tuple[str, str, str]:
    """返回 (坐标文本, 来源标签, 实际格式)。"""
    if isinstance(source, Path):
        path: Path | None = source.expanduser()
        text: str | None = None
    elif isinstance(source, str):
        candidate = Path(source).expanduser()
        if "\n" in source or "\r" in source:
            path = None
            text = source
        elif candidate.is_file():
            path = candidate
            text = None
        elif format is not None and source.strip():
            path = None
            text = source
        else:
            path = candidate
            text = None
    else:
        raise StructureError("结构来源必须是路径或坐标文本")
    if path is not None:
        if not path.is_file():
            raise StructureError(f"找不到结构文件：{path}")
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise StructureError(
                f"结构文件读不出来：{type(error).__name__}：{error}"
            ) from error
        source_label = label or str(path)
    else:
        assert text is not None
        source_label = label or "<text>"
    actual = _normalize_format(format, path if path is not None else None, text)
    return text, source_label, actual


def _pdb_coord_flags(text: str) -> list[bool]:
    """逐条 ATOM/HETATM 记录标记坐标三列是否完整且有限。

    gemmi 把空白坐标列读成 0.0；这里在原始 PDB 行上核对，避免把“没写坐标”
    与真实零点混为一谈。
    """
    flags: list[bool] = []
    for line in text.splitlines():
        if not (line.startswith("ATOM  ") or line.startswith("HETATM")):
            continue
        if len(line) < 54:
            flags.append(False)
            continue
        fields = (line[30:38], line[38:46], line[46:54])
        ok = True
        for field in fields:
            raw = field.strip()
            if not raw or raw in {".", "?"}:
                ok = False
                break
            try:
                value = float(raw)
            except ValueError:
                ok = False
                break
            if not math.isfinite(value):
                ok = False
                break
        flags.append(ok)
    return flags


def read_structure(
    source: str | Path,
    *,
    format: str | None = None,
    label: str = "",
) -> StructureRecord:
    """读取 PDB 或 mmCIF，保留编号、插入码、替代位置与来源。"""
    gemmi = _gemmi()
    text, source_label, actual = _read_text(source, format=format, label=label)
    try:
        if actual == "pdb":
            structure = gemmi.read_pdb_string(text)
        else:
            document = gemmi.cif.read_string(text)
            structure = gemmi.make_structure_from_block(document.sole_block())
        structure.setup_entities()
    except Exception as error:
        raise StructureError(
            f"{source_label} 读不出来（{type(error).__name__}）：{error}"
        ) from error

    atoms: list[AtomRecord] = []
    residue_rows: list[ResidueRecord] = []
    residue_positions: dict[tuple[Any, ...], int] = {}
    residue_altlocs: list[list[str]] = []
    residue_atom_indices: list[list[int]] = []
    model_numbers: list[int] = []
    coord_flags = _pdb_coord_flags(text) if actual == "pdb" else []
    atom_position = 0

    for model_index, model in enumerate(structure, start=1):
        number = getattr(model, "num", model_index)
        try:
            model_number = int(number)
        except (TypeError, ValueError):
            model_number = model_index
        model_numbers.append(model_number)
        for chain in model:
            chain_name = str(chain.name)
            for residue in chain:
                seqid = residue.seqid
                res_number = int(seqid.num)
                icode = str(seqid.icode or "").strip()
                resname = str(residue.name or "").strip()
                label_seq = residue.label_seq
                try:
                    label_value = int(label_seq) if label_seq is not None else None
                except (TypeError, ValueError):
                    label_value = None
                entity_type = _entity_kind(residue.entity_type)
                hetero = str(residue.het_flag or "").strip().upper() == "H"
                key = (model_number, chain_name, res_number, icode, resname)
                position = residue_positions.get(key)
                if position is None:
                    position = len(residue_rows)
                    residue_positions[key] = position
                    residue_altlocs.append([])
                    residue_atom_indices.append([])
                    residue_rows.append(
                        ResidueRecord(
                            model=model_number,
                            chain=chain_name,
                            number=res_number,
                            icode=icode,
                            resname=resname,
                            label_seq=label_value,
                            hetero=hetero,
                            entity_type=entity_type,
                            altlocs=(),
                            atom_indices=(),
                        )
                    )
                altloc_list = residue_altlocs[position]
                atom_index_list = residue_atom_indices[position]
                for atom in residue:
                    coord: tuple[float, float, float] | None
                    try:
                        pos = atom.pos
                        x, y, z = float(pos.x), float(pos.y), float(pos.z)
                        coord = (
                            (x, y, z)
                            if all(math.isfinite(value) for value in (x, y, z))
                            else None
                        )
                    except Exception:
                        coord = None
                    if atom_position < len(coord_flags) and not coord_flags[atom_position]:
                        coord = None
                    atom_position += 1
                    altloc = _clean_altloc(atom.altloc)
                    if altloc and altloc not in altloc_list:
                        altloc_list.append(altloc)
                    element = str(
                        getattr(getattr(atom, "element", None), "name", "") or ""
                    ).strip()
                    index = len(atoms)
                    atom_index_list.append(index)
                    atoms.append(
                        AtomRecord(
                            index=index,
                            model=model_number,
                            chain=chain_name,
                            number=res_number,
                            icode=icode,
                            resname=resname,
                            name=str(atom.name or "").strip(),
                            altloc=altloc,
                            element=element,
                            hetero=hetero,
                            coord=coord,
                            label_seq=label_value,
                            entity_type=entity_type,
                        )
                    )

    if not atoms:
        raise StructureError(f"{source_label} 里没有 ATOM/HETATM 坐标记录")

    finalized_residues: list[ResidueRecord] = []
    for residue, altlocs, atom_indices in zip(
        residue_rows, residue_altlocs, residue_atom_indices
    ):
        finalized_residues.append(
            ResidueRecord(
                model=residue.model,
                chain=residue.chain,
                number=residue.number,
                icode=residue.icode,
                resname=residue.resname,
                label_seq=residue.label_seq,
                hetero=residue.hetero,
                entity_type=residue.entity_type,
                altlocs=tuple(altlocs),
                atom_indices=tuple(atom_indices),
            )
        )

    declared_lengths: list[tuple[str, int]] = []
    declared_sequences: list[tuple[str, str]] = []
    notes: list[str] = []
    if len(structure) > 0:
        seen_chains: set[str] = set()
        for chain in structure[0]:
            chain_name = str(chain.name)
            if chain_name in seen_chains:
                continue
            seen_chains.add(chain_name)
            found = False
            try:
                subchains = list(chain.subchains())
            except Exception:
                subchains = []
            for subchain in subchains:
                try:
                    entity = structure.get_entity_of(subchain)
                except Exception:
                    continue
                if entity is None or _entity_kind(entity.entity_type) != "polymer":
                    continue
                names = list(entity.full_sequence or ())
                if names:
                    try:
                        letters = gemmi.one_letter_code(names)
                    except Exception:
                        letters = ""
                    declared_lengths.append((chain_name, len(names)))
                    if letters:
                        declared_sequences.append((chain_name, str(letters)))
                found = True
                break
            if not found:
                notes.append(
                    f"链 {chain_name} 未提供实体/SEQRES 声明序列，缺失残基数未知"
                )
    if not declared_lengths and any(
        item.entity_type == "polymer" for item in finalized_residues
    ):
        notes.append("文件未声明 SEQRES/实体序列，缺失残基数未知")
    if coord_flags and atom_position != len(coord_flags):
        notes.append(
            f"原始坐标记录 {len(coord_flags)} 条与读取原子 {atom_position} 个未对齐，"
            "缺坐标只按读取值判断"
        )

    return StructureRecord(
        source=source_label,
        format=actual,
        models=len(model_numbers),
        model_numbers=tuple(model_numbers),
        atoms=tuple(atoms),
        residues=tuple(finalized_residues),
        declared_lengths=tuple(declared_lengths),
        declared_sequences=tuple(declared_sequences),
        notes=tuple(notes),
    )


def get_residues(
    document: StructureRecord,
    *,
    model: int | None = 1,
    chain: str | None = None,
    entity_type: str | None = None,
) -> tuple[ResidueRecord, ...]:
    """按模型、链和类别筛选残基，保持对象原始顺序。"""
    selected: list[ResidueRecord] = []
    for residue in document.residues:
        if model is not None and residue.model != model:
            continue
        if chain is not None and residue.chain != chain:
            continue
        if entity_type is not None and residue.entity_type != entity_type:
            continue
        selected.append(residue)
    return tuple(selected)


def get_ligands(
    document: StructureRecord, *, model: int = 1
) -> tuple[ResidueRecord, ...]:
    """非聚合物、非水的配体残基；未知类别也保留，不静默丢弃。"""
    return tuple(
        residue
        for residue in document.residues
        if residue.model == model
        and residue.entity_type not in {"polymer", "water"}
    )


def select_atoms(
    document: StructureRecord,
    *,
    model: int | None = 1,
    chain: str | None = None,
    residues: Iterable[Sequence[Any]] | None = None,
    atom_name: str | None = None,
    polymer: bool | None = None,
    hetero: bool | None = None,
    altloc: str | None = None,
) -> tuple[AtomRecord, ...]:
    """从读取结果中选择原子；返回顺序与原始对象索引一致。"""
    wanted_residues: set[tuple[str, str, str]] | None = None
    wanted_named: set[tuple[str, str, str, str]] | None = None
    if residues is not None:
        wanted_residues = set()
        wanted_named = set()
        for raw in residues:
            key = tuple(raw)
            if len(key) == 3:
                wanted_residues.add(
                    (str(key[0]), str(key[1]), str(key[2] or "").strip())
                )
            elif len(key) == 4:
                wanted_named.add(
                    (str(key[0]), str(key[1]), str(key[2] or "").strip(), str(key[3]))
                )
            else:
                raise StructureError(f"残基选择键应为 3 或 4 项，收到 {key!r}")
    wanted_atom = str(atom_name).strip().upper() if atom_name is not None else None
    wanted_altloc = _clean_altloc(altloc).upper() if altloc is not None else None
    selected: list[AtomRecord] = []
    for atom in document.atoms:
        if model is not None and atom.model != model:
            continue
        if chain is not None and atom.chain != chain:
            continue
        if polymer is not None and (atom.entity_type == "polymer") != bool(polymer):
            continue
        if hetero is not None and atom.hetero != bool(hetero):
            continue
        if wanted_atom is not None and atom.name.strip().upper() != wanted_atom:
            continue
        if wanted_altloc is not None and atom.altloc.upper() != wanted_altloc:
            continue
        if wanted_residues is not None:
            base = (atom.chain, str(atom.number), atom.icode)
            named = (*base, atom.resname)
            if base not in wanted_residues and named not in (wanted_named or set()):
                continue
        selected.append(atom)
    return tuple(selected)


def get_coordinates(atoms: Iterable[AtomRecord]) -> Any:
    """返回与输入顺序一致的 (N, 3) float64 坐标数组，单位埃。

    任一选中原子缺少有限坐标时抛 :class:`MissingCoordinateError`，不补零。
    """
    try:
        import numpy as np
    except Exception as error:
        raise DependencyUnavailable(
            f"坐标数组需要 numpy（已核验 1.26.4）：{type(error).__name__}：{error}"
        ) from error
    items = list(atoms)
    rows: list[tuple[float, float, float]] = []
    for position, atom in enumerate(items):
        coord = getattr(atom, "coord", None)
        if coord is None:
            raise MissingCoordinateError(
                f"第 {position} 个原子（{getattr(atom, 'chain', '?')}:"
                f"{getattr(atom, 'number', '?')} {getattr(atom, 'name', '?')}）没有坐标"
            )
        values = tuple(float(value) for value in coord)
        if len(values) != 3 or not all(math.isfinite(value) for value in values):
            raise MissingCoordinateError(f"第 {position} 个原子坐标无效：{coord!r}")
        rows.append((values[0], values[1], values[2]))
    if not rows:
        return np.empty((0, 3), dtype=float)
    return np.asarray(rows, dtype=float)


def get_sequences(document: StructureRecord, *, model: int = 1) -> dict[str, str]:
    """第一条模型上各聚合物链的一字母序列；链顺序按坐标文件出现顺序。"""
    gemmi = _gemmi()
    grouped: dict[str, list[str]] = {}
    for residue in document.residues:
        if residue.model != model or residue.entity_type != "polymer":
            continue
        if residue.resname:
            grouped.setdefault(residue.chain, []).append(residue.resname)
    result: dict[str, str] = {}
    for chain, names in grouped.items():
        try:
            letters = str(gemmi.one_letter_code(names) or "")
        except Exception as error:
            raise StructureError(
                f"链 {chain} 的残基名无法转一字母序列：{type(error).__name__}：{error}"
            ) from error
        if letters:
            result[chain] = letters
    return result


def get_missing_residues(
    document: StructureRecord, *, model: int = 1
) -> dict[str, dict[str, Any]]:
    """按链报告声明残基数与观测残基数。

    ``missing`` 仅在声明序列可核对时为整数；没有声明、或声明少于观测时返回
    ``None`` 并给出状态，绝不把“不知道”写成 0。
    """
    declared = dict(document.declared_lengths)
    observed: dict[str, int] = {}
    order: list[str] = []
    for residue in document.residues:
        if residue.model != model or residue.entity_type != "polymer":
            continue
        if residue.chain not in observed:
            observed[residue.chain] = 0
            order.append(residue.chain)
        observed[residue.chain] += 1
    for chain in declared:
        if chain not in observed and chain not in order:
            order.append(chain)
    result: dict[str, dict[str, Any]] = {}
    for chain in order:
        count = observed.get(chain, 0)
        if chain not in declared:
            result[chain] = {
                "declared": None,
                "observed": count,
                "missing": None,
                "status": "unknown",
                "source": "none",
            }
            continue
        declared_count = declared[chain]
        if declared_count < count:
            result[chain] = {
                "declared": declared_count,
                "observed": count,
                "missing": None,
                "status": "inconsistent",
                "source": "entity_sequence",
            }
            continue
        result[chain] = {
            "declared": declared_count,
            "observed": count,
            "missing": declared_count - count,
            "status": "counted",
            "source": "entity_sequence",
        }
    return result


__all__ = [
    "AtomRecord",
    "MissingCoordinateError",
    "ResidueRecord",
    "StructureError",
    "StructureRecord",
    "get_coordinates",
    "get_ligands",
    "get_missing_residues",
    "get_residues",
    "get_sequences",
    "read_structure",
    "select_atoms",
]
