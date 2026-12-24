"""单步化学处理接口（PR-01B）。

每个函数只做一件事，可自由组合：只要 SDF 三维构象时不必经过 Meeko；
要对接输入时再按需拼上原子类型与导出。标准组合 ``prepare_molecule`` 的行为
与失败分类与旧 ``domain/ligand.py`` 保持一致，由这些单步函数拼成。

依赖延迟导入：本模块顶层不导入 RDKit / Meeko；缺依赖时在真正调用对应步骤时
抛出带名称的 ``DependencyError``。本模块不导入工具、登记表、界面、模型或审批。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any, Sequence

from .conversion import dependency_status
from .types import DependencyError

DEFAULT_SEED = 42
MAX_SEED = 2_147_483_647


class LigandError(ValueError):
    """配体解析/清洗中的可预期失败。"""


class EmbedError(LigandError):
    """3D 构象生成失败；与 Meeko 失败分开计数。"""


class MeekoError(LigandError):
    """Meeko 参数化失败（没有 setup、或 PDBQT 没写出来）。"""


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
    """Meeko 参数化并导出 PDBQT 之后的一条。"""

    pdbqt: str
    heavy_atoms: int
    forcefield: str
    setups: int
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OptimizeResult:
    """力场优化的结果。``forcefield`` 为 ``none`` 表示没走到局部极小。"""

    mol: Any
    forcefield: str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MolSetup:
    """Meeko 参数化后的 setup（尚未写出 PDBQT 文本）。"""

    setups: tuple[Any, ...]
    heavy_atoms: int
    warnings: tuple[str, ...] = ()


def _require(name: str) -> None:
    """用到某功能前确认依赖在；缺时给出缺哪一项与原因。"""
    report = dependency_status()
    status = getattr(report, name, None)
    if status is None:
        raise DependencyError(f"未知依赖：{name}", missing=name)
    if not status.ok:
        raise DependencyError(status.reason, missing=name)


def _random_seed(seed: int) -> int:
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise LigandError("seed 应当是整数")
    if seed < 0 or seed > MAX_SEED:
        raise LigandError(f"seed 要在 0 到 {MAX_SEED} 之间（0 表示随机）")
    return secrets.randbelow(MAX_SEED) + 1 if seed == 0 else seed


def canonicalize_smiles(raw: str) -> Cleaned:
    """SMILES → 去盐后的单分子 + canonical isomeric SMILES。"""
    return standardize_molecule(raw)


def standardize_molecule(raw: str) -> Cleaned:
    """只做化学清洗：留最大片段、canonical 化、检查重原子数。

    不做构象、不调 Meeko。失败抛 ``LigandError``。
    """
    _require("rdkit")
    from rdkit import Chem, rdBase
    from rdkit.Chem import Descriptors

    text = str(raw).strip()
    if not text:
        raise LigandError("SMILES 为空")

    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(text)
        if mol is None:
            raise LigandError("SMILES 解析失败")
        try:
            fragments = list(Chem.GetMolFrags(mol, asMols=True, sanitizeFrags=True))
        except Exception as error:
            raise LigandError(
                f"拆片段失败（{type(error).__name__}：{error}）"
            ) from error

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


def add_hydrogens(mol: Any) -> Any:
    """给 RDKit 分子加显式氢，返回新分子；失败抛 ``LigandError``。"""
    _require("rdkit")
    from rdkit import Chem

    try:
        return Chem.AddHs(mol)
    except Exception as error:
        raise LigandError(f"加显式氢失败（{type(error).__name__}：{error}）") from error


def generate_conformer(mol: Any, *, seed: int = DEFAULT_SEED) -> Any:
    """给带氢分子嵌入 3D 构象（ETKDGv3）；第一次失败再用随机坐标试一次。

    ``seed=0`` 表示随机。两次都嵌不进去抛 ``EmbedError``。返回同一分子对象。
    """
    _require("rdkit")
    from rdkit import rdBase
    from rdkit.Chem import AllChem

    actual = _random_seed(seed)
    params = AllChem.ETKDGv3()
    params.randomSeed = int(actual)
    params.clearConfs = True
    with rdBase.BlockLogs():
        if AllChem.EmbedMolecule(mol, params) == -1:
            params.useRandomCoords = True
            params.randomSeed = int(actual) + 1
            if AllChem.EmbedMolecule(mol, params) == -1:
                raise EmbedError("3D 构象生成失败（ETKDGv3 两次都没嵌进去）")
    return mol


def optimize_conformer(mol: Any, *, max_iters: int = 200) -> OptimizeResult:
    """力场优化：MMFF94 优先，不可用回退 UFF；都失败不阻断（``forcefield="none"``）。"""
    _require("rdkit")
    from rdkit import rdBase
    from rdkit.Chem import AllChem

    forcefield = "none"
    warnings: list[str] = []
    with rdBase.BlockLogs():
        try:
            if AllChem.MMFFHasAllMoleculeParams(mol):
                if AllChem.MMFFOptimizeMolecule(mol, maxIters=max_iters) >= 0:
                    forcefield = "MMFF94"
            if forcefield == "none":
                if AllChem.UFFOptimizeMolecule(mol, maxIters=max_iters) >= 0:
                    forcefield = "UFF"
        except Exception as error:
            warnings.append(
                f"力场优化失败（{type(error).__name__}：{error}），沿用嵌入坐标"
            )
            forcefield = "none"
    if forcefield == "none" and not warnings:
        warnings.append("力场优化没有走到局部极小，沿用嵌入坐标")
    return OptimizeResult(mol=mol, forcefield=forcefield, warnings=tuple(warnings))


def assign_atom_types(mol: Any) -> MolSetup:
    """Meeko 参数化：给分子分配原子类型与可旋转键。失败抛 ``MeekoError``。"""
    _require("meeko")
    from meeko import MoleculePreparation
    from rdkit import rdBase

    with rdBase.BlockLogs():
        try:
            setups = MoleculePreparation().prepare(mol)
        except Exception as error:
            raise MeekoError(
                f"Meeko 准备失败（{type(error).__name__}：{error}）"
            ) from error
        if not setups:
            raise MeekoError("Meeko 没有生成任何 setup")
    warnings: list[str] = []
    if len(setups) > 1:
        warnings.append(f"Meeko 生成了 {len(setups)} 个 setup，只用了第一个")
    heavy = int(getattr(mol, "GetNumHeavyAtoms", lambda: 0)())
    return MolSetup(setups=tuple(setups), heavy_atoms=heavy, warnings=tuple(warnings))


def export_pdbqt(
    setup: MolSetup | Sequence[Any],
    *,
    heavy_atoms: int = 0,
    forcefield: str = "none",
    warnings: Sequence[str] = (),
) -> PreparedMolecule:
    """把 Meeko setup 写成 PDBQT 文本。失败抛 ``MeekoError``。"""
    _require("meeko")
    from meeko import PDBQTWriterLegacy

    if isinstance(setup, MolSetup):
        setups = setup.setups
        heavy_atoms = setup.heavy_atoms or heavy_atoms
        warnings = (*setup.warnings, *warnings)
    else:
        setups = tuple(setup)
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
    return PreparedMolecule(
        pdbqt=pdbqt,
        heavy_atoms=heavy_atoms,
        forcefield=forcefield,
        setups=len(setups),
        warnings=tuple(warnings),
    )


def prepare_molecule(cleaned: Cleaned, *, seed: int) -> PreparedMolecule:
    """标准组合：SMILES → 加氢 → ETKDGv3 → MMFF94/UFF → Meeko PDBQT。

    与旧 ``ligand.prepare_molecule`` 同行为、同失败分类（``EmbedError`` /
    ``MeekoError`` / ``LigandError``）。
    """
    _require("rdkit")
    _require("meeko")
    from rdkit import Chem, rdBase

    actual = _random_seed(seed)
    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(cleaned.smiles)
        if mol is None:
            raise LigandError("SMILES 解析失败")
    mol = add_hydrogens(mol)
    mol = generate_conformer(mol, seed=actual)
    optimized = optimize_conformer(mol)
    setup = assign_atom_types(optimized.mol)
    warnings = (*cleaned.warnings, *optimized.warnings, *setup.warnings)
    return export_pdbqt(
        setup,
        heavy_atoms=cleaned.heavy_atoms,
        forcefield=optimized.forcefield,
        warnings=warnings,
    )


def embed_smiles(smiles: str, *, seed: int = DEFAULT_SEED) -> tuple[Any, str]:
    """从 SMILES 生成一个 3D 构象，返回 ``(分子, 失败原因)``；种子固定可复现。"""
    _require("rdkit")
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
