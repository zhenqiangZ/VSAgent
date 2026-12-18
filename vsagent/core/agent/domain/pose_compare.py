"""构象比较计算内核：确定性指标，不读写登记表，不生成结论性文字。

输入是两个已解析的位姿（`pose_resolver.ResolvedPose`），输出是可比性判断、
空间重叠、原子映射、相互作用相似度、药效特征匹配、质量检查与占据变化。
所有依赖坐标的指标都在蛋白坐标系下计算，绝不把两个配体单独叠合来降低 RMSD。
"""

from __future__ import annotations

import dataclasses
import math
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..tools import ToolError
from . import pdbtext, products

__all__ = [
    "ALGORITHM_VERSION",
    "BATCH_FILE",
    "BATCH_KIND",
    "COMPARISON_FILE",
    "COMPARISON_KIND",
    "DEFAULT_GRID_SPACING",
    "DEFAULT_PHARMACOPHORE_TOLERANCE",
    "MAX_RENDER_ITEMS",
    "MAX_VOXELS",
    "MCS_MIN_ATOMS",
    "MCS_MIN_COVERAGE",
    "METRICS",
    "SCHEMA_VERSION",
    "VDW_RADII",
    "assess_comparability",
    "atom_mapping",
    "bounded_lines",
    "compare",
    "interaction_similarity",
    "occupancy_changes",
    "pharmacophore_matches",
    "pose_comparisons_dir",
    "quality",
    "shape_overlap",
    "symmetric_in_place_rmsd",
    "topology",
    "write_comparison",
]

SCHEMA_VERSION = 1
ALGORITHM_VERSION = 1
COMPARISON_FILE = "comparison.json"
COMPARISON_KIND = "pose_comparison"
BATCH_FILE = "batch.json"
BATCH_KIND = "pose_comparison_batch"

DEFAULT_GRID_SPACING = 0.5
MAX_VOXELS = 8_000_000
DEFAULT_PHARMACOPHORE_TOLERANCE = 1.5
MCS_MIN_ATOMS = 6
MCS_MIN_COVERAGE = 0.5
METRICS = ("shape", "mapping", "interaction", "pharmacophore", "quality")
MAX_RENDER_ITEMS = 10

VDW_RADII: dict[str, float] = {
    "H": 1.2,
    "B": 1.92,
    "C": 1.7,
    "N": 1.55,
    "O": 1.52,
    "F": 1.47,
    "SI": 2.1,
    "P": 1.8,
    "S": 1.8,
    "CL": 1.75,
    "SE": 1.9,
    "BR": 1.85,
    "I": 1.98,
    "NA": 2.27,
    "MG": 1.73,
    "K": 2.75,
    "CA": 2.31,
    "MN": 1.73,
    "FE": 1.8,
    "CO": 1.7,
    "NI": 1.63,
    "CU": 1.4,
    "ZN": 1.39,
}
DEFAULT_VDW = 1.7
METAL_ELEMENTS = frozenset(
    {"NA", "K", "MG", "CA", "MN", "FE", "CO", "NI", "CU", "ZN", "CD", "HG"}
)
_PLIP_KINDS = (
    "saltbridge",
    "pistacking",
    "pication",
    "hydrophobic",
    "halogen",
    "waterbridge",
    "metal",
)
_SAME_PROTEIN_EXACT = 0.999999


def _cached(
    cache: dict[str, Any] | None, key: Any, compute: Callable[[], Any]
) -> Any:
    """同一批比较里复用参考侧结果；没有缓存时直接计算。"""
    if cache is None:
        return compute()
    if key in cache:
        return cache[key]
    value = compute()
    cache[key] = value
    return value


def topology(mol: Any) -> Any:
    """把分子压成只有元素与连接关系的图，键级一律当单键。"""
    from rdkit import Chem

    copy = Chem.RWMol(mol)
    for bond in copy.GetBonds():
        bond.SetBondType(Chem.BondType.SINGLE)
        bond.SetIsAromatic(False)
    for atom in copy.GetAtoms():
        atom.SetIsAromatic(False)
        atom.SetNoImplicit(True)
    return copy.GetMol()


def symmetric_in_place_rmsd(reference_mol: Any, probe_mol: Any) -> tuple[float | None, str]:
    """同一分子的原地 RMSD：按拓扑配对并取对称等价映射里的最小值。

    不做刚体叠合，因此整体平移会如实反映为 RMSD。
    """
    if reference_mol is None or probe_mol is None:
        return None, "化学信息不可用"
    if reference_mol.GetNumAtoms() != probe_mol.GetNumAtoms():
        return None, (
            f"原子数不同（参考 {reference_mol.GetNumAtoms()}、"
            f"候选 {probe_mol.GetNumAtoms()}），不是同一个分子"
        )
    reference_topology = topology(reference_mol)
    probe_topology = topology(probe_mol)
    matches = probe_topology.GetSubstructMatches(
        reference_topology, uniquify=False, useChirality=False
    )
    if not matches:
        return None, "连接图对不上（不是同一个分子，或 PDB 的连接丢了）"
    reference_conf = reference_mol.GetConformer()
    probe_conf = probe_mol.GetConformer()
    best: float | None = None
    for match in matches:
        total = 0.0
        for reference_index, probe_index in enumerate(match):
            left = probe_conf.GetAtomPosition(int(probe_index))
            right = reference_conf.GetAtomPosition(int(reference_index))
            total += (
                (left.x - right.x) ** 2
                + (left.y - right.y) ** 2
                + (left.z - right.z) ** 2
            )
        value = math.sqrt(total / len(match))
        if best is None or value < best:
            best = value
    if best is None or not math.isfinite(best):
        return None, "算出来的 RMSD 不是有限数"
    return float(best), ""


def _residue_key_of_atom(atom: Any) -> tuple[str, str, str, str]:
    return (atom.chain, atom.number, atom.icode, atom.resname)


def _residue_label(key: tuple[str, str, str, str]) -> str:
    chain, number, icode, resname = key
    return f"{chain or '·'}:{number}{icode}:{resname}"


def _key_dict(key: tuple[str, str, str, str]) -> dict[str, str]:
    return {
        "chain": key[0],
        "residue_number": key[1],
        "insertion_code": key[2],
        "resname": key[3],
        "label": _residue_label(key),
    }


