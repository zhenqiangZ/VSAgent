"""RT5-03：独立科学适配包的契约与独立安装验证（V05 / T2 / T3 / T7）。

所有预期值独立给定（固定夹具常量、手算几何值），不由待测实现推导。
测试进程从仓库根运行；独立安装子进程从仓外空目录运行且不继承 PYTHONPATH。
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "1iep.pdb"
sys.path.insert(0, str(ROOT))

from vsagent.science import (  # noqa: E402
    DependencyUnavailable,
    ScienceError,
    alignment,
    geometry,
    mapping,
    structure,
)
from vsagent.science.structure import MissingCoordinateError  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


SYNTHETIC_PDB = """HEADER    RT503 SYNTHETIC                         01-JAN-00   0TST
MODEL        1
ATOM      1  N   ALA A 100      11.104  13.207   9.357  1.00 20.00           N
ATOM      2  CA AALA A 100      12.560  13.100   9.500  0.60 20.00           C
ATOM      3  CA BALA A 100      12.700  13.300   9.600  0.40 20.00           C
ATOM      4  CA AGLY A 100A     13.000  13.000   9.000  1.00 20.00           C
HETATM    5  C1  LIG A 301      20.000  20.000  20.000  1.00 20.00           C
HETATM    6  O   HOH A 401      30.000  30.000  30.000  1.00 20.00           O
ATOM      7  CA  SER A 100                                                    
ENDMDL
MODEL        2
ATOM      8  CA AALA A 100      14.000  14.000  14.000  1.00 20.00           C
ENDMDL
END
"""

MINI_CIF = """data_RT503
_entry.id RT503
_cell.length_a 1.0
_cell.length_b 1.0
_cell.length_c 1.0
_cell.angle_alpha 90
_cell.angle_beta 90
_cell.angle_gamma 90
_symmetry.space_group_name_H-M 'P 1'
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.type_symbol
_atom_site.label_atom_id
_atom_site.label_alt_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_entity_id
_atom_site.label_seq_id
_atom_site.pdbx_PDB_ins_code
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
_atom_site.occupancy
_atom_site.B_iso_or_equiv
_atom_site.auth_seq_id
_atom_site.auth_comp_id
_atom_site.auth_asym_id
_atom_site.auth_atom_id
ATOM 1 C CA A ALA A 1 1 ? 10.0 20.0 30.0 1.0 20.0 225 ALA A CA
ATOM 2 N N . ALA A 1 1 ? 9.0 19.0 29.0 1.0 20.0 225 ALA A N
HETATM 3 C C1 . LIG A 2 2 ? 40.0 50.0 60.0 1.0 20.0 301 LIG A C1
"""


def check_structure_contract() -> None:
    document = structure.read_structure(FIXTURE)
    check(document.format == "pdb" and document.models == 1, "V05 固定 PDB 夹具格式与模型数")
    check(document.model_numbers == (1,), "V05 模型号保留")
    residues_a = structure.get_residues(document, model=1, chain="A", entity_type="polymer")
    residues_b = structure.get_residues(document, model=1, chain="B", entity_type="polymer")
    check(len(residues_a) == 274 and len(residues_b) == 274, "V05 两条聚合物链各 274 个残基")
    first, last = residues_a[0], residues_a[-1]
    check(
        (first.chain, first.number, first.icode, first.resname) == ("A", 225, "", "MET"),
        "V05 链 A 首个残基编号 225 MET 保留",
    )
    check(
        (last.chain, last.number, last.icode, last.resname) == ("A", 498, "", "GLN"),
        "V05 链 A 末个残基编号 498 GLN 保留",
    )
    ca = structure.select_atoms(
        document, model=1, chain="A", residues=[("A", "225", "")], atom_name="CA"
    )
    check(len(ca) == 1 and ca[0].index == 1, "V05 选择顺序与源对象索引一致")
    coords = structure.get_coordinates(ca)
    check(
        coords.shape == (1, 3)
        and abs(float(coords[0, 0]) - 20.513) < 1e-9
        and abs(float(coords[0, 1]) - 40.939) < 1e-9
        and abs(float(coords[0, 2]) - (-4.592)) < 1e-9,
        f"V05 CA 坐标独立预期一致：{coords.tolist()}",
    )
    sequences = structure.get_sequences(document, model=1)
    check(
        list(sequences) == ["A", "B"]
        and len(sequences["A"]) == 274
        and sequences["A"].startswith("MDPSS")
        and sequences["A"].endswith("ETMFQ"),
        "V05 一字母序列与链顺序保留",
    )
    missing = structure.get_missing_residues(document, model=1)
    check(
        missing["A"]
        == {
            "declared": 293,
            "observed": 274,
            "missing": 19,
            "status": "counted",
            "source": "entity_sequence",
        },
        f"V05 声明/观测/缺失分别记录：{missing['A']}",
    )
    ligands = structure.get_ligands(document, model=1)
    names = [(item.chain, item.number, item.resname) for item in ligands]
    check(
        len(ligands) == 8 and ("A", 201, "STI") in names and ("A", 401, "HOH") not in names,
        f"V05 配体保留且水不混入：{names}",
    )

    synthetic = structure.read_structure(SYNTHETIC_PDB, format="pdb", label="synthetic")
    check(synthetic.models == 2 and synthetic.model_numbers == (1, 2), "V05 多模型保留")
    model_one = [item for item in synthetic.residues if item.model == 1]
    ala = next(
        item for item in model_one if item.number == 100 and item.icode == "" and item.resname == "ALA"
    )
    check(ala.altlocs == ("A", "B"), f"V05 替代位置 A/B 保留：{ala.altlocs}")
    gly = next(item for item in model_one if item.icode == "A")
    check((gly.number, gly.icode, gly.resname) == (100, "A", "GLY"), "V05 插入码独立成键")
    alt_ca = structure.select_atoms(
        synthetic, model=1, chain="A", residues=[("A", "100", "")], atom_name="CA"
    )
    check(
        len(alt_ca) == 3 and {atom.altloc for atom in alt_ca} == {"", "A", "B"},
        f"V05 同残基两个替代位置与普通原子都保留：{len(alt_ca)}",
    )
    only_a = structure.select_atoms(
        synthetic, model=1, chain="A", atom_name="CA", altloc="A"
    )
    check(len(only_a) == 2, "V05 按 altloc 选择不合并其他构象")
    blank = next(
        residue for residue in model_one if residue.resname == "SER" and residue.icode == ""
    )
    blank_atom = structure.select_atoms(
        synthetic, model=1, residues=[("A", str(blank.number), "")], atom_name="CA"
    )[-1]
    check(blank_atom.coord is None, "V05 空白坐标列读成缺失而不是 0")
    try:
        structure.get_coordinates([blank_atom])
    except MissingCoordinateError as error:
        check("没有坐标" in str(error), f"V05 缺坐标明确抛错：{error}")
    else:
        raise AssertionError("V05 缺失坐标不能返回零坐标")
    missing_synthetic = structure.get_missing_residues(synthetic, model=1)
    check(
        missing_synthetic["A"]["missing"] is None
        and missing_synthetic["A"]["status"] == "unknown",
        f"V05 无 SEQRES 时缺失为未知而非 0：{missing_synthetic['A']}",
    )
    check(
        any(str(item.chain) == "A" for item in structure.get_ligands(synthetic, model=1)),
        "V05 合成配体保留",
    )

    cif = structure.read_structure(MINI_CIF, format="mmcif", label="mini.cif")
    check(cif.format == "mmcif" and cif.models == 1, "V05 mmCIF 格式识别")
    cif_poly = structure.get_residues(cif, model=1, entity_type="polymer")
    check(
        len(cif_poly) == 1
        and cif_poly[0].number == 225
        and cif_poly[0].label_seq == 1
        and cif_poly[0].resname == "ALA",
        f"V05 作者编号与标准编号同时保留：{cif_poly[0]}",
    )
    cif_lig = structure.get_ligands(cif, model=1)
    check(
        len(cif_lig) == 1 and cif_lig[0].resname == "LIG" and cif_lig[0].number == 301,
        "V05 mmCIF 非聚合物配体保留",
    )
    for bad in ("not a pdb", "ATOM      1  CA  ALA A 100      12.000\nEND\n"):
        try:
            structure.read_structure(bad, format="pdb", label="bad")
        except ScienceError as error:
            check(bool(str(error)), f"V05 损坏坐标明确报错：{str(error)[:40]}")
        else:
            raise AssertionError("V05 损坏坐标不能静默成功")
    try:
        structure.read_structure(FIXTURE, format="xyz")
    except ScienceError:
        pass
    else:
        raise AssertionError("V05 不支持的格式必须拒绝")


def check_geometry_and_selection() -> None:
    points = [(0, 0, 0), (3, 4, 0), (5, 0, 0), (0, 5, 0), (0, 5.001, 0), (3, 4, 0)]
    queries = [(0, 0, 0)]
    inclusive = geometry.neighbor_indices(points, queries, 5.0)
    strict = geometry.neighbor_indices(points, queries, 5.0, inclusive=False)
    check(
        inclusive[0].tolist() == [0, 1, 2, 3, 5],
        f"T2 边界 <=5.0 全部包含且重复点保留：{inclusive[0].tolist()}",
    )
    check(
        strict[0].tolist() == [0],
        f"T2 严格 <5.0 排除恰好 5.0 的边界点：{strict[0].tolist()}",
    )
    check(
        geometry.neighbor_indices(points, [], 5.0) == [],
        "T2 空查询返回空结果",
    )
    empty_reference = geometry.neighbor_indices([], [(0, 0, 0)], 5.0)
    check(
        len(empty_reference) == 1 and len(empty_reference[0]) == 0,
        "T2 空参考点集对每项查询返回空索引",
    )
    distances = geometry.minimum_distances(
        [(0, 0, 0), (3, 4, 0)], [(0, 0, 0), (1, 1, 0), (3, 4, 0)]
    )
    check(
        distances.shape == (3,)
        and distances[0] == 0.0
        and abs(float(distances[1]) - math.sqrt(2.0)) < 1e-12
        and distances[2] == 0.0,
        f"T2 最近距离与独立点积预期一致（埃）：{distances.tolist()}",
    )
    bounded = geometry.minimum_distances(
        [(0, 0, 0), (3, 4, 0)], [(10, 0, 0)], max_distance=4.9
    )
    check(math.isinf(float(bounded[0])), "T2 超出 max_distance 返回 inf 而不是 0")
    check(
        geometry.minimum_distances([[1, 1, 1]], []).shape == (0,),
        "T2 空查询返回空距离数组",
    )
    try:
        geometry.minimum_distances([], [(0, 0, 0)])
    except ScienceError:
        pass
    else:
        raise AssertionError("T2 空参考点集的最近距离未定义，不能返回 0")
    for bad_points, label in (
        ([(0, 0)], "二维点"),
        ([(float("nan"), 0, 0)], "非有限坐标"),
        ([(0, 0, 0)], "cutoff"),
    ):
        try:
            if label == "cutoff":
                geometry.neighbor_indices([(0, 0, 0)], bad_points, -1.0)
            else:
                geometry.neighbor_indices(bad_points, [(0, 0, 0)], 5.0)
        except ScienceError:
            pass
        else:
            raise AssertionError(f"T2 非法输入必须报错：{label}")


def check_mapping_contract() -> None:
    check(mapping.identity("ACDE", "ACDE") == (1.0, 1.0), "T3 相同序列同一性/覆盖度 1")
    check(mapping.identity("ACDE", "ACDF") == (0.75, 1.0), "T3 等长错配按较短长度算")
    check(mapping.identity("ACDEFG", "ACD") == (1.0, 0.5), "T3 截短覆盖度 3/6")
    check(mapping.identity("", "ACDE") == (0.0, 0.0), "T3 空序列同一性/覆盖度 0")
    check(
        mapping.same_protein(1.0, 208 / 394, floor=0.7, coverage_floor=0.5),
        "T3 208/394 截短构建体通过两道闸门",
    )
    check(
        not mapping.same_protein(0.356, 1.0, floor=0.7, coverage_floor=0.5),
        "T3 同家族不同蛋白被同一性剔除",
    )
    check(
        not mapping.same_protein(1.0, 0.15, floor=0.7, coverage_floor=0.5),
        "T3 仅覆盖 15% 的片段被覆盖度剔除",
    )
    pair = mapping.best_pair({"A": "ACDE", "B": "AAAA"}, {"X": "ACDE", "Y": "ACDF"})
    check(pair == ("A", "X", 1.0, 1.0), f"T3 best_pair 保留受体→候选方向：{pair}")
    reverse = mapping.best_pair({"X": "ACDE", "Y": "ACDF"}, {"A": "ACDE", "B": "AAAA"})
    check(
        reverse == ("X", "A", 1.0, 1.0),
        f"T3 反转输入后方向随之显式反转：{reverse}",
    )
    check(mapping.best_pair({}, {"X": "ACDE"}) is None, "T3 一侧无链返回 None")
    fixed = [
        ("A", "1", "", "ALA"),
        ("A", "1", "A", "GLY"),
        ("A", "2", "", "SER"),
        ("A", "3", "", "THR"),
    ]
    moving = [
        ("B", "11", "", "ALA"),
        ("B", "11", "A", "GLY"),
        ("B", "12", "", "SER"),
        ("B", "13", "", "THR"),
    ]
    pairs = mapping.residue_correspondence(fixed, moving)
    check(
        pairs
        == [
            (("A", "1", "", "ALA"), ("B", "11", "", "ALA")),
            (("A", "1", "A", "GLY"), ("B", "11", "A", "GLY")),
            (("A", "2", "", "SER"), ("B", "12", "", "SER")),
            (("A", "3", "", "THR"), ("B", "13", "", "THR")),
        ],
        f"T3 残基对应按序列比对并保留插入码/方向：{pairs}",
    )
    flipped = mapping.residue_correspondence(moving, fixed)
    check(
        flipped[0] == (moving[0], fixed[0]) and flipped[-1] == (moving[-1], fixed[-1]),
        "T3 对应方向由参数位置决定，不隐式交换",
    )
    check(mapping.residue_correspondence([], moving) == [], "T3 空侧对应为空")
    try:
        mapping.residue_correspondence([("A", "1")], moving)
    except ScienceError:
        pass
    else:
        raise AssertionError("T3 残基键缺字段应报错而非按编号猜")


def check_alignment_contract() -> None:
    rotation = [[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]]
    translation = [3.0, -2.0, 5.0]
    moving = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    fixed = alignment.apply_transform(rotation, translation, moving)
    check(
        fixed[1].tolist() == [3.0, -1.0, 5.0] and fixed[2].tolist() == [2.0, -2.0, 5.0],
        f"T7 行向量约定 X·Rᵀ+t 与手算一致：{fixed.tolist()}",
    )
    fit = alignment.kabsch(moving, fixed)
    check(fit.rmsd < 1e-12, f"T7 已知刚体变换恢复 RMSD≈0：{fit.rmsd}")
    check(
        max(
            abs(float(fit.rotation[i][j]) - rotation[i][j])
            for i in range(3)
            for j in range(3)
        )
        < 1e-12
        and max(abs(float(fit.translation[i]) - translation[i]) for i in range(3)) < 1e-12,
        "T7 恢复的旋转与平移与已知值一致",
    )
    inverse_rotation = [[rotation[j][i] for j in range(3)] for i in range(3)]
    inverse_translation = [
        -sum(inverse_rotation[i][j] * translation[j] for j in range(3))
        for i in range(3)
    ]
    inverse_fit = alignment.kabsch(fixed, moving)
    check(
        inverse_fit.rmsd < 1e-12
        and max(
            abs(float(inverse_fit.rotation[i][j]) - inverse_rotation[i][j])
            for i in range(3)
            for j in range(3)
        )
        < 1e-12
        and max(
            abs(float(inverse_fit.translation[i]) - inverse_translation[i])
            for i in range(3)
        )
        < 1e-12,
        "T7 反转 moving/fixed 得到逆变换而不是同一方向",
    )
    original = [row[:] for row in moving]
    alignment.apply_transform(rotation, translation, moving)
    check(moving == original, "T7 apply_transform 不修改输入数组")
    empty = alignment.apply_transform(rotation, translation, [])
    check(empty.shape == (0, 3), "T7 空点集返回 (0,3) 而不是编造变换值")
    mirror = [[-x, y, z] for x, y, z in moving]
    reflected = alignment.kabsch(moving, mirror)
    determinant = (
        reflected.rotation[0][0]
        * (reflected.rotation[1][1] * reflected.rotation[2][2] - reflected.rotation[1][2] * reflected.rotation[2][1])
        - reflected.rotation[0][1]
        * (reflected.rotation[1][0] * reflected.rotation[2][2] - reflected.rotation[1][2] * reflected.rotation[2][0])
        + reflected.rotation[0][2]
        * (reflected.rotation[1][0] * reflected.rotation[2][1] - reflected.rotation[1][1] * reflected.rotation[2][0])
    )
    check(
        abs(float(determinant) - 1.0) < 1e-9 and reflected.rmsd > 0.1,
        f"T7 反射夹具只能给真旋转与非零 RMSD，不冒充精确叠合：det={determinant} rmsd={reflected.rmsd}",
    )
    degenerate_cases = [
        ([[0, 0, 0], [1, 0, 0], [2, 0, 0]], [[0, 0, 0], [1, 0, 0], [2, 0, 0]], "共线三点"),
        ([[0, 0, 0], [0, 0, 0], [0, 0, 0]], [[0, 0, 0], [0, 0, 0], [0, 0, 0]], "重合三点"),
        ([[0, 0, 0], [1, 1, 0]], [[0, 0, 0], [1, 1, 0]], "少于三点"),
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], "形状不符"),
        ([[0, 0, 0], [1, 0, 0], [0, float("nan"), 0]], [[0, 0, 0], [1, 0, 0], [0, 1, 0]], "非有限坐标"),
    ]
    for left, right, label in degenerate_cases:
        try:
            alignment.kabsch(left, right)
        except ScienceError as error:
            check(bool(str(error)), f"T7 不可定义夹具拒绝给确定结论（{label}）：{str(error)[:50]}")
        else:
            raise AssertionError(f"T7 不可定义夹具必须报错：{label}")


def _clean_env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "PYTHONPATH", "LD_LIBRARY_PATH", "VIRTUAL_ENV", "PYTHONHOME",
        "PYTHONSTARTUP", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL",
    ):
        env.pop(key, None)
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_CACHE_HOME"] = str(home / ".cache")
    env["PIP_NO_INDEX"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _dependency_links(deps: Path) -> list[Path]:
    """只暴露独立安装所需的三个成熟库目录（不挂仓库根）。"""
    created: list[Path] = []
    candidates: list[tuple[str, list[str]]] = [
        ("numpy", ["numpy", "numpy.libs"]),
        ("scipy", ["scipy", "scipy.libs"]),
        ("gemmi", ["gemmi"]),
    ]
    for module_name, names in candidates:
        spec = importlib.util.find_spec(module_name)
        if spec is None:
            raise AssertionError(f"测试依赖 {module_name} 不可用，无法做 V05")
        if spec.submodule_search_locations:
            site = Path(list(spec.submodule_search_locations)[0]).parent
        else:
            site = Path(spec.origin).parent
        for name in names:
            source = site / name
            if not source.exists():
                continue
            target = deps / source.name
            if not target.exists():
                target.symlink_to(source.resolve(), target_is_directory=source.is_dir())
                created.append(target)
        if not any((deps / name).exists() for name in names):
            raise AssertionError(f"找不到 {module_name} 的包目录：{site}")
    return created


def _build_wheel(destination: Path) -> Path:
    spec = importlib.util.spec_from_file_location(
        "rt503_science_backend", ROOT / "science_dist" / "backend.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    name = module.build_wheel(str(destination))
    return destination / name


def check_independent_install() -> None:
    """V05：独立构建 wheel，在仓外空目录与独立 venv 中安装并读取固定夹具。"""
    base = Path(tempfile.mkdtemp(prefix="rt5-03-science-", dir=ROOT / ".probe" / "rt5-03"))
    try:
        wheel_dir = base / "wheel"
        wheel = _build_wheel(wheel_dir)
        check(wheel.is_file() and wheel.stat().st_size > 0, f"V05 独立 wheel 构建成功：{wheel.name}")
        venv = base / "venv"
        proc = subprocess.run(
            [sys.executable, "-m", "venv", str(venv)],
            capture_output=True,
            text=True,
            timeout=120,
            env=_clean_env(base / "home"),
        )
        check(proc.returncode == 0, f"V05 独立 venv 创建成功：{proc.stderr[-200:]}")
        python = venv / "bin" / "python"
        env = _clean_env(base / "home")
        install = subprocess.run(
            [str(python), "-m", "pip", "install", "--no-index", "--no-deps", str(wheel)],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            cwd=base,
        )
        check(
            install.returncode == 0 and "Successfully installed" in install.stdout,
            f"V05 离线安装 wheel 成功：{(install.stdout + install.stderr)[-300:]}",
        )
        empty = base / "empty-cwd"
        empty.mkdir(parents=True, exist_ok=True)
        home = base / "home"
        home.mkdir(parents=True, exist_ok=True)
        minimal_script = (
            "import importlib.util, sys\n"
            "import vsagent.science as s\n"
            "assert s.__version__ == '0.1.0'\n"
            "assert 'numpy' not in sys.modules and 'gemmi' not in sys.modules\n"
            "assert importlib.util.find_spec('vsagent.core') is None\n"
            "try:\n"
            "    s.get_missing_residues(s.read_structure('/nonexistent'))\n"
            "except s.DependencyUnavailable as error:\n"
            "    assert 'gemmi' in str(error)\n"
            "else:\n"
            "    raise AssertionError('缺 gemmi 应报 DependencyUnavailable')\n"
            "print('MINIMAL_OK', s.__file__)\n"
        )
        minimal = subprocess.run(
            [str(python), "-I", "-B", "-c", minimal_script],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            cwd=empty,
        )
        check(
            minimal.returncode == 0
            and "MINIMAL_OK" in minimal.stdout
            and str(venv).split("/")[-1] in minimal.stdout,
            f"V05 最小安装可导入且缺可选库报错不崩：{(minimal.stdout + minimal.stderr)[-300:]}",
        )
        check(
            list(empty.iterdir()) == [] and list(home.iterdir()) == [],
            "V05 最小导入不在工作目录或 HOME 产生配置文件",
        )
        deps = base / "deps"
        deps.mkdir(parents=True, exist_ok=True)
        _dependency_links(deps)
        site_packages = venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        (site_packages / "rt5_03_deps.pth").write_text(str(deps) + "\n", encoding="utf-8")
        fixture_copy = base / "fixed-fixture" / "1iep.pdb"
        fixture_copy.parent.mkdir(parents=True, exist_ok=True)
        fixture_copy.write_bytes(FIXTURE.read_bytes())
        ledger = base / "sentinel-ledger.json"
        ledger.write_text('{"entries": ["untouched"]}\n', encoding="utf-8")
        before = (ledger.read_bytes(), sorted(str(item) for item in empty.iterdir()))
        full_script = r'''
import hashlib, json, math, socket, sys
from pathlib import Path

class _NoNetwork:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("network access is forbidden in V05")

socket.socket = _NoNetwork
venv_root = Path(sys.argv[1]).resolve()
fixture = Path(sys.argv[2])
import numpy as np
import vsagent.science as s

assert Path(s.__file__).resolve().is_relative_to(venv_root)
assert "vsagent.core" not in sys.modules
doc = s.read_structure(fixture)
residues = s.get_residues(doc, model=1, chain="A", entity_type="polymer")
assert len(residues) == 274
assert (residues[0].number, residues[0].icode, residues[0].resname) == (225, "", "MET")
assert (residues[-1].number, residues[-1].icode, residues[-1].resname) == (498, "", "GLN")
ca = s.select_atoms(doc, model=1, chain="A", residues=[("A", "225", "")], atom_name="CA")
coord = s.get_coordinates(ca)[0]
assert np.allclose(coord, [20.513, 40.939, -4.592], atol=1e-6)
missing = s.get_missing_residues(doc, model=1)["A"]
assert missing == {"declared": 293, "observed": 274, "missing": 19,
                   "status": "counted", "source": "entity_sequence"}
ligands = s.get_ligands(doc, model=1)
assert len(ligands) == 8 and any(
    (item.chain, item.number, item.resname) == ("A", 201, "STI") for item in ligands
)
points = [(0, 0, 0), (3, 4, 0), (5, 0, 0), (0, 5, 0), (0, 5.001, 0), (3, 4, 0)]
assert s.neighbor_indices(points, [(0, 0, 0)], 5.0)[0].tolist() == [0, 1, 2, 3, 5]
assert s.neighbor_indices(points, [(0, 0, 0)], 5.0, inclusive=False)[0].tolist() == [0]
distance = s.minimum_distances([(0, 0, 0), (3, 4, 0)], [(1, 1, 0)])[0]
assert abs(float(distance) - math.sqrt(2.0)) < 1e-12
rotation = [[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]]
translation = [3.0, -2.0, 5.0]
moving = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
fixed = s.apply_transform(rotation, translation, moving)
fit = s.kabsch(moving, fixed)
assert fit.rmsd < 1e-12
assert np.allclose(fit.rotation, rotation, atol=1e-12)
assert np.allclose(fit.translation, translation, atol=1e-12)
print("V05_JSON:" + json.dumps({
    "version": s.__version__, "location": str(Path(s.__file__).resolve()),
    "chains": [residues[0].chain, residues[-1].chain],
    "ca": [round(float(v), 3) for v in coord],
    "missing": missing, "ligands": len(ligands),
    "kabsch_rmsd": fit.rmsd,
}))
'''
        full = subprocess.run(
            [str(python), "-I", "-B", "-c", full_script, str(venv), str(fixture_copy)],
            capture_output=True,
            text=True,
            timeout=90,
            env=env,
            cwd=empty,
        )
        output = full.stdout + full.stderr
        marker = next(
            (line for line in full.stdout.splitlines() if line.startswith("V05_JSON:")), ""
        )
        check(full.returncode == 0 and bool(marker), f"V05 独立安装运行通过：{output[-400:]}")
        payload = json.loads(marker.split(":", 1)[1])
        check(
            payload["version"] == "0.1.0" and Path(payload["location"]).is_relative_to(venv),
            f"V05 版本与导入位置来自独立安装：{payload}",
        )
        check(
            payload["ca"] == [20.513, 40.939, -4.592]
            and payload["missing"]["missing"] == 19
            and payload["ligands"] == 8
            and payload["kabsch_rmsd"] < 1e-12,
            f"V05 固定夹具编号与几何独立预期达标：{payload}",
        )
        check(
            ledger.read_bytes() == before[0]
            and sorted(str(item) for item in empty.iterdir()) == before[1]
            and list(home.iterdir()) == [],
            "V05 独立运行不修改登记表占位，也不创建工作区或 HOME 配置",
        )
    finally:
        shutil.rmtree(base, ignore_errors=True)


def check_reference_prompt() -> None:
    """产品参考文件主体来自任务书原文，附录只列已核验接口。"""
    target = ROOT / "dist" / "rules" / "references" / "structure_computing.md"
    body = (ROOT / "science_dist" / "reference_body.md").read_text(encoding="utf-8").strip()
    text = target.read_text(encoding="utf-8")
    check(text.startswith(body), "参考文件正文与 RT5-03 产品原文主体一致")
    manifest = json.loads(
        (ROOT / "science_dist" / "manifest.json").read_text(encoding="utf-8")
    )
    for item in manifest["api"]:
        head = item["signature"].split("(", 1)[0].strip()
        check(f"`{item['signature']}`" in text or head in text,
              f"参考附录列出已核验接口：{head}")
    check(
        "vsagent-science" in text and manifest["version"] in text
        and manifest["libraries"]["gemmi"]["version"] in text,
        "参考附录标出适配包与库版本",
    )
    check("write_structure" not in text, "未实现的候选不列为可调用能力")


def main() -> None:
    check_structure_contract()
    check_geometry_and_selection()
    check_mapping_contract()
    check_alignment_contract()
    check_reference_prompt()
    check_independent_install()
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")


if __name__ == "__main__":
    main()
