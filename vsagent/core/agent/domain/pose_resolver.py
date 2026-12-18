"""位姿解析：把受体共晶配体、对接位姿与位姿对象解析成同一份结构。

实验共晶配体与计算对接位姿在后继比较里要按同一套字段使用：坐标、残基框架、
化学来源、原子映射与质量限制都从这里出。各工具各写一份解析，坐标顺序与
证据类别迟早会对不上，所以只保留这一个入口。

证据类别只由产物来源决定，不由调用方声明。实验结构、预测模型与来源不明
分开记，机制报告里再映射到 literature / experimental / computed / inference。
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from vsagent.core.agent.state.ledger import (
    SessionLedger,
    fingerprint_text,
)
from ..tools import ToolError
from . import pdbtext, products

__all__ = [
    "POSE_EVIDENCE_EXPERIMENTAL",
    "POSE_EVIDENCE_PREDICTION",
    "POSE_EVIDENCE_UNKNOWN",
    "PROFILE_ALGORITHM_VERSION",
    "PROFILE_FILE",
    "PROFILE_KIND",
    "PROFILE_SCHEMA_VERSION",
    "PoseRef",
    "ResolvedPose",
    "parse_pose_ref",
    "pose_profiles_dir",
    "resolve_pose",
    "structure_evidence_class",
    "write_pose_profile",
]

POSE_EVIDENCE_EXPERIMENTAL = "experimental_structure"
POSE_EVIDENCE_PREDICTION = "prediction"
POSE_EVIDENCE_UNKNOWN = "unknown"
_POSE_EVIDENCE = (
    POSE_EVIDENCE_EXPERIMENTAL,
    POSE_EVIDENCE_PREDICTION,
    POSE_EVIDENCE_UNKNOWN,
)

POSE_REF_FIELDS = {"source", "ligand_id", "molecule", "pose_index"}

PROFILE_FILE = "profile.json"
PROFILE_KIND = "pose_profile"
PROFILE_SCHEMA_VERSION = 1
PROFILE_ALGORITHM_VERSION = 1


@dataclass(frozen=True)
class PoseRef:
    """调用方指定的位姿来源。

    `source` 写成受体 handle、对接产物 handle 或工作区里的 pose 对象 ID。
    共晶配体用 `ligand_id` 选择，对接位姿用 `molecule` 与 `pose_index` 选择。
    """

    source: str = ""
    ligand_id: str | None = None
    molecule: str | None = None
    pose_index: int | None = None


@dataclass(frozen=True)
class ResolvedPose:
    """解析后的一个位姿，带受体坐标、配体坐标与化学信息。"""

    source_ref: str
    evidence_class: str
    receptor_handle: str
    receptor_text: str
    receptor_atoms: tuple[Any, ...]
    ligand_id: str
    pose_index: int | None
    ligand_atoms: tuple[Any, ...]
    ligand_mol: Any | None
    ligand_chem_source: str
    ligand_atom_map: dict[int, int] | None
    coordinate_frame: str
    residue_mapping: dict[tuple[str, str, str, str], tuple[str, str, str, str]] = field(
        default_factory=dict
    )
    provenance: dict[str, Any] = field(default_factory=dict)
    quality: dict[str, Any] = field(default_factory=dict)
    ligand_text: str = ""


def parse_pose_ref(raw: Any, *, label: str = "source") -> PoseRef:
    """把工具参数里的来源对象转成 `PoseRef`，并逐项指出不合法的字段。"""
    if not isinstance(raw, Mapping):
        raise ToolError(f"{label} 要写成对象，字段为 source / ligand_id / molecule / pose_index")
    extra = sorted(set(raw) - POSE_REF_FIELDS)
    if extra:
        raise ToolError(f"{label} 里有不认识的字段：{'、'.join(extra)}")
    source = str(raw.get("source") or "").strip()
    if not source:
        raise ToolError(f"{label}.source 不能为空：写受体、对接产物或 pose 对象的来源")
    ligand_raw = raw.get("ligand_id")
    ligand_id = str(ligand_raw).strip() if ligand_raw not in (None, "") else None
    molecule_raw = raw.get("molecule")
    molecule = str(molecule_raw).strip() if molecule_raw not in (None, "") else None
    pose_index = raw.get("pose_index")
    if pose_index is not None:
        if isinstance(pose_index, bool) or not isinstance(pose_index, int) or pose_index < 1:
            raise ToolError(f"{label}.pose_index 要从 1 开始的整数，收到 {pose_index!r}")
    return PoseRef(
        source=source,
        ligand_id=ligand_id,
        molecule=molecule,
        pose_index=pose_index,
    )


def _entry_of(value: Any, ledger: SessionLedger | None) -> Any | None:
    if value is None:
        return None
    if hasattr(value, "handle") and hasattr(value, "meta"):
        return value
    if ledger is None:
        return None
    try:
        return ledger.get(str(value))
    except Exception:
        return None


def _ancestors(entry: Any, ledger: SessionLedger | None) -> list[Any]:
    found: list[Any] = []
    seen: set[str] = set()
    if ledger is not None:
        try:
            for item in ledger.lineage(entry.handle):
                key = str(item.handle)
                if key not in seen:
                    seen.add(key)
                    found.append(item)
        except Exception:
            pass
    frontier = list(getattr(entry, "parents", ()) or ())
    while frontier:
        parent = frontier.pop(0)
        key = str(parent)
        if key in seen:
            continue
        seen.add(key)
        item = _entry_of(key, ledger)
        if item is not None:
            found.append(item)
            frontier.extend(list(getattr(item, "parents", ()) or ()))
    return found


def structure_evidence_class(entry: Any, ledger: SessionLedger | None = None) -> str:
    """沿来源与血缘判定结构产物的证据类别。

    原始结构：`source=pdb/rcsb` 是实验结构，`source=alphafold` 是预测模型，
    `source=local/file` 只有在 meta 写明实验来源时才按实验结构处理，其余为来源不明。
    准备后的受体继承原始受体类别；血缘断在中间时返回来源不明。对接产物一律是预测。
    """
    item = _entry_of(entry, ledger)
    if item is None:
        return POSE_EVIDENCE_UNKNOWN
    meta = dict(getattr(item, "meta", {}) or {})
    kind = str(meta.get("kind") or "")
    handle_kind = str(getattr(getattr(item, "handle", None), "kind", "") or "")
    if kind == "docking":
        return POSE_EVIDENCE_PREDICTION
    explicit = str(
        meta.get("structure_evidence_class")
        or meta.get("evidence_class")
        or ""
    ).strip().lower()
    if handle_kind != "receptor":
        if explicit in _POSE_EVIDENCE:
            return explicit
        return POSE_EVIDENCE_UNKNOWN
    stage = str(meta.get("stage") or "")
    if stage == "prepared":
        candidates: list[str] = []
        prepared_from = str(meta.get("prepared_from") or "").strip()
        if prepared_from:
            candidates.append(prepared_from)
        for parent in getattr(item, "parents", ()) or ():
            key = str(parent)
            if key not in candidates:
                candidates.append(key)
        for ancestor in _ancestors(item, ledger):
            key = str(ancestor.handle)
            if key not in candidates:
                candidates.append(key)
        for key in candidates:
            parent = _entry_of(key, ledger)
            if parent is None:
                continue
            if str(getattr(getattr(parent, "handle", None), "kind", "") or "") != "receptor":
                continue
            return structure_evidence_class(parent, ledger)
        return POSE_EVIDENCE_UNKNOWN
    source = str(meta.get("source") or "").strip().lower()
    if source in ("pdb", "rcsb"):
        return POSE_EVIDENCE_EXPERIMENTAL
    if source == "alphafold":
        return POSE_EVIDENCE_PREDICTION
    if explicit in _POSE_EVIDENCE:
        return explicit
    if meta.get("experimental_source") or meta.get("experimental_structure") is True:
        return POSE_EVIDENCE_EXPERIMENTAL
    return POSE_EVIDENCE_UNKNOWN


def _receptor_coordinate(entry: Any) -> Path | None:
    from . import export

    return export._receptor_coordinate(entry)


def _read_receptor(ledger: SessionLedger, handle: str) -> tuple[Any, str, tuple[Any, ...]]:
    try:
        entry = ledger.get(handle)
    except Exception as error:
        raise ToolError(str(error)) from error
    if str(getattr(entry.handle, "kind", "")) != "receptor":
        raise ToolError(f"{handle} 是 {entry.handle.kind}，不是受体")
    coordinate = _receptor_coordinate(entry)
    if coordinate is None or not coordinate.is_file():
        raise ToolError(f"{entry.handle} 找不到坐标文件（产物不完整或目录被移动？）")
    try:
        text = coordinate.read_text(encoding="utf-8")
    except OSError as error:
        raise ToolError(f"读受体坐标失败：{error}") from error
    try:
        document = pdbtext.parse(text)
    except pdbtext.PdbEditError as error:
        raise ToolError(f"受体坐标解析不了：{error}") from error
    return entry, text, document.atoms


def _identity_mapping(atoms: tuple[Any, ...]) -> dict[tuple[str, str, str, str], tuple[str, str, str, str]]:
    mapping: dict[tuple[str, str, str, str], tuple[str, str, str, str]] = {}
    for atom in atoms:
        if atom.is_hetero:
            continue
        key = (atom.chain, atom.number, atom.icode, atom.resname)
        mapping.setdefault(key, key)
    return mapping


def _has_hydrogens(atoms: tuple[Any, ...]) -> bool:
    for atom in atoms:
        element = (atom.element or "").strip().upper()
        if element in ("H", "D", "T"):
            return True
        if not element and (atom.name or "").strip().upper().startswith(("H", "D")):
            return True
    return False


def _quality(
    *,
    ligand_mol: Any | None,
    ligand_atom_map: dict[int, int] | None,
    ligand_atoms: tuple[Any, ...],
    ligand_text: str,
    chem_source: str,
    limitations: list[str],
) -> dict[str, Any]:
    available = ligand_mol is not None
    mapping_complete = bool(
        available
        and ligand_atom_map is not None
        and ligand_mol is not None
        and len(ligand_atom_map) == ligand_mol.GetNumAtoms()
    )
    notes = list(limitations)
    if not available and "chemistry_unavailable" not in notes:
        notes.append("chemistry_unavailable")
    return {
        "chemistry_available": available,
        "chemistry_source": chem_source,
        "atom_mapping": "complete" if mapping_complete else "unavailable",
        "hydrogens": "present" if _has_hydrogens(ligand_atoms) or _has_hydrogens(
            tuple(pdbtext.parse(ligand_text).atoms)
        ) else "absent",
        "limitations": notes,
    }


def _empty_mol_result(source: str, reason: str) -> tuple[None, str, None, str]:
    return None, source, None, reason


def _chemistry_from_pdb(
    ligand_text: str, ligand_atoms: tuple[Any, ...]
) -> tuple[Any | None, str, dict[int, int] | None, str, list[str]]:
    limitations: list[str] = []
    try:
        from rdkit import Chem
    except ModuleNotFoundError as error:
        return _empty_mol_result(
            "unavailable", f"本机没有 RDKit（{error}），配体化学信息不可用"
        ) + (limitations,)
    try:
        mol = Chem.MolFromPDBBlock(ligand_text, removeHs=False, sanitize=False)
    except Exception as error:
        return _empty_mol_result(
            "pdb", f"配体坐标读不出分子（{type(error).__name__}：{error}）"
        ) + (limitations,)
    if mol is None:
        return _empty_mol_result("pdb", "配体坐标读不出分子") + (limitations,)
    try:
        Chem.SanitizeMol(mol)
    except Exception:
        limitations.append("共晶配体键级或价态未能完整识别，芳香性与质子化可能不完整")
    try:
        mol = Chem.RemoveHs(mol, sanitize=False)
    except Exception:
        pass
    # RemoveHs(sanitize=False) 会丢掉环信息，药效特征工厂依赖它。
    Chem.FastFindRings(mol)
    if mol.GetNumAtoms() != len(ligand_atoms):
        return _empty_mol_result(
            "pdb",
            f"配体文件重原子数 {len(ligand_atoms)} 与读出的分子原子数 {mol.GetNumAtoms()} 不一致",
        ) + (limitations,)
    atom_map = {index: index for index in range(len(ligand_atoms))}
    return mol, "pdb", atom_map, "", limitations


def _chemistry_from_smiles(
    smiles: str,
    pose_text: str,
    ligand_atoms: tuple[Any, ...],
) -> tuple[Any | None, str, dict[int, int] | None, str, list[str]]:
    limitations: list[str] = []
    text = str(smiles or "").strip()
    if not text:
        return _empty_mol_result("unavailable", "manifest 里没有 smiles") + (limitations,)
    try:
        from rdkit import Chem
    except ModuleNotFoundError as error:
        return _empty_mol_result(
            "unavailable", f"本机没有 RDKit（{error}），配体化学信息不可用"
        ) + (limitations,)
    try:
        mol = Chem.MolFromSmiles(text)
        if mol is None:
            return _empty_mol_result("smiles", "smiles 解析失败") + (limitations,)
        try:
            mol = Chem.RemoveHs(mol)
        except Exception:
            pass
        pose_mol = Chem.MolFromPDBBlock(pose_text, removeHs=False, sanitize=False)
        if pose_mol is None:
            return _empty_mol_result("smiles", "位姿坐标读不出分子") + (limitations,)
        try:
            Chem.SanitizeMol(pose_mol)
        except Exception:
            pass
        try:
            pose_mol = Chem.RemoveHs(pose_mol, sanitize=False)
        except Exception:
            pass
        Chem.FastFindRings(pose_mol)
        if pose_mol.GetNumAtoms() != len(ligand_atoms):
            return _empty_mol_result(
                "smiles",
                f"位姿重原子数 {len(ligand_atoms)} 与读出的分子原子数 {pose_mol.GetNumAtoms()} 不一致",
            ) + (limitations,)
        from .pose_compare import topology

        matches = topology(pose_mol).GetSubstructMatches(
            topology(mol), uniquify=False, useChirality=False
        )
        if not matches:
            return _empty_mol_result("smiles", "smiles 与位姿原子的连接图对不上") + (
                limitations,
            )
        match = matches[0]
        atom_map = {index: int(match[index]) for index in range(len(match))}
        conformer = Chem.Conformer(mol.GetNumAtoms())
        for mol_index, atom_index in atom_map.items():
            atom = ligand_atoms[atom_index]
            conformer.SetAtomPosition(
                mol_index, (float(atom.x), float(atom.y), float(atom.z))
            )
        mol.RemoveAllConformers()
        mol.AddConformer(conformer, assignId=True)
        return mol, "smiles", atom_map, "", limitations
    except Exception as error:
        return _empty_mol_result(
            "smiles", f"化学信息构建失败（{type(error).__name__}：{error}）"
        ) + (limitations,)


def _resolved(
    *,
    source_ref: str,
    evidence_class: str,
    receptor_handle: str,
    receptor_text: str,
    receptor_atoms: tuple[Any, ...],
    ligand_id: str,
    pose_index: int | None,
    ligand_atoms: tuple[Any, ...],
    ligand_mol: Any | None,
    ligand_chem_source: str,
    ligand_atom_map: dict[int, int] | None,
    provenance: dict[str, Any],
    quality: dict[str, Any],
    ligand_text: str,
) -> ResolvedPose:
    return ResolvedPose(
        source_ref=source_ref,
        evidence_class=evidence_class,
        receptor_handle=receptor_handle,
        receptor_text=receptor_text,
        receptor_atoms=receptor_atoms,
        ligand_id=ligand_id,
        pose_index=pose_index,
        ligand_atoms=ligand_atoms,
        ligand_mol=ligand_mol,
        ligand_chem_source=ligand_chem_source,
        ligand_atom_map=ligand_atom_map,
        coordinate_frame=f"{receptor_handle}:{fingerprint_text(receptor_text)}",
        residue_mapping=_identity_mapping(receptor_atoms),
        provenance=provenance,
        quality=quality,
        ligand_text=ligand_text,
    )


def _selector_of(resname: str, chain: str, number: str, icode: str) -> str:
    base = f"{resname}:{chain}:{number}"
    return f"{base}:{icode}" if icode else base


def _matches_ligand_id(
    ligand_id: str, label: str, resname: str, chain: str, number: str, icode: str
) -> bool:
    selector = _selector_of(resname, chain, number, icode)
    if ligand_id in (label, resname, selector):
        return True
    if label and ligand_id == label:
        return True
    return False


def _resolve_receptor(
    ledger: SessionLedger,
    entry: Any,
    ref: PoseRef,
) -> ResolvedPose:
    if ref.molecule:
        raise ToolError("受体来源用 ligand_id 选择共晶配体，不要填 molecule")
    receptor_entry, receptor_text, receptor_atoms = _read_receptor(
        ledger, str(entry.handle)
    )
    evidence = structure_evidence_class(receptor_entry, ledger)
    meta = dict(getattr(entry, "meta", {}) or {})
    ligand_file = str(meta.get("ligand_file") or "").strip()
    ligand_label = str(meta.get("ligand_label") or "").strip()
    if ligand_file:
        base = Path(str(entry.path))
        ligand_path = base / ligand_file
        if not ligand_path.is_file():
            raise ToolError(
                f"{entry.handle} 记了配体文件 {ligand_file}，但产物里找不到它"
            )
        try:
            ligand_text = ligand_path.read_text(encoding="utf-8")
            document = pdbtext.parse(ligand_text)
        except OSError as error:
            raise ToolError(f"读共晶配体失败：{error}") from error
        atoms = document.atoms
        heavy = tuple(atom for atom in atoms if pdbtext.is_heavy(atom))
        if not heavy:
            raise ToolError(f"{ligand_path} 里没有重原子")
        first = heavy[0]
        resname = first.resname
        chain = first.chain
        number = first.number
        icode = first.icode
        label = ligand_label or _selector_of(resname, chain, number, icode)
        if ref.ligand_id and not _matches_ligand_id(
            ref.ligand_id, ligand_label, resname, chain, number, icode
        ):
            available = "、".join(
                item for item in (ligand_label, _selector_of(resname, chain, number, icode)) if item
            )
            raise ToolError(
                f"{entry.handle} 里没有配体 {ref.ligand_id!r}；可用：{available or '（未记标签）'}"
            )
        ligand_id = ligand_label or _selector_of(resname, chain, number, icode)
        pose_index = None
        provenance = {
            "source": "receptor",
            "receptor": str(entry.handle),
            "ligand_file": str(ligand_path),
            "ligand_label": ligand_label,
            "structure_source": str(meta.get("source") or ""),
        }
    else:
        try:
            document = pdbtext.parse(receptor_text)
        except pdbtext.PdbEditError as error:
            raise ToolError(f"受体坐标解析不了：{error}") from error
        groups = pdbtext.hetero_groups(document)
        selected = None
        if ref.ligand_id:
            parts = [part.strip() for part in ref.ligand_id.split(":")]
            if len(parts) > 4 or not parts[0]:
                raise ToolError(
                    "配体选择器写成 残基名、残基名:链 或 残基名:链:序号，例如 LIG:A:123"
                )
            resname = parts[0]
            chain = parts[1] if len(parts) >= 2 else ""
            number = parts[2] if len(parts) >= 3 else ""
            icode = parts[3] if len(parts) >= 4 else ""
            candidates = [group for group in groups if group.resname == resname]
            if chain:
                candidates = [group for group in candidates if group.key.chain == chain]
            if number:
                candidates = [group for group in candidates if group.key.number == number]
            if icode:
                candidates = [group for group in candidates if group.key.icode == icode]
            if not candidates:
                listed = "、".join(
                    _selector_of(g.resname, g.key.chain, g.key.number, g.key.icode)
                    for g in groups[:10]
                )
                raise ToolError(
                    f"{entry.handle} 里没有配体 {ref.ligand_id!r}；可用：{listed or '（没有非水杂原子残基）'}"
                )
            if len(candidates) > 1:
                listed = "、".join(
                    _selector_of(g.resname, g.key.chain, g.key.number, g.key.icode)
                    for g in candidates[:10]
                )
                raise ToolError(
                    f"{ref.ligand_id!r} 对应多组配体（{listed}），请补链与序号"
                )
            selected = candidates[0]
        else:
            if not groups:
                raise ToolError(f"{entry.handle} 的坐标里没有非水杂原子配体")
            if len(groups) > 1:
                listed = "、".join(
                    f"{_selector_of(g.resname, g.key.chain, g.key.number, g.key.icode)}"
                    f"（{g.size} 原子）"
                    for g in groups[:10]
                )
                raise ToolError(
                    f"{entry.handle} 里有 {len(groups)} 组非水杂原子残基，"
                    f"用 ligand_id 选择；候选：{listed}"
                )
            selected = groups[0]
        ligand_text = "".join(atom.line for atom in selected.atoms)
        heavy = tuple(atom for atom in selected.atoms if pdbtext.is_heavy(atom))
        if not heavy:
            raise ToolError(f"{selected.label} 里没有重原子")
        ligand_id = _selector_of(
            selected.resname, selected.key.chain, selected.key.number, selected.key.icode
        )
        pose_index = None
        provenance = {
            "source": "receptor",
            "receptor": str(entry.handle),
            "ligand_label": selected.label,
            "structure_source": str(meta.get("source") or ""),
        }
    mol, chem_source, atom_map, note, limitations = _chemistry_from_pdb(
        ligand_text, heavy
    )
    if note:
        limitations = [note, *limitations]
    quality = _quality(
        ligand_mol=mol,
        ligand_atom_map=atom_map,
        ligand_atoms=heavy,
        ligand_text=ligand_text,
        chem_source=chem_source,
        limitations=limitations,
    )
    if note:
        quality["chemistry_note"] = note
    return _resolved(
        source_ref=ref.source,
        evidence_class=evidence,
        receptor_handle=str(entry.handle),
        receptor_text=receptor_text,
        receptor_atoms=receptor_atoms,
        ligand_id=ligand_id,
        pose_index=pose_index,
        ligand_atoms=heavy,
        ligand_mol=mol,
        ligand_chem_source=chem_source,
        ligand_atom_map=atom_map,
        provenance=provenance,
        quality=quality,
        ligand_text=ligand_text,
    )


def _split_models(text: str) -> list[str]:
    from .analysis import _split_pdbqt_models

    return _split_pdbqt_models(text)


def _resolve_docking(
    ledger: SessionLedger,
    entry: Any,
    ref: PoseRef,
) -> ResolvedPose:
    if ref.ligand_id:
        raise ToolError("对接位姿用 molecule 指定分子，不要填 ligand_id")
    molecule = str(ref.molecule or "").strip()
    if not molecule:
        raise ToolError("缺少 molecule：对接产物要指定分子 id")
    base = Path(str(entry.path))
    manifest_path = base / "manifest.json"
    try:
        manifest = products.read_json(manifest_path)
    except OSError as error:
        raise ToolError(f"{entry.handle} 的产物读不出来（{manifest_path}）：{error}") from error
    except Exception as error:
        raise ToolError(f"{entry.handle} 的 manifest.json 不是合法 JSON：{error}") from error
    if not isinstance(manifest, dict):
        raise ToolError(f"{entry.handle} 的 manifest.json 不是一个对象")
    results = manifest.get("results") or []
    record = next(
        (item for item in results if str(item.get("id") or "") == molecule), None
    )
    if record is None:
        available = [str(item.get("id") or "") for item in results][:20]
        listing = "、".join(available) or "（这份产物里一条结果都没有）"
        raise ToolError(
            f"{entry.handle} 里没有 id 为 {molecule} 的分子。可用的 id：{listing}"
            + ("……" if len(results) > 20 else "")
        )
    pose_index = ref.pose_index if ref.pose_index is not None else 1
    if isinstance(pose_index, bool) or not isinstance(pose_index, int) or pose_index < 1:
        raise ToolError(f"pose_index 要从 1 开始的整数，收到 {pose_index!r}")
    pdbqt_relative = str(record.get("pose_pdbqt") or "").strip()
    pdb_relative = str(record.get("pose_pdb") or "").strip()
    pose_text = ""
    pose_file = ""
    if pdbqt_relative and (base / pdbqt_relative).is_file():
        try:
            full_text = (base / pdbqt_relative).read_text(encoding="utf-8")
        except OSError as error:
            raise ToolError(f"读位姿文件失败：{error}") from error
        blocks = _split_models(full_text)
        if pose_index > len(blocks):
            raise ToolError(
                f"pose_index={pose_index} 超出可用模式数 {len(blocks)}（这份位姿有 {len(blocks)} 个模式）"
            )
        pose_text = blocks[pose_index - 1]
        pose_file = pdbqt_relative
    elif pdb_relative and (base / pdb_relative).is_file():
        if pose_index > 1:
            raise ToolError(
                "这条结果只有 pose_pdb，只能看第 1 个模式（pose_index=1）；"
                "要多模式请用带 pose_pdbqt 的产物"
            )
        try:
            pose_text = (base / pdb_relative).read_text(encoding="utf-8")
        except OSError as error:
            raise ToolError(f"读位姿文件失败：{error}") from error
        pose_file = pdb_relative
    else:
        raise ToolError(
            f"{molecule} 这条没有可读的位姿文件（pose_pdbqt 与 pose_pdb 都没有或文件不在）"
        )
    try:
        ligand_document = pdbtext.parse(pose_text)
    except pdbtext.PdbEditError as error:
        raise ToolError(f"位姿坐标解析不了：{error}") from error
    ligand_atoms = tuple(
        atom for atom in ligand_document.atoms if pdbtext.is_heavy(atom)
    )
    if not ligand_atoms:
        raise ToolError(f"{molecule} 的位姿里没有重原子")
    receptor_handle = str((manifest.get("receptor") or {}).get("handle") or "")
    if not receptor_handle:
        raise ToolError(f"{entry.handle} 的产物里没有记受体 handle")
    receptor_entry, receptor_text, receptor_atoms = _read_receptor(
        ledger, receptor_handle
    )
    smiles = str(record.get("smiles") or "")
    mol, chem_source, atom_map, note, limitations = _chemistry_from_smiles(
        smiles, pose_text, ligand_atoms
    )
    if note:
        limitations = [note, *limitations]
    quality = _quality(
        ligand_mol=mol,
        ligand_atom_map=atom_map,
        ligand_atoms=ligand_atoms,
        ligand_text=pose_text,
        chem_source=chem_source,
        limitations=limitations,
    )
    if note:
        quality["chemistry_note"] = note
    box = manifest.get("box")
    if not isinstance(box, dict):
        receptor_block = manifest.get("receptor") or {}
        box = receptor_block.get("box") if isinstance(receptor_block, dict) else None
    provenance = {
        "source": "docking",
        "docking": str(entry.handle),
        "molecule": molecule,
        "pose_index": pose_index,
        "pose_file": pose_file,
        "receptor": receptor_handle,
        "smiles": smiles,
        "box": box if isinstance(box, dict) else None,
        "manifest": "manifest.json",
        "evidence_class": POSE_EVIDENCE_PREDICTION,
    }
    return _resolved(
        source_ref=ref.source,
        evidence_class=POSE_EVIDENCE_PREDICTION,
        receptor_handle=receptor_handle,
        receptor_text=receptor_text,
        receptor_atoms=receptor_atoms,
        ligand_id=molecule,
        pose_index=pose_index,
        ligand_atoms=ligand_atoms,
        ligand_mol=mol,
        ligand_chem_source=chem_source,
        ligand_atom_map=atom_map,
        provenance=provenance,
        quality=quality,
        ligand_text=pose_text,
    )


def _resolve_pose_object(
    ledger: SessionLedger,
    workspace: Any,
    ref: PoseRef,
) -> ResolvedPose:
    if workspace is None:
        raise ToolError(f"来源 {ref.source} 是 pose 对象，但这次调用没有科研工作区")
    obj = workspace.get(ref.source)
    if obj is None:
        raise ToolError(f"工作区里没有 {ref.source}")
    if str(getattr(obj, "kind", "")) != "pose":
        raise ToolError(f"{ref.source} 是 {getattr(obj, 'kind', '未知')} 对象，不是 pose")
    if str(getattr(obj, "status", "active")) != "active":
        raise ToolError(f"{ref.source} 已经停用，不能作为位姿来源")
    refs = [str(item).strip() for item in (getattr(obj, "refs", ()) or ())]
    docking_handle = ""
    receptor_handle = ""
    for item in refs:
        if "#" not in item:
            continue
        try:
            entry = ledger.get(item)
        except Exception:
            continue
        kind = str(getattr(entry.handle, "kind", ""))
        if kind == "artifact" and str((entry.meta or {}).get("kind") or "") == "docking":
            docking_handle = str(entry.handle)
        elif kind == "receptor":
            receptor_handle = str(entry.handle)
    if not docking_handle and not receptor_handle:
        raise ToolError(
            f"{ref.source} 的 refs 里没有可解析的受体或对接产物 handle（现有 refs：{refs}）"
        )
    if docking_handle:
        molecule = str(ref.molecule or "").strip()
        if not molecule:
            try:
                entry = ledger.get(docking_handle)
                manifest = products.read_json(Path(str(entry.path)) / "manifest.json")
                ids = {
                    str(item.get("id") or "")
                    for item in (manifest.get("results") or [])
                    if isinstance(item, dict)
                }
            except Exception:
                ids = set()
            matches = [item for item in refs if item in ids]
            if len(matches) == 1:
                molecule = matches[0]
        if not molecule:
            raise ToolError(
                f"{ref.source} 缺少分子 id：在 molecule 里写，或让 refs 带上对接结果 id"
            )
        nested = dataclasses.replace(ref, source=docking_handle, molecule=molecule)
        resolved = resolve_pose(ledger, workspace, nested)
        provenance = {**resolved.provenance, "pose_object": ref.source}
        return dataclasses.replace(
            resolved, source_ref=ref.source, provenance=provenance
        )
    nested = dataclasses.replace(ref, source=receptor_handle)
    resolved = resolve_pose(ledger, workspace, nested)
    provenance = {**resolved.provenance, "pose_object": ref.source}
    return dataclasses.replace(resolved, source_ref=ref.source, provenance=provenance)


def resolve_pose(
    ledger: SessionLedger,
    workspace: Any,
    ref: PoseRef,
) -> ResolvedPose:
    """解析一个位姿来源；失败时抛 `ToolError`，错误信息说明缺什么或有哪些候选。"""
    if not isinstance(ref, PoseRef):
        raise ToolError("resolve_pose 需要一个 PoseRef")
    source = str(ref.source or "").strip()
    if not source:
        raise ToolError("缺少来源 source：写 receptor#N、artifact#N 或 pose:对象 ID")
    if source.startswith("pose:"):
        return _resolve_pose_object(ledger, workspace, ref)
    if "#" not in source:
        raise ToolError("source 要写成 receptor#N、artifact#N 或 pose:对象 ID")
    try:
        entry = ledger.get(source)
    except Exception as error:
        raise ToolError(str(error)) from error
    kind = str(getattr(entry.handle, "kind", ""))
    if kind == "receptor":
        return _resolve_receptor(ledger, entry, ref)
    if kind == "artifact":
        product_kind = str((entry.meta or {}).get("kind") or "")
        if product_kind != "docking":
            raise ToolError(
                f"{entry.handle} 是 {product_kind or '未知类型'} 产物，不是对接产物；"
                "位姿来源只接受受体、对接产物或 pose 对象"
            )
        return _resolve_docking(ledger, entry, ref)
    raise ToolError(
        f"{entry.handle} 是 {kind}，位姿来源只接受受体、对接产物或 pose 对象"
    )


def pose_profiles_dir() -> Path:
    """位姿画像产物的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / "pose_profiles"