def _normalize_pocket_residues(
    pocket_residues: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in pocket_residues or ():
        if not isinstance(item, Mapping):
            continue
        chain = str(item.get("chain") or "")
        number = str(item.get("resseq", item.get("number", "")) or "")
        icode = str(item.get("icode") or "")
        resname = str(item.get("resname") or "")
        if not chain and not number:
            continue
        out.append(
            {
                "chain": chain,
                "resseq": number,
                "icode": icode,
                "resname": resname,
            }
        )
    return out


def _residue_keys(pose: Any) -> set[tuple[str, str, str, str]]:
    keys: set[tuple[str, str, str, str]] = set()
    for atom in getattr(pose, "receptor_atoms", ()) or ():
        if atom.is_hetero:
            continue
        keys.add(_residue_key_of_atom(atom))
    return keys


def _pocket_keys(pocket_residues: Sequence[Mapping[str, Any]] | None) -> set[tuple[str, str, str, str]]:
    keys: set[tuple[str, str, str, str]] = set()
    for item in _normalize_pocket_residues(pocket_residues):
        keys.add((item["chain"], item["resseq"], item["icode"], item["resname"]))
    return keys


def _comparability(
    reference: Any,
    candidate: Any,
    *,
    alignment: str,
    pocket_residues: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, Any], Any | None, Any | None, dict[tuple[str, str, str, str], tuple[str, str, str, str]]]:
    from . import align

    normalized_pocket = _normalize_pocket_residues(pocket_residues)
    base: dict[str, Any] = {
        "comparable": False,
        "mode": "unavailable",
        "reasons": [],
        "identity": None,
        "coverage": None,
        "pocket_overlap": None,
        "transform": None,
        "limited": False,
    }
    mapping: dict[tuple[str, str, str, str], tuple[str, str, str, str]] = {}
    if reference.coordinate_frame == candidate.coordinate_frame:
        mapping = dict(reference.residue_mapping or {})
        if not mapping:
            mapping = {key: key for key in _residue_keys(reference)}
        base.update(
            {
                "comparable": True,
                "mode": "direct",
                "identity": 1.0,
                "coverage": 1.0,
            }
        )
        if normalized_pocket:
            pocket_keys = _pocket_keys(normalized_pocket)
            mapped = len(pocket_keys & _residue_keys(reference))
            base["pocket_overlap"] = {
                "provided": len(normalized_pocket),
                "mapped": mapped,
                "fraction": round(mapped / len(normalized_pocket), 4)
                if normalized_pocket
                else None,
            }
        return base, None, None, mapping

    try:
        reference_seqs = align.sequences(reference.receptor_text)
        candidate_seqs = align.sequences(candidate.receptor_text)
    except ToolError as error:
        base["reasons"].append(str(error))
        return base, None, None, mapping
    if not reference_seqs or not candidate_seqs:
        base["reasons"].append("有一侧受体坐标里读不出聚合物链")
        return base, None, None, mapping
    pair = align.best_pair(reference_seqs, candidate_seqs)
    if pair is None:
        base["reasons"].append("两侧聚合物链无法配对")
        return base, None, None, mapping
    fixed_chain, moving_chain, identity_value, coverage = pair
    base["identity"] = round(float(identity_value), 4)
    base["coverage"] = round(float(coverage), 4)
    if not align.same_protein(identity_value, coverage):
        base["mode"] = "different_protein"
        base["reasons"].append(
            f"链序列同一性 {identity_value:.3f}、覆盖 {coverage:.2f}，不是同一个蛋白"
        )
        return base, None, None, mapping

    mapping = align.residue_correspondence(
        reference.receptor_text,
        candidate.receptor_text,
        fixed_chain,
        moving_chain,
    )
    if normalized_pocket:
        pocket_keys = _pocket_keys(normalized_pocket)
        mapped = sum(1 for key in pocket_keys if key in mapping)
        base["pocket_overlap"] = {
            "provided": len(normalized_pocket),
            "mapped": mapped,
            "fraction": round(mapped / len(normalized_pocket), 4)
            if normalized_pocket
            else None,
        }

    if alignment not in ("auto", "chain", "pocket"):
        raise ToolError(f"alignment 只认 auto / chain / pocket，收到 {alignment!r}")

    chosen_mode = alignment
    superposition: dict[str, Any] | None = None
    if alignment in ("auto", "pocket"):
        if normalized_pocket:
            pocket_result = align.pocket_superposition(
                reference.receptor_text,
                candidate.receptor_text,
                fixed_chain,
                moving_chain,
                normalized_pocket,
            )
            if pocket_result["ok"]:
                superposition = pocket_result
                chosen_mode = "pocket"
            elif alignment == "pocket":
                base["mode"] = "pocket"
                base["reasons"].append(str(pocket_result["reason"]))
                return base, None, None, mapping
            else:
                base["reasons"].append(
                    f"局部口袋叠合不可用（{pocket_result['reason']}），改用整链叠合"
                )
                chosen_mode = "chain"
        elif alignment == "pocket":
            base["mode"] = "pocket"
            base["reasons"].append("指定了 pocket 叠合，但没有给口袋残基")
            return base, None, None, mapping
        else:
            chosen_mode = "chain"

    if superposition is None:
        superposition = align.chain_superposition(
            reference.receptor_text,
            candidate.receptor_text,
            fixed_chain,
            moving_chain,
        )
        if not superposition["ok"]:
            base["mode"] = "chain"
            base["reasons"].append(str(superposition["reason"]))
            return base, None, None, mapping
        chosen_mode = "chain"

    is_homolog = (
        identity_value < _SAME_PROTEIN_EXACT or coverage < _SAME_PROTEIN_EXACT
    )
    if alignment == "auto" and chosen_mode == "chain" and is_homolog:
        chosen_mode = "limited"
        base["limited"] = True
        base["reasons"].append("同源蛋白的口袋对应不足，整链叠合结果仅作有限参考")
    matrix = superposition["matrix"]
    offset = superposition["offset"]
    base.update(
        {
            "comparable": True,
            "mode": chosen_mode,
            "transform": {
                "mode": chosen_mode,
                "matrix": [[float(value) for value in row] for row in matrix],
                "offset": [float(value) for value in offset],
                "rmsd": round(float(superposition["rmsd"]), 4),
                "paired": int(superposition["paired"]),
                "fixed_chain": fixed_chain,
                "moving_chain": moving_chain,
            },
        }
    )
    return base, matrix, offset, mapping


