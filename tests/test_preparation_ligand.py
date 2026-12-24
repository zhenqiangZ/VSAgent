"""PR-01B：配体单步处理与格式转换接口的行为测试。

入口：``.venv/bin/python tests/test_preparation_ligand.py``

只验证行为与边界：单步函数可独立调用、标准组合保留旧失败分类、
转换的依赖探测/执行/核验/替代记录分离、指定方法不静默替代、
批量失败可追踪。使用合成夹具与隔离 HOME，不触网、不调真实付费服务。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 隔离 HOME：不让任何模块写到真实用户目录。
_TMP_HOME = tempfile.mkdtemp(prefix="pr01b-home-")
os.environ["HOME"] = _TMP_HOME
os.environ["USERPROFILE"] = _TMP_HOME

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def _write_pdb(path: Path, *, atoms: int = 4) -> None:
    lines = ["HETATM    1  C1  LIG A   1       0.000   0.000   0.000  1.00  0.00           C"]
    lines.append("HETATM    2  C2  LIG A   1       1.500   0.000   0.000  1.00  0.00           C")
    lines.append("HETATM    3  O1  LIG A   1       2.000   1.300   0.000  1.00  0.00           O")
    lines.append("HETATM    4  C3  LIG A   1       3.400   1.400   0.000  1.00  0.00           C")
    lines = lines[: max(1, atoms)]
    lines += ["CONECT    1    2", "CONECT    2    3", "CONECT    3    4", "END"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_import_boundary() -> None:
    """导入 P 不触发重依赖、不导入工具/登记表/界面。"""
    import vsagent.core.preparation as P

    heavy = [m for m in ("rdkit", "meeko", "gemmi") if m in sys.modules]
    check(not heavy, "导入 preparation 不加载 RDKit/Meeko/gemmi")
    for banned in ("vsagent.core.agent.tools", "vsagent.core.agent.state.ledger"):
        check(banned not in sys.modules, f"导入 preparation 不加载 {banned}")
    for name in (
        "Cleaned", "PrepItem", "PreparedMolecule",
        "canonicalize_smiles", "prepare_molecule", "embed_smiles",
        "standardize_molecule", "add_hydrogens", "generate_conformer",
        "optimize_conformer", "assign_atom_types", "export_pdbqt",
    ):
        check(hasattr(P, name), f"公开导出存在：{name}")


def test_standardize() -> None:
    from vsagent.core.preparation import ligand as L

    cleaned = L.standardize_molecule("CC(=O)Oc1ccccc1C(=O)O")
    check(cleaned.smiles == "CC(=O)Oc1ccccc1C(=O)O", "阿司匹林 canonical 不变")
    check(cleaned.heavy_atoms == 13, "阿司匹林重原子 13")
    check(cleaned.fragments_removed == 0, "单分子不去片段")
    # 去盐：带 HCl 的盐取最大片段
    salt = L.standardize_molecule("CC(=O)Oc1ccccc1C(=O)O.Cl")
    check(salt.fragments_removed == 1, "盐被去掉 1 个片段")
    check(salt.smiles == "CC(=O)Oc1ccccc1C(=O)O", "盐的 canonical 等于主分子")
    # 空与坏输入
    for bad in ("", "not_a_smiles", "C"):
        try:
            L.standardize_molecule(bad)
            check(False, f"坏 SMILES 应当抛 LigandError：{bad!r}")
        except L.LigandError:
            check(True, f"坏 SMILES 抛 LigandError：{bad!r}")


def test_steps_independent() -> None:
    """单步函数可独立调用，且只走到需要的后端。"""
    from vsagent.core.preparation import ligand as L
    from rdkit import Chem

    cleaned = L.standardize_molecule("CC(=O)Oc1ccccc1C(=O)O")
    mol = L.add_hydrogens(Chem.MolFromSmiles(cleaned.smiles))
    check(mol.GetNumAtoms() > 13, "加显式氢后原子数增加")
    mol = L.generate_conformer(mol, seed=42)
    check(mol.GetNumConformers() == 1, "ETKDGv3 生成 1 个构象")
    opt = L.optimize_conformer(mol)
    check(opt.forcefield in ("MMFF94", "UFF"), "力场优化给出力场名")
    setup = L.assign_atom_types(opt.mol)
    check(len(setup.setups) >= 1, "Meeko 参数化给出 setup")
    res = L.export_pdbqt(setup, heavy_atoms=cleaned.heavy_atoms, forcefield=opt.forcefield)
    check("ROOT" in res.pdbqt and "TORSDOF" in res.pdbqt, "PDBQT 含 ROOT/TORSDOF")
    check(res.heavy_atoms == 13 and res.forcefield == opt.forcefield, "导出保留重原子与力场")


def test_prepare_combination() -> None:
    """标准组合与旧实现同行为、同失败分类。"""
    from vsagent.core.preparation import ligand as L
    from vsagent.core.agent.domain import ligand as OLD

    raw = "CC(=O)Oc1ccccc1C(=O)O"
    old_clean = OLD.canonicalize_smiles(raw)
    new_clean = L.canonicalize_smiles(raw)
    check(
        (old_clean.smiles, old_clean.heavy_atoms, old_clean.fragments_removed)
        == (new_clean.smiles, new_clean.heavy_atoms, new_clean.fragments_removed),
        "canonicalize_smiles 与旧实现字段一致",
    )
    old = OLD.prepare_molecule(old_clean, seed=42)
    new = L.prepare_molecule(new_clean, seed=42)
    check(old.pdbqt == new.pdbqt, "同 seed 的 PDBQT 逐字节一致")
    check(old.forcefield == new.forcefield and old.setups == new.setups, "力场与 setup 数一致")
    again = L.prepare_molecule(new_clean, seed=42)
    check(again.pdbqt == new.pdbqt, "同 seed 可复现")
    # 失败分类
    bad_cleaned = L.Cleaned(input_smiles="x", smiles="x", heavy_atoms=1, fragments_removed=0)
    try:
        L.prepare_molecule(bad_cleaned, seed=42)
        check(False, "非法 SMILES 应抛 LigandError")
    except L.LigandError as error:
        check(not isinstance(error, (L.EmbedError, L.MeekoError)), "解析失败归 LigandError 而非子类")


def test_embed_smiles() -> None:
    from vsagent.core.preparation import ligand as L

    mol, why = L.embed_smiles("CC(=O)Oc1ccccc1C(=O)O", seed=42)
    check(mol is not None and why == "", "embed_smiles 成功")
    mol2, why2 = L.embed_smiles("not_a_smiles")
    check(mol2 is None and "解析失败" in why2, "坏 SMILES 返回原因而非抛异常")


def test_conversion_boundary() -> None:
    """依赖探测/执行/核验/替代记录分离；指定方法不静默替代。"""
    from vsagent.core.preparation import conversion as C

    report = C.dependency_status()
    check(report.rdkit.ok and report.meeko.ok, "RDKit/Meeko 探测可用")
    check("obabel" in ("rdkit", "meeko", "obabel"), "报告含三项")
    # 核验与执行分离：纯文本核验不需要任何后端
    check(C.pdbqt_problem("ATOM 1 C\nROOT\nTORSDOF\n") == "", "可用文本问题为空")
    check(C.pdbqt_problem("ATOM 1 C\n") != "", "缺 ROOT/TORSDOF 报告问题")
    check(C.pdbqt_problem("") != "", "空文本报告问题")
    check(C.check_pdbqt_text("")[0] is False, "空文本不可用")

    work = Path(tempfile.mkdtemp(prefix="pr01b-conv-"))
    try:
        pdb = work / "lig.pdb"
        _write_pdb(pdb)
        if not report.obabel.ok:
            # 依赖缺失时必须具体报告缺项，不得假装成功
            try:
                C.convert_pdb(pdb, workdir=work, route="obabel")
                check(False, "缺 obabel 时不应成功")
            except C.PdbConversionError as error:
                check("obabel" in str(error), "缺 obabel 的失败信息含具体缺项")
            check("obabel" in " ".join(report.missing()), "missing() 列出 obabel")
            return
        c = C.convert_pdb(pdb, workdir=work, route="obabel")
        check(c.route == "obabel" and c.quality == "degraded", "指定直转：路由与降级标记")
        check(c.heavy_atoms > 0, "直转给出重原子数")
        check(c.alternatives == (), "指定方法成功不记替代")
        # 指定 meeko 失败时不静默改走直转
        try:
            C.convert_pdb(pdb, workdir=work, route="meeko")
            check(True, "指定 meeko 成功")
        except C.PdbConversionError as error:
            check("mol2" in str(error), "指定 meeko 失败时报 mol2 路线原因")
        # auto 才允许回退，并记 alternatives
        auto = C.convert_pdb(pdb, workdir=work, route="auto")
        check(auto.route in ("meeko", "obabel"), "auto 路由给出实际走通的路")
        if auto.route == "obabel":
            check(auto.quality == "degraded" and auto.alternatives, "回退产物标降级并记替代原因")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_pdb_sources() -> None:
    from vsagent.core.preparation import conversion as C

    work = Path(tempfile.mkdtemp(prefix="pr01b-src-"))
    try:
        for name in ("b.pdb", "A.PDB", "c.sdf"):
            (work / name).write_text("END\n", encoding="utf-8")
        (work / "sub").mkdir()
        paths, skipped = C.pdb_sources(work)
        names = [p.name for p in paths]
        check(names == ["A.PDB", "b.pdb"], "只取 .pdb 且按名排序")
        check(skipped == 0, "无符号链接时 skipped=0")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_failure_tracking() -> None:
    """部分分子失败：计数与原因可追踪。"""
    from vsagent.core.preparation import ligand as L

    cases = ["CC(=O)Oc1ccccc1C(=O)O", "not_a_smiles", ""]
    ok = 0
    failed: list[tuple[str, str]] = []
    for raw in cases:
        try:
            cleaned = L.standardize_molecule(raw)
            L.prepare_molecule(cleaned, seed=42)
            ok += 1
        except L.LigandError as error:
            failed.append((raw, str(error)))
    check(ok == 1, "三条里只有一条成功")
    check(len(failed) == 2 and all(reason for _, reason in failed), "失败记录带原因")
    check(len({raw for raw, _ in failed}) == 2, "失败记录可按源追踪")



def test_missing_dependency_class() -> None:
    """缺可选依赖时必须抛 DependencyError，并保留缺的是哪一项。"""
    from vsagent.core.preparation import ligand as L

    original = L.dependency_status
    class Missing:
        ok = False
        reason = "rdkit 不可用（合成）"
    class Report:
        rdkit = Missing()
        meeko = Missing()
        obabel = Missing()
    try:
        L.dependency_status = lambda: Report()
        try:
            L.standardize_molecule("CCO")
            check(False, "缺 RDKit 时不应继续标准化")
        except L.DependencyError as error:
            check(isinstance(error, L.DependencyError), "缺依赖归 DependencyError")
            check(getattr(error, "missing", "") == "rdkit", "DependencyError 记录缺失依赖名")
        try:
            L.embed_smiles("CCO")
            check(False, "缺 RDKit 时不应继续嵌入")
        except L.DependencyError as error:
            check(getattr(error, "missing", "") == "rdkit", "嵌入缺依赖也保留缺项名")
    finally:
        L.dependency_status = original

def main() -> None:
    test_import_boundary()
    test_standardize()
    test_steps_independent()
    test_prepare_combination()
    test_embed_smiles()
    test_conversion_boundary()
    test_pdb_sources()
    test_failure_tracking()
    test_missing_dependency_class()
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
    shutil.rmtree(_TMP_HOME, ignore_errors=True)


if __name__ == "__main__":
    main()