def write_pose_profile(
    ledger: SessionLedger,
    profile: Mapping[str, Any],
    *,
    source_handle: str,
    evidence_class: str = "",
    parents: Any = (),
    stem: str = "pose-profile",
    meta: Mapping[str, Any] | None = None,
    params: Mapping[str, Any] | None = None,
    summary: str = "",
) -> tuple[str, Path, bool]:
    """写出 `profile.json` 与 `params.json`，按内容寻址复用并登记 `pose_profile`。"""
    payload = dict(profile)
    payload.setdefault("kind", PROFILE_KIND)
    payload.setdefault("schema_version", PROFILE_SCHEMA_VERSION)
    payload.setdefault("algorithm_version", PROFILE_ALGORITHM_VERSION)
    effective_params = dict(params or {})
    effective_params.setdefault("source", source_handle)
    effective_params.setdefault("schema_version", payload["schema_version"])
    effective_params.setdefault("algorithm_version", payload["algorithm_version"])
    full_meta = {
        "stage": "profile",
        "tool": "pose",
        "source_handle": source_handle,
        "evidence_class": evidence_class,
        "schema_version": payload["schema_version"],
        "algorithm_version": payload["algorithm_version"],
        "quality": dict(payload.get("quality") or {}),
        **(meta or {}),
    }
    return products.write_artifact(
        ledger,
        pose_profiles_dir(),
        stem,
        effective_params,
        PROFILE_FILE,
        payload,
        kind=PROFILE_KIND,
        summary=summary or f"位姿画像 · {source_handle}",
        parents=parents,
        meta=full_meta,
    )