def assess_comparability(
    reference: Any,
    candidate: Any,
    *,
    alignment: str = "auto",
    pocket_residues: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """判断两个位姿是否可比，并给出把候选搬进参考坐标系所需的变换。"""
    result, _matrix, _offset, _mapping = _comparability(
        reference,
        candidate,
        alignment=alignment,
        pocket_residues=pocket_residues,
    )
    return result


def _move_pose(pose: Any, matrix: Any, offset: Any) -> Any:
    from . import align

    moved_atoms = align.transform_atoms(pose.ligand_atoms, matrix, offset)
    moved_mol = pose.ligand_mol
    if moved_mol is not None and pose.ligand_atom_map is not None:
        try:
            from rdkit import Chem

            copy = Chem.Mol(moved_mol)
            conformer = copy.GetConformer()
            for mol_index, atom_index in pose.ligand_atom_map.items():
                if 0 <= int(mol_index) < copy.GetNumAtoms() and 0 <= int(atom_index) < len(moved_atoms):
                    atom = moved_atoms[int(atom_index)]
                    conformer.SetAtomPosition(
                        int(mol_index),
                        (float(atom.x), float(atom.y), float(atom.z)),
                    )
            moved_mol = copy
        except Exception:
            moved_mol = moved_mol
    return dataclasses.replace(
        pose,
        ligand_atoms=moved_atoms,
        ligand_mol=moved_mol,
        ligand_text="".join(atom.line for atom in moved_atoms),
    )


def _voxel_masks(
    reference: Any,
    candidate: Any,
    *,
    spacing: float,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    import numpy as np

    def collect(pose: Any) -> tuple[list[tuple[float, float, float]], list[float]]:
        coords: list[tuple[float, float, float]] = []
        radii: list[float] = []
        for atom in pose.ligand_atoms:
            if not pdbtext.is_heavy(atom):
                continue
            coords.append(atom.coord)
            element = pdbtext.element_of(atom).upper()
            radii.append(float(VDW_RADII.get(element, DEFAULT_VDW)))
        return coords, radii

    reference_coords, reference_radii = _cached(
        cache, ("voxel_reference", id(reference)), lambda: collect(reference)
    )
    candidate_coords, candidate_radii = collect(candidate)
    if not reference_coords or not candidate_coords:
        return {
            "available": False,
            "reason": "有一侧配体没有重原子坐标",
            "masks": None,
            "parameters": {},
        }
    requested = float(spacing)
    if requested <= 0:
        raise ToolError(f"网格间距要大于 0，收到 {spacing!r}")
    all_coords = reference_coords + candidate_coords
    all_radii = reference_radii + candidate_radii
    minimum = [min(coord[axis] - radius for coord, radius in zip(all_coords, all_radii)) for axis in range(3)]
    maximum = [max(coord[axis] + radius for coord, radius in zip(all_coords, all_radii)) for axis in range(3)]
    actual = requested
    while True:
        shape = tuple(
            max(1, int(math.ceil((maximum[axis] - minimum[axis]) / actual)))
            for axis in range(3)
        )
        if shape[0] * shape[1] * shape[2] <= MAX_VOXELS:
            break
        actual *= 1.25
    coarsened = actual > requested

    def build(coords: list[tuple[float, float, float]], radii: list[float]) -> Any:
        mask = np.zeros(shape, dtype=bool)
        for (cx, cy, cz), radius in zip(coords, radii):
            ix0 = max(0, int(math.floor((cx - radius - minimum[0]) / actual)))
            ix1 = min(shape[0], int(math.ceil((cx + radius - minimum[0]) / actual)) + 1)
            iy0 = max(0, int(math.floor((cy - radius - minimum[1]) / actual)))
            iy1 = min(shape[1], int(math.ceil((cy + radius - minimum[1]) / actual)) + 1)
            iz0 = max(0, int(math.floor((cz - radius - minimum[2]) / actual)))
            iz1 = min(shape[2], int(math.ceil((cz + radius - minimum[2]) / actual)) + 1)
            if ix0 >= ix1 or iy0 >= iy1 or iz0 >= iz1:
                continue
            xs = minimum[0] + (np.arange(ix0, ix1) + 0.5) * actual
            ys = minimum[1] + (np.arange(iy0, iy1) + 0.5) * actual
            zs = minimum[2] + (np.arange(iz0, iz1) + 0.5) * actual
            dx = xs - cx
            dy = ys - cy
            dz = zs - cz
            dist2 = dx[:, None, None] ** 2 + dy[None, :, None] ** 2 + dz[None, None, :] ** 2
            mask[ix0:ix1, iy0:iy1, iz0:iz1] |= dist2 <= radius * radius
        return mask

    reference_mask = build(reference_coords, reference_radii)
    candidate_mask = build(candidate_coords, candidate_radii)
    return {
        "available": True,
        "reason": "",
        "reference_mask": reference_mask,
        "candidate_mask": candidate_mask,
        "parameters": {
            "requested_spacing": requested,
            "spacing": round(actual, 4),
            "auto_coarsened": bool(coarsened),
            "include_hydrogens": False,
            "vdw_radii": dict(VDW_RADII),
            "default_vdw_radius": DEFAULT_VDW,
            "max_voxels": MAX_VOXELS,
            "grid_shape": [int(value) for value in shape],
            "bounds_min": [round(float(value), 4) for value in minimum],
            "bounds_max": [round(float(value), 4) for value in maximum],
        },
        "grid_origin": minimum,
        "grid_spacing": actual,
        "grid_shape": shape,
    }


def shape_overlap(
    reference: Any,
    candidate: Any,
    *,
    spacing: float = DEFAULT_GRID_SPACING,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """网格体积重叠：Jaccard、Dice 与两侧覆盖率。"""
    voxels = _voxel_masks(reference, candidate, spacing=spacing, cache=cache)
    if not voxels["available"]:
        return {
            "available": False,
            "reason": voxels["reason"],
            "parameters": voxels.get("parameters") or {},
        }
    reference_mask = voxels["reference_mask"]
    candidate_mask = voxels["candidate_mask"]
    reference_count = int(reference_mask.sum())
    candidate_count = int(candidate_mask.sum())
    intersection = int((reference_mask & candidate_mask).sum())
    union = int((reference_mask | candidate_mask).sum())
    jaccard = intersection / union if union else 1.0
    dice = (
        2.0 * intersection / (reference_count + candidate_count)
        if reference_count + candidate_count
        else 1.0
    )
    return {
        "available": True,
        "reason": "",
        "jaccard": round(float(jaccard), 4),
        "dice": round(float(dice), 4),
        "coverage_ref": round(
            intersection / reference_count if reference_count else 1.0, 4
        ),
        "coverage_cand": round(
            intersection / candidate_count if candidate_count else 1.0, 4
        ),
        "ref_voxels": reference_count,
        "cand_voxels": candidate_count,
        "intersection_voxels": intersection,
        "union_voxels": union,
        "parameters": voxels["parameters"],
    }


def _mcs_mapping(reference_mol: Any, candidate_mol: Any) -> dict[str, Any]:
    from rdkit import Chem
    from rdkit.Chem import rdFMCS

    result = rdFMCS.FindMCS(
        [reference_mol, candidate_mol],
        ringMatchesRingOnly=True,
        completeRingsOnly=True,
        atomCompare=rdFMCS.AtomCompare.CompareElements,
        bondCompare=rdFMCS.BondCompare.CompareOrder,
    )
    if result.numAtoms == 0 or not result.smartsString:
        return {
            "available": False,
            "method": "mcs",
            "reason": "different_scaffold",
            "rmsd": None,
            "matched_atoms": 0,
            "coverage_ref": 0.0,
            "coverage_cand": 0.0,
        }
    query = Chem.MolFromSmarts(result.smartsString)
    if query is None:
        return {
            "available": False,
            "method": "mcs",
            "reason": "different_scaffold",
            "rmsd": None,
            "matched_atoms": int(result.numAtoms),
            "coverage_ref": 0.0,
            "coverage_cand": 0.0,
        }
    reference_matches = reference_mol.GetSubstructMatches(
        query, uniquify=False, useChirality=False
    )
    candidate_matches = candidate_mol.GetSubstructMatches(
        query, uniquify=False, useChirality=False
    )
    coverage_ref = (
        float(result.numAtoms) / reference_mol.GetNumAtoms()
        if reference_mol.GetNumAtoms()
        else 0.0
    )
    coverage_cand = (
        float(result.numAtoms) / candidate_mol.GetNumAtoms()
        if candidate_mol.GetNumAtoms()
        else 0.0
    )
    base = {
        "method": "mcs",
        "matched_atoms": int(result.numAtoms),
        "coverage_ref": round(coverage_ref, 4),
        "coverage_cand": round(coverage_cand, 4),
    }
    if (
        result.numAtoms < MCS_MIN_ATOMS
        or coverage_ref < MCS_MIN_COVERAGE
        or coverage_cand < MCS_MIN_COVERAGE
    ):
        return {
            **base,
            "available": False,
            "reason": "no_reliable_mapping",
            "rmsd": None,
        }
    if not reference_matches or not candidate_matches:
        return {
            **base,
            "available": False,
            "reason": "no_reliable_mapping",
            "rmsd": None,
        }
    reference_conf = reference_mol.GetConformer()
    candidate_conf = candidate_mol.GetConformer()
    best: float | None = None
    for reference_match in reference_matches[:32]:
        for candidate_match in candidate_matches[:32]:
            total = 0.0
            for reference_index, candidate_index in zip(
                reference_match, candidate_match
            ):
                left = reference_conf.GetAtomPosition(int(reference_index))
                right = candidate_conf.GetAtomPosition(int(candidate_index))
                total += (
                    (left.x - right.x) ** 2
                    + (left.y - right.y) ** 2
                    + (left.z - right.z) ** 2
                )
            value = math.sqrt(total / len(reference_match))
            if best is None or value < best:
                best = value
    if best is None or not math.isfinite(best):
        return {
            **base,
            "available": False,
            "reason": "no_reliable_mapping",
            "rmsd": None,
        }
    return {
        **base,
        "available": True,
        "reason": "",
        "rmsd": round(float(best), 4),
    }


def atom_mapping(reference: Any, candidate: Any) -> dict[str, Any]:
    """原子映射：同一分子取对称等价最小 RMSD，相似骨架取 MCS 原地 RMSD。"""
    if reference.ligand_mol is None or candidate.ligand_mol is None:
        return {
            "available": False,
            "method": "unavailable",
            "reason": "chemistry_unavailable",
            "rmsd": None,
            "matched_atoms": 0,
            "coverage_ref": None,
            "coverage_cand": None,
        }
    if reference.ligand_mol.GetNumAtoms() == candidate.ligand_mol.GetNumAtoms():
        value, reason = symmetric_in_place_rmsd(
            reference.ligand_mol, candidate.ligand_mol
        )
        if value is not None:
            return {
                "available": True,
                "method": "same_molecule",
                "reason": "",
                "rmsd": round(float(value), 4),
                "matched_atoms": int(reference.ligand_mol.GetNumAtoms()),
                "coverage_ref": 1.0,
                "coverage_cand": 1.0,
            }
        if "原子数不同" in reason:
            pass
    return _mcs_mapping(reference.ligand_mol, candidate.ligand_mol)


def _interaction_key(item: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    a = item.get("a") or {}
    chain = str(a.get("auth_asym_id") or "").strip()
    number = str(a.get("auth_seq_id") or "").strip()
    icode = str(a.get("pdbx_PDB_ins_code") or "").strip()
    resname = str(a.get("auth_comp_id") or item.get("resname") or "").strip()
    if not number or not resname:
        label = str(item.get("residue") or "").strip()
        parts = label.split(":")
        if len(parts) >= 3:
            chain = "" if parts[0] == "·" else parts[0]
            raw = parts[1]
            resname = parts[2]
            number = raw
        else:
            return None
    return (chain, number, icode, resname)


def _interaction_features(
    pose: Any,
    *,
    inverse_mapping: Mapping[tuple[str, str, str, str], tuple[str, str, str, str]],
    cutoff: float,
) -> dict[str, Any]:
    from . import interactions

    pose_text = pose.ligand_text or "".join(atom.line for atom in pose.ligand_atoms)
    result = interactions.compute(
        pose.receptor_text,
        pose_text,
        cutoff=cutoff,
        want_hbond=True,
        want_plip=True,
    )
    features: set[tuple[tuple[str, str, str, str], str, str]] = set()
    role_missing = False
    unmapped: set[tuple[str, str, str, str]] = set()
    for item in result.interactions:
        key = _interaction_key(item)
        if key is None:
            continue
        mapped = inverse_mapping.get(key)
        if mapped is None:
            mapped = key
            if inverse_mapping:
                unmapped.add(key)
        kind = str(item.get("kind") or "").strip()
        if not kind:
            continue
        detail = str(item.get("detail") or "").strip()
        role = ""
        if kind == "hbond":
            if detail in ("配体供体", "蛋白供体"):
                role = detail
            else:
                role_missing = True
        features.add((mapped, kind, role))
    return {
        "features": features,
        "plip_ok": bool(result.plip_ok),
        "plip_reason": str(result.plip_reason or ""),
        "role_missing": role_missing,
        "unmapped": sorted(unmapped),
    }


def _feature_dict(
    feature: tuple[tuple[str, str, str, str], str, str],
) -> dict[str, Any]:
    key, kind, role = feature
    return {
        "residue": _residue_label(key),
        "residue_key": _key_dict(key),
        "kind": kind,
        "role": role,
    }


def _feature_sort_key(
    feature: tuple[tuple[str, str, str, str], str, str],
) -> tuple[str, str, str]:
    return (_residue_label(feature[0]), feature[1], feature[2])


def interaction_similarity(
    reference: Any,
    candidate: Any,
    *,
    residue_mapping: Mapping[
        tuple[str, str, str, str], tuple[str, str, str, str]
    ] | None = None,
    cutoff: float = 4.0,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """相互作用指纹相似度；某一侧 PLIP 失败时只比较两侧都能算的类型。"""
    inverse: dict[tuple[str, str, str, str], tuple[str, str, str, str]] = {}
    if residue_mapping:
        inverse = {moving: fixed for fixed, moving in residue_mapping.items()}
    reference_info = _cached(
        cache,
        ("interaction_reference", id(reference), float(cutoff)),
        lambda: _interaction_features(reference, inverse_mapping={}, cutoff=cutoff),
    )
    candidate_info = _interaction_features(
        candidate, inverse_mapping=inverse, cutoff=cutoff
    )
    reference_features = set(reference_info["features"])
    candidate_features = set(candidate_info["features"])
    limitations: list[str] = []
    partial = not (reference_info["plip_ok"] and candidate_info["plip_ok"])
    affected_types: list[str] = []
    if partial:
        affected_types = list(_PLIP_KINDS)
        reference_features = {
            feature for feature in reference_features if feature[1] == "hbond"
        }
        candidate_features = {
            feature for feature in candidate_features if feature[1] == "hbond"
        }
        reasons = []
        if not reference_info["plip_ok"] and reference_info["plip_reason"]:
            reasons.append(f"参考侧 PLIP：{reference_info['plip_reason']}")
        if not candidate_info["plip_ok"] and candidate_info["plip_reason"]:
            reasons.append(f"候选侧 PLIP：{candidate_info['plip_reason']}")
        limitations.append(
            "PLIP 未算成，只对两侧都能算的氢键几何求指标（partial）："
            + "；".join(reasons)
        )
    if reference_info["role_missing"] or candidate_info["role_missing"]:
        limitations.append("部分氢键取不到供受体方向，只用作用类型参与比较")
    if reference_info["unmapped"] or candidate_info["unmapped"]:
        limitations.append(
            "有候选残基没有映射到参考编号："
            + "、".join(
                _residue_label(key)
                for key in (reference_info["unmapped"] + candidate_info["unmapped"])[:5]
            )
        )

    intersection = reference_features & candidate_features
    union = reference_features | candidate_features
    jaccard = len(intersection) / len(union) if union else 1.0

    def coverage(hit: int, total: int) -> float:
        return 1.0 if total == 0 else hit / total

    reference_by_residue: dict[tuple[str, str, str, str], set[Any]] = defaultdict(set)
    candidate_by_residue: dict[tuple[str, str, str, str], set[Any]] = defaultdict(set)
    for feature in reference_features:
        reference_by_residue[feature[0]].add(feature)
    for feature in candidate_features:
        candidate_by_residue[feature[0]].add(feature)

    retained: list[Any] = sorted(intersection, key=_feature_sort_key)
    missing: list[Any] = []
    changed: list[dict[str, Any]] = []
    new: list[Any] = []
    for residue, features in reference_by_residue.items():
        if residue not in candidate_by_residue:
            missing.extend(features)
            continue
        for feature in features - candidate_by_residue[residue]:
            changed.append({"side": "reference", **_feature_dict(feature)})
        for feature in candidate_by_residue[residue] - features:
            changed.append({"side": "candidate", **_feature_dict(feature)})
    for residue, features in candidate_by_residue.items():
        if residue not in reference_by_residue:
            new.extend(features)
    missing.sort(key=_feature_sort_key)
    new.sort(key=_feature_sort_key)
    changed.sort(
        key=lambda item: (
            str(item.get("residue") or ""),
            str(item.get("kind") or ""),
            str(item.get("role") or ""),
            str(item.get("side") or ""),
        )
    )
    return {
        "available": True,
        "partial": bool(partial),
        "affected_types": affected_types,
        "jaccard_ifp": round(float(jaccard), 4),
        "ref_coverage": round(
            float(coverage(len(intersection), len(reference_features))), 4
        ),
        "cand_coverage": round(
            float(coverage(len(intersection), len(candidate_features))), 4
        ),
        "ref_count": len(reference_features),
        "cand_count": len(candidate_features),
        "retained_interactions": [_feature_dict(item) for item in retained],
        "missing_interactions": [_feature_dict(item) for item in missing],
        "changed_interactions": changed,
        "new_interactions": [_feature_dict(item) for item in new],
        "counts": {
            "retained": len(retained),
            "missing": len(missing),
            "changed": len(changed),
            "new": len(new),
        },
        "plip": {
            "reference": {
                "ok": reference_info["plip_ok"],
                "reason": reference_info["plip_reason"],
            },
            "candidate": {
                "ok": candidate_info["plip_ok"],
                "reason": candidate_info["plip_reason"],
            },
        },
        "limitations": limitations,
    }


def _maximum_matching(adjacency: list[list[int]], candidate_count: int) -> dict[int, int]:
    """二分图最大匹配，返回参考侧索引到候选侧索引的映射。"""
    match_candidate = [-1] * candidate_count

    def augment(reference_index: int, seen: list[bool]) -> bool:
        for candidate_index in adjacency[reference_index]:
            if seen[candidate_index]:
                continue
            seen[candidate_index] = True
            if match_candidate[candidate_index] == -1 or augment(
                match_candidate[candidate_index], seen
            ):
                match_candidate[candidate_index] = reference_index
                return True
        return False

    for reference_index in range(len(adjacency)):
        augment(reference_index, [False] * candidate_count)
    matched: dict[int, int] = {}
    for candidate_index, reference_index in enumerate(match_candidate):
        if reference_index != -1:
            matched[reference_index] = candidate_index
    return matched


def pharmacophore_matches(
    reference: Any,
    candidate: Any,
    *,
    tolerance: float = DEFAULT_PHARMACOPHORE_TOLERANCE,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按类型做药效特征一对一匹配，不做配体再叠合。"""
    if reference.ligand_mol is None or candidate.ligand_mol is None:
        return {
            "available": False,
            "reason": "chemistry_unavailable",
            "tolerance": float(tolerance),
            "matched_count": 0,
            "ref_feature_count": 0,
            "cand_feature_count": 0,
            "coverage_ref": None,
            "coverage_cand": None,
            "matched_pairs": [],
            "unmatched_ref": [],
            "unmatched_cand": [],
        }
    from .pharmacophore import feature_points

    reference_points = _cached(
        cache,
        ("feature_points_reference", id(reference.ligand_mol)),
        lambda: feature_points(reference.ligand_mol),
    )
    candidate_points = feature_points(candidate.ligand_mol)
    reference_by_type: dict[str, list[tuple[int, tuple[float, float, float]]]] = defaultdict(list)
    candidate_by_type: dict[str, list[tuple[int, tuple[float, float, float]]]] = defaultdict(list)
    for index, (kind, point) in enumerate(reference_points):
        reference_by_type[kind].append((index, point))
    for index, (kind, point) in enumerate(candidate_points):
        candidate_by_type[kind].append((index, point))

    matched_pairs: list[dict[str, Any]] = []
    unmatched_ref: list[dict[str, Any]] = []
    unmatched_cand: list[dict[str, Any]] = []
    matched_ref_indices: set[int] = set()
    matched_cand_indices: set[int] = set()
    for kind in sorted(set(reference_by_type) | set(candidate_by_type)):
        reference_items = reference_by_type.get(kind, [])
        candidate_items = candidate_by_type.get(kind, [])
        adjacency: list[list[int]] = []
        for _ref_index, ref_point in reference_items:
            neighbors: list[int] = []
            for candidate_position, (_cand_index, cand_point) in enumerate(candidate_items):
                if math.dist(ref_point, cand_point) <= float(tolerance):
                    neighbors.append(candidate_position)
            adjacency.append(neighbors)
        matching = _maximum_matching(adjacency, len(candidate_items))
        for ref_position, cand_position in sorted(matching.items()):
            ref_index, ref_point = reference_items[ref_position]
            cand_index, cand_point = candidate_items[cand_position]
            matched_ref_indices.add(ref_index)
            matched_cand_indices.add(cand_index)
            matched_pairs.append(
                {
                    "type": kind,
                    "ref_index": ref_index,
                    "cand_index": cand_index,
                    "distance": round(float(math.dist(ref_point, cand_point)), 3),
                    "ref_point": [round(float(value), 3) for value in ref_point],
                    "cand_point": [round(float(value), 3) for value in cand_point],
                }
            )
        for position, (ref_index, ref_point) in enumerate(reference_items):
            if position in matching:
                continue
            unmatched_ref.append(
                {
                    "type": kind,
                    "index": ref_index,
                    "point": [round(float(value), 3) for value in ref_point],
                }
            )
        matched_candidates = set(matching.values())
        for position, (cand_index, cand_point) in enumerate(candidate_items):
            if position in matched_candidates:
                continue
            unmatched_cand.append(
                {
                    "type": kind,
                    "index": cand_index,
                    "point": [round(float(value), 3) for value in cand_point],
                }
            )
    reference_count = len(reference_points)
    candidate_count = len(candidate_points)
    return {
        "available": True,
        "reason": "",
        "method": "bipartite_one_to_one",
        "tolerance": float(tolerance),
        "ref_feature_count": reference_count,
        "cand_feature_count": candidate_count,
        "matched_count": len(matched_pairs),
        "coverage_ref": round(
            len(matched_ref_indices) / reference_count if reference_count else 1.0, 4
        ),
        "coverage_cand": round(
            len(matched_cand_indices) / candidate_count if candidate_count else 1.0, 4
        ),
        "matched_pairs": matched_pairs,
        "unmatched_ref": unmatched_ref,
        "unmatched_cand": unmatched_cand,
    }


def _pose_quality(pose: Any, *, side: str, interaction_info: Mapping[str, Any]) -> dict[str, Any]:
    from .analysis import pose_clashes

    receptor_heavy = tuple(
        atom
        for atom in pose.receptor_atoms
        if not atom.is_hetero and pdbtext.is_heavy(atom)
    )
    ligand_heavy = tuple(
        atom for atom in pose.ligand_atoms if pdbtext.is_heavy(atom)
    )
    clashes = pose_clashes(receptor_heavy, ligand_heavy)
    nearest: float | None = None
    if receptor_heavy and ligand_heavy:
        nearest = min(
            math.dist(receptor.coord, ligand.coord)
            for receptor in receptor_heavy
            for ligand in ligand_heavy
        )
    metal_ions = sorted(
        {
            pdbtext.element_of(atom).upper()
            for atom in pose.receptor_atoms
            if atom.is_hetero
            and pdbtext.element_of(atom).upper() in METAL_ELEMENTS
        }
    )
    box = pose.provenance.get("box")
    if pose.provenance.get("source") == "docking":
        box_status = "available" if isinstance(box, dict) else "unavailable"
    else:
        box_status = "not_applicable"
    limitations: list[str] = []
    quality = pose.quality or {}
    for item in quality.get("limitations") or ():
        if item not in limitations:
            limitations.append(str(item))
    if quality.get("hydrogens") == "absent":
        limitations.append(f"{side} 配体没有显式氢，氢键几何只按重原子近似")
    if not metal_ions:
        limitations.append("受体坐标里没有金属离子，金属配位作用无法判断")
    plip_ok = bool(interaction_info.get("ok"))
    if not plip_ok and interaction_info.get("reason"):
        limitations.append(f"{side} PLIP 未算成：{interaction_info['reason']}")
    return {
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
            None if nearest is None else round(float(nearest), 3)
        ),
        "box_status": box_status,
        "box": box if isinstance(box, dict) else None,
        "chemistry": quality.get("chemistry_available"),
        "chemistry_source": quality.get("chemistry_source"),
        "atom_mapping": quality.get("atom_mapping"),
        "metals": metal_ions,
        "limitations": limitations,
    }


def quality(
    reference: Any,
    candidate: Any,
    *,
    mapping: Mapping[str, Any] | None = None,
    interaction: Mapping[str, Any] | None = None,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """质量检查：碰撞、最近距离、盒子、化学完整性、原子映射与应变限制。"""
    if interaction is None:
        interaction = interaction_similarity(reference, candidate)
    plip_info = interaction.get("plip") or {}
    reference_info = {
        **dict(plip_info.get("reference") or {}),
    }
    candidate_info = {
        **dict(plip_info.get("candidate") or {}),
    }
    reference_quality = _cached(
        cache,
        (
            "quality_reference",
            id(reference),
            bool(reference_info.get("ok")),
            str(reference_info.get("reason") or ""),
        ),
        lambda: _pose_quality(
            reference, side="参考", interaction_info=reference_info
        ),
    )
    candidate_quality = _pose_quality(
        candidate, side="候选", interaction_info=candidate_info
    )
    limitations: list[str] = []
    for item in reference_quality["limitations"] + candidate_quality["limitations"]:
        if item not in limitations:
            limitations.append(item)
    mapping_info = dict(mapping or {})
    if mapping_info and not mapping_info.get("available"):
        reason = str(mapping_info.get("reason") or "")
        if reason and reason not in limitations:
            limitations.append(f"原子映射不可用：{reason}")
    return {
        "reference": reference_quality,
        "candidate": candidate_quality,
        "mapping": mapping_info,
        "strain": {
            "status": "unavailable",
            "reason": "构象应变需要力场计算，这里没有做",
        },
        "limitations": limitations,
    }


def _contact_keys(
    pose: Any,
    *,
    inverse_mapping: Mapping[tuple[str, str, str, str], tuple[str, str, str, str]],
    cutoff: float,
) -> set[tuple[str, str, str, str]]:
    from . import interactions

    pose_text = pose.ligand_text or "".join(atom.line for atom in pose.ligand_atoms)
    result = interactions.compute(
        pose.receptor_text,
        pose_text,
        cutoff=cutoff,
        want_hbond=False,
        want_plip=False,
    )
    label_to_key: dict[str, tuple[str, str, str, str]] = {}
    for atom in pose.receptor_atoms:
        if atom.is_hetero:
            continue
        label_to_key.setdefault(atom.label, _residue_key_of_atom(atom))
    keys: set[tuple[str, str, str, str]] = set()
    for contact in result.contacts:
        label = str(contact.get("residue") or "")
        key = label_to_key.get(label)
        if key is None:
            continue
        mapped = inverse_mapping.get(key)
        keys.add(mapped if mapped is not None else key)
    return keys


def occupancy_changes(
    reference: Any,
    candidate: Any,
    *,
    residue_mapping: Mapping[
        tuple[str, str, str, str], tuple[str, str, str, str]
    ] | None = None,
    pocket_residues: Sequence[Mapping[str, Any]] | None = None,
    cutoff: float = 4.0,
    candidate_interaction_pose: Any | None = None,
    spacing: float = DEFAULT_GRID_SPACING,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """占据变化：独有体积、新增与丢失的接触残基、新占据区域的最近受体残基。"""
    voxels = _voxel_masks(reference, candidate, spacing=spacing, cache=cache)
    if not voxels["available"]:
        return {"available": False, "reason": voxels["reason"]}
    reference_mask = voxels["reference_mask"]
    candidate_mask = voxels["candidate_mask"]
    reference_only = reference_mask & ~candidate_mask
    candidate_only = candidate_mask & ~reference_mask
    reference_count = int(reference_mask.sum())
    candidate_count = int(candidate_mask.sum())
    reference_only_count = int(reference_only.sum())
    candidate_only_count = int(candidate_only.sum())
    inverse: dict[tuple[str, str, str, str], tuple[str, str, str, str]] = {}
    if residue_mapping:
        inverse = {moving: fixed for fixed, moving in residue_mapping.items()}
    reference_contacts = _cached(
        cache,
        ("contact_keys_reference", id(reference), float(cutoff)),
        lambda: _contact_keys(reference, inverse_mapping={}, cutoff=cutoff),
    )
    interaction_pose = candidate_interaction_pose or candidate
    candidate_contacts = _contact_keys(
        interaction_pose, inverse_mapping=inverse, cutoff=cutoff
    )
    lost = sorted(reference_contacts - candidate_contacts)
    added = sorted(candidate_contacts - reference_contacts)
    pocket_keys = _pocket_keys(pocket_residues)
    newly_entered = sorted(
        key for key in (candidate_contacts - reference_contacts) if key in pocket_keys
    )

    new_region_residues: list[dict[str, Any]] = []
    truncated = 0
    if candidate_only_count:
        import numpy as np

        origin = voxels["grid_origin"]
        spacing_value = float(voxels["grid_spacing"])
        indices = np.argwhere(candidate_only)
        if len(indices) > 50_000:
            truncated = len(indices) - 50_000
            indices = indices[:50_000]
        centers = origin + (indices + 0.5) * spacing_value
        receptor_atoms = [
            atom
            for atom in reference.receptor_atoms
            if not atom.is_hetero and pdbtext.is_heavy(atom)
        ]
        if receptor_atoms:
            atom_coords = np.array([atom.coord for atom in receptor_atoms], dtype=float)
            atom_keys = [_residue_key_of_atom(atom) for atom in receptor_atoms]
            counts: dict[tuple[str, str, str, str], int] = defaultdict(int)
            chunk = 500
            for start in range(0, len(centers), chunk):
                block = centers[start:start + chunk]
                distances = ((block[:, None, :] - atom_coords[None, :, :]) ** 2).sum(axis=2)
                nearest = distances.argmin(axis=1)
                for index in nearest:
                    counts[atom_keys[int(index)]] += 1
            ranked = sorted(counts.items(), key=lambda item: (-item[1], _residue_label(item[0])))
            for key, count in ranked[:10]:
                new_region_residues.append(
                    {**_key_dict(key), "voxel_count": int(count)}
                )
    return {
        "available": True,
        "reference_only_fraction": round(
            reference_only_count / reference_count if reference_count else 0.0, 4
        ),
        "candidate_only_fraction": round(
            candidate_only_count / candidate_count if candidate_count else 0.0, 4
        ),
        "reference_only_voxels": reference_only_count,
        "candidate_only_voxels": candidate_only_count,
        "added_contacts": [_key_dict(key) for key in added],
        "lost_contacts": [_key_dict(key) for key in lost],
        "new_pocket_residues": [_key_dict(key) for key in newly_entered],
        "new_region_residues": new_region_residues,
        "new_region_method": (
            "候选独有体素的最近受体残基统计，按体素数取前 10 条；"
            "完整明细看 pose_comparison 产物"
        ),
        "truncated_voxels": truncated,
        "parameters": {
            "spacing": voxels["parameters"].get("spacing"),
            "cutoff": float(cutoff),
            "pocket_provided": len(_normalize_pocket_residues(pocket_residues)),
        },
    }


def _pose_summary(pose: Any) -> dict[str, Any]:
    return {
        "source_ref": pose.source_ref,
        "ligand_id": pose.ligand_id,
        "pose_index": pose.pose_index,
        "evidence_class": pose.evidence_class,
        "receptor_handle": pose.receptor_handle,
        "coordinate_frame": pose.coordinate_frame,
        "ligand_atoms": len(pose.ligand_atoms),
        "chemistry_source": pose.ligand_chem_source,
        "quality": dict(pose.quality or {}),
    }


def compare(
    reference: Any,
    candidate: Any,
    *,
    alignment: str = "auto",
    pocket_residues: Sequence[Mapping[str, Any]] | None = None,
    metrics: Sequence[str] | None = None,
    cutoff: float = 4.0,
    pharmacophore_tolerance: float = DEFAULT_PHARMACOPHORE_TOLERANCE,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """比较两个已解析位姿，返回确定性指标字典。"""
    if metrics is None:
        requested = list(METRICS)
    else:
        requested = []
        for name in metrics:
            text = str(name or "").strip().lower()
            if text not in METRICS:
                raise ToolError(
                    f"metrics 只认 {' / '.join(METRICS)}，收到 {name!r}"
                )
            if text not in requested:
                requested.append(text)
    if not isinstance(cutoff, (int, float)) or isinstance(cutoff, bool) or cutoff <= 0:
        raise ToolError(f"cutoff 要大于 0，收到 {cutoff!r}")
    comparability, matrix, offset, residue_mapping = _comparability(
        reference,
        candidate,
        alignment=alignment,
        pocket_residues=pocket_residues,
    )
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "comparability": comparability,
        "reference": _pose_summary(reference),
        "candidate": _pose_summary(candidate),
        "metrics": {},
        "parameters": {
            "alignment": alignment,
            "cutoff": float(cutoff),
            "grid_spacing": DEFAULT_GRID_SPACING,
            "pharmacophore_tolerance": float(pharmacophore_tolerance),
            "metrics": requested,
        },
        "limitations": list(comparability.get("reasons") or []),
    }
    if not comparability.get("comparable"):
        for name in requested:
            result["metrics"][name] = {
                "available": False,
                "reason": "not_comparable",
            }
        result["occupancy_changes"] = {
            "available": False,
            "reason": "not_comparable",
        }
        return result

    moved_candidate = (
        candidate if matrix is None else _move_pose(candidate, matrix, offset)
    )
    interaction: dict[str, Any] | None = None
    mapping_result: dict[str, Any] | None = None
    if "interaction" in requested:
        interaction = interaction_similarity(
            reference,
            candidate,
            residue_mapping=residue_mapping,
            cutoff=cutoff,
            cache=cache,
        )
        result["metrics"]["interaction"] = interaction
        for item in interaction.get("limitations") or ():
            if item not in result["limitations"]:
                result["limitations"].append(item)
    if "shape" in requested:
        result["metrics"]["shape"] = shape_overlap(
            reference, moved_candidate, spacing=DEFAULT_GRID_SPACING, cache=cache
        )
    if "mapping" in requested:
        mapping_result = atom_mapping(reference, moved_candidate)
        result["metrics"]["mapping"] = mapping_result
    if "pharmacophore" in requested:
        result["metrics"]["pharmacophore"] = pharmacophore_matches(
            reference, moved_candidate, tolerance=pharmacophore_tolerance, cache=cache
        )
    if "quality" in requested:
        quality_result = quality(
            reference,
            candidate,
            mapping=mapping_result,
            interaction=interaction,
            cache=cache,
        )
        result["metrics"]["quality"] = quality_result
        for item in quality_result.get("limitations") or ():
            if item not in result["limitations"]:
                result["limitations"].append(item)
    result["occupancy_changes"] = occupancy_changes(
        reference,
        moved_candidate,
        residue_mapping=residue_mapping,
        pocket_residues=pocket_residues,
        cutoff=cutoff,
        candidate_interaction_pose=candidate,
        cache=cache,
    )
    return result


def bounded_lines(
    lines: Sequence[str],
    *,
    limit: int = MAX_RENDER_ITEMS,
    hint: str = "",
) -> list[str]:
    """长清单按条数截断，并写明剩余条数与取法；画像与比较的文本共用这一份。"""
    items = list(lines)
    if len(items) <= limit:
        return items
    tail = f"  ……另有 {len(items) - limit} 条未显示"
    if hint:
        tail += f"；{hint}"
    return [*items[:limit], tail]


def pose_comparisons_dir() -> Path:
    """位姿比较产物的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / "pose_comparisons"


def write_comparison(
    ledger: Any,
    result: Mapping[str, Any],
    *,
    reference_handle: str,
    candidate_handle: str,
    parents: Sequence[Any] = (),
    stem: str = "pose-comparison",
    meta: Mapping[str, Any] | None = None,
    params: Mapping[str, Any] | None = None,
    summary: str = "",
) -> tuple[str, Path, bool]:
    """写出 `comparison.json` 与 `params.json`，按内容寻址复用并登记 `pose_comparison`。"""
    payload = dict(result)
    reference = dict(payload.get("reference") or {})
    candidate = dict(payload.get("candidate") or {})
    comparability = dict(payload.get("comparability") or {})
    effective_params = dict(params or {})
    effective_params.setdefault("reference_handle", reference_handle)
    effective_params.setdefault("candidate_handle", candidate_handle)
    effective_params.setdefault("schema_version", SCHEMA_VERSION)
    effective_params.setdefault("algorithm_version", ALGORITHM_VERSION)
    effective_params.setdefault("parameters", dict(payload.get("parameters") or {}))
    metrics = dict(payload.get("metrics") or {})
    quality_block = metrics.get(
        "quality", {"available": False, "reason": "not_requested"}
    )
    full_meta = {
        "stage": "comparison",
        "tool": "compare_poses",
        "reference_handle": reference_handle,
        "candidate_handle": candidate_handle,
        "reference_source": str(reference.get("source_ref") or ""),
        "candidate_source": str(candidate.get("source_ref") or ""),
        "reference_evidence_class": str(reference.get("evidence_class") or ""),
        "candidate_evidence_class": str(candidate.get("evidence_class") or ""),
        "comparability": {
            "comparable": bool(comparability.get("comparable")),
            "mode": str(comparability.get("mode") or ""),
            "identity": comparability.get("identity"),
            "coverage": comparability.get("coverage"),
            "limited": bool(comparability.get("limited")),
        },
        "schema_version": SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "quality": quality_block,
        **(meta or {}),
    }
    return products.write_artifact(
        ledger,
        pose_comparisons_dir(),
        stem,
        effective_params,
        COMPARISON_FILE,
        payload,
        kind=COMPARISON_KIND,
        summary=summary
        or (
            f"位姿比较 · {reference.get('ligand_id') or reference_handle} "
            f"vs {candidate.get('ligand_id') or candidate_handle}"
        ),
        parents=parents,
        meta=full_meta,
    )
