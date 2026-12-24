"""PR-01C 专用测试：受体结构选择、提取、产物写入与验证。

入口：``.venv/bin/python tests/test_preparation_receptor.py``
只使用合成 PDB 与隔离临时目录，不联网、不调用真实付费服务、不写真实登记表。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP_HOME = tempfile.mkdtemp(prefix="pr01c-home-")
os.environ["HOME"] = TMP_HOME
os.environ["USERPROFILE"] = TMP_HOME

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def _atom(record: str, serial: int, name: str, resname: str, chain: str,
          number: int, x: float, y: float, z: float, element: str) -> str:
    return (
        f"{record:<6}{serial:>5} {name:<4} {resname:>3} {chain}{number:>4}    "
        f"{x:>8.3f}{y:>8.3f}{z:>8.3f}  1.00 20.00          {element:>2}"
    )


def _pdb_text() -> str:
    lines = [
        "HEADER    TEST STRUCTURE                          01-JAN-00   1ABC",
        "TITLE     SYNTHETIC RECEPTOR",
        "REMARK   2 RESOLUTION.    2.00 ANGSTROM.",
        _atom("ATOM", 1, "N", "GLU", "A", 1, 0.0, 0.0, 0.0, "N"),
        _atom("ATOM", 2, "CA", "GLU", "A", 1, 1.5, 0.0, 0.0, "C"),
        _atom("ATOM", 3, "C", "GLU", "A", 1, 2.5, 0.0, 0.0, "C"),
        _atom("ATOM", 4, "N", "GLY", "B", 1, 20.0, 0.0, 0.0, "N"),
        _atom("ATOM", 5, "CA", "GLY", "B", 1, 21.5, 0.0, 0.0, "C"),
        _atom("HETATM", 6, "O", "HOH", "A", 101, 5.0, 5.0, 5.0, "O"),
        _atom("HETATM", 7, "ZN", "ZN", "A", 201, 6.0, 6.0, 6.0, "ZN"),
        _atom("HETATM", 8, "C1", "LIG", "A", 301, 10.0, 0.0, 0.0, "C"),
        _atom("HETATM", 9, "C2", "LIG", "A", 301, 11.5, 0.0, 0.0, "C"),
        _atom("HETATM", 10, "C3", "LIG", "A", 301, 11.5, 1.5, 0.0, "C"),
        _atom("HETATM", 11, "S", "SO4", "A", 401, 15.0, 15.0, 15.0, "S"),
        "CONECT    8    9",
        "CONECT    9   10",
        "END",
    ]
    return "\n".join(lines) + "\n"


def _write_pdb(directory: Path) -> Path:
    path = directory / "1abc.pdb"
    path.write_text(_pdb_text(), encoding="utf-8")
    return path


def _fake_param(pdbqt: str | None = None):
    from vsagent.core.preparation import receptor as R
    return R.Parameterization(
        pdbqt=pdbqt or (
            "ATOM      1  N   GLU A   1       0.000   0.000   0.000  1.00  0.00           N\n"
            "ROOT\nENDROOT\nTORSDOF 0\n"
        ),
        atoms=1,
        monomers=1,
        ignored=(),
        residues_with_added_h=0,
        residues_with_excess_h=(),
        excess_bonds=(),
        chosen_by_fewest_missing_h=(),
    )


def test_select_chains_only() -> None:
    """单独选链不运行参数化、不写盘。"""
    from vsagent.core.preparation import receptor as R

    work = Path(tempfile.mkdtemp(prefix="pr01c-sel-"))
    original = R.parameterize
    def forbidden(*args, **kwargs):
        raise AssertionError("单独选链不应调用 parameterize")
    try:
        R.parameterize = forbidden
        source = _write_pdb(work)
        before = sorted(item.name for item in work.iterdir())
        for bad in ([], [""]):
            try:
                R.select_chains(source, bad)
                check(False, "多链未指定时应拒绝")
            except R.ValueContractError:
                check(True, "多链未指定时给出明确拒绝")
        check(R.select_chains(source, ["A"]) == ("A",), "单独选链 A 成功")
        check(R.select_chains(source, "all") == ("A", "B"), "all 选中全部链")
        try:
            R.select_chains(source, ["Z"])
            check(False, "未知链应拒绝")
        except R.ValueContractError as error:
            check("没有链" in str(error), "未知链错误信息明确")
        check(sorted(item.name for item in work.iterdir()) == before, "选链没有写盘")
    finally:
        R.parameterize = original
        shutil.rmtree(work, ignore_errors=True)


def test_build_identity_and_keep_hetero() -> None:
    """构建分离选择与提取，保留身份映射、配体坐标与指定金属。"""
    from vsagent.core.preparation import receptor as R

    work = Path(tempfile.mkdtemp(prefix="pr01c-build-"))
    try:
        source = _write_pdb(work)
        before = source.read_bytes()
        built = R.build_receptor(
            source,
            chain="A",
            ligand="LIG:A:301",
            keep_hetero="ZN",
            padding=4.0,
        )
        check(built.plan.chains == ("A",), "构建使用选定链")
        check("ZN" in built.plan.keep_hetero, "保留指定金属/辅因子")
        check("HETATM    7" in built.text or " ZN " in built.text, "保留的 ZN 在 receptor 文本里")
        check("LIG" not in built.text, "共晶配体已从受体文本移除")
        check("HOH" not in built.text, "水已从受体文本移除")
        check("LIG" in built.ligand_text, "共晶配体单独提取")
        check("10.000" in built.ligand_text and "11.500" in built.ligand_text,
              "共晶配体坐标原样保留")
        check(len(built.plan.chains) == 1 and built.plan.box_source.startswith("共晶配体"),
              "盒子来自共晶配体")
        center, size = built.plan.box
        check(abs(center[0] - 10.75) < 1e-6 and abs(size[0] - 9.5) < 1e-6,
              "盒子由配体坐标加 padding 计算")
        statuses = {item.status for item in built.identity_map}
        check({"kept", "ligand", "water_removed", "hetero_removed", "chain_removed"} <= statuses,
              "身份映射覆盖保留/配体/水/杂原子/去链")
        check(all(item.output_index is not None for item in built.identity_map
                  if item.status in ("kept", "ligand")), "保留原子有输出位置映射")
        check(source.read_bytes() == before, "构建不修改来源文件")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_build_explicit_box_whole_and_errors() -> None:
    from vsagent.core.preparation import receptor as R

    work = Path(tempfile.mkdtemp(prefix="pr01c-box-"))
    try:
        source = _write_pdb(work)
        built = R.build_receptor(
            source,
            chain="A",
            ligand="none",
            box_center="0,0,0",
            box_size="20,20,20",
        )
        check(built.ligand_text == "" and built.plan.ligand is None, "ligand=none 不提取配体")
        check(built.plan.box == ((0.0, 0.0, 0.0), (20.0, 20.0, 20.0)), "显式盒子生效")
        check(built.plan.box_source == "显式给出", "显式盒子来源")
        whole = R.build_receptor(source, chain="A", ligand="whole")
        check(whole.plan.box_source.startswith("整份受体"), "whole 盲对接盒子可用")
        for kwargs, label in (
            ({"method": "unknown"}, "未知参数化方法明确拒绝"),
            ({"ligand": "none", "box_center": "0,0,0"}, "盒子必须成对给"),
            ({"ligand": "none", "box_center": "0,0,0", "box_size": "20,0,20"}, "零边长拒绝"),
        ):
            try:
                R.build_receptor(source, chain="A", **kwargs)
                check(False, label)
            except R.ValueContractError:
                check(True, label)
        try:
            R.build_receptor(source, chain="A", ligand="NOPE")
            check(False, "不存在的配体应拒绝")
        except R.ValueContractError:
            check(True, "不存在的配体给出明确拒绝")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_prepare_combination_with_fake_parameterizer() -> None:
    from vsagent.core.preparation import receptor as R

    work = Path(tempfile.mkdtemp(prefix="pr01c-prep-"))
    try:
        source = _write_pdb(work)
        calls = []
        def fake(text: str, relax: bool):
            calls.append((text, relax))
            return _fake_param()
        prepared = R.prepare_receptor(
            source,
            chain="A",
            ligand="LIG:A:301",
            keep_hetero="ZN",
            parameterizer=fake,
        )
        check(len(calls) == 1 and calls[0][1] is False, "标准组合调用一次参数化")
        check("ROOT" in prepared.pdbqt, "标准组合返回参数化 PDBQT")
        check(prepared.build.plan.ligand is not None, "标准组合保留结构构建结果")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _write_product(work: Path, *, with_ligand: bool) -> tuple[Path, object]:
    from vsagent.core.preparation import products as P
    from vsagent.core.preparation import receptor as R

    source = _write_pdb(work)
    built = R.build_receptor(
        source,
        chain="A",
        ligand="LIG:A:301" if with_ligand else "none",
        keep_hetero="ZN",
        **({} if with_ligand else {"box_center": "0,0,0", "box_size": "20,20,20"}),
    )
    params = built.plan.params(source_fingerprint="fp-1abc", meeko_version="test-meeko")
    product, reused = P.product_dir(
        work / "products", "1abc", built.plan.chains, "abc12345", params
    )
    check(not reused, "首次产物目录不是复用")
    written = P.write_receptor_product(
        product,
        build=built,
        parameterization=_fake_param(),
        source={
            "handle": "receptor#1",
            "summary": "1ABC",
            "fingerprint": "fp-1abc",
            "stage": "raw",
            "frame": "1ABC:A",
        },
        params=params,
    )
    check(written["ok"] and len(written["files"]) >= 5, "产物文件写入完整")
    return product, built


def test_products_write_and_validate() -> None:
    from vsagent.core.preparation import products as P
    from vsagent.core.preparation import validation as V

    work = Path(tempfile.mkdtemp(prefix="pr01c-prod-"))
    try:
        product, built = _write_product(work, with_ligand=True)
        check(P.has_product(product), "产物目录通过 has_product")
        before = sorted((item.name, item.stat().st_size) for item in product.iterdir())
        result = V.validate_product(
            product,
            expected_frame="1ABC:A",
            expected_source_fingerprint="fp-1abc",
            source_handle="receptor#1",
        )
        check(result.ok, f"完整受体产物通过验证：{result.missing}")
        check(result.applicable["docking"].ok, "docking 下游适用")
        check(result.applicable["affinity"].ok, "affinity 下游适用")
        check(result.applicable["redock"].ok, "redock 保留共晶配体适用")
        check(result.counts["ligand_atoms"] == 3, "验证计数识别配体原子")
        check(result.metadata["pdb_file"] == "receptor.pdb", "验证返回消费者元数据")
        after = sorted((item.name, item.stat().st_size) for item in product.iterdir())
        check(before == after, "验证器无写盘或登记副作用")
        try:
            V.validate_product(product, downstream="unknown")
            check(False, "未知下游应拒绝")
        except ValueError as error:
            check("不支持的下游" in str(error), "未知下游错误明确")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_validation_incomplete_conflict_and_legacy() -> None:
    from vsagent.core.preparation import validation as V

    work = Path(tempfile.mkdtemp(prefix="pr01c-val-"))
    try:
        product, _ = _write_product(work, with_ligand=False)
        result = V.validate_product(product)
        check(result.ok, "仅受体产物通过基础验证")
        check(result.applicable["docking"].ok, "仅受体产物可作 docking 输入")
        check(not result.applicable["redock"].ok and "配体" in result.applicable["redock"].reason,
              "无配体时 redock 明确缺项")
        check(not V.validate_product(product, require_ligand=True).ok,
              "要求配体时缺配体不能通过")

        # 坐标系冲突
        conflict = V.validate_product(
            product, expected_frame="OTHER:A", expected_source_fingerprint="other"
        )
        codes = {issue.code for issue in conflict.issues}
        check(not conflict.ok and "frame_mismatch" in codes, "坐标参照冲突被拒")
        check("source_fingerprint_mismatch" in codes, "来源结构指纹冲突被拒")

        # 不完整产物：删除 PDBQT
        incomplete = work / "incomplete"
        shutil.copytree(product, incomplete)
        (incomplete / "receptor.pdbqt").unlink()
        bad = V.validate_product(incomplete)
        check(not bad.ok and "pdbqt_missing" in {issue.code for issue in bad.issues},
              "不完整产物给出明确缺项")
        check(not bad.applicable["docking"].ok, "不完整产物不适用于 docking")

        # 旧格式兼容：没有 report/params 但核心文件合法
        legacy = work / "legacy"
        shutil.copytree(product, legacy)
        (legacy / "report.json").unlink()
        (legacy / "params.json").unlink()
        old = V.validate_product(legacy)
        check(old.ok, f"旧格式合法核心产物仍可读：{old.missing}")
        check(old.applicable["docking"].ok, "旧格式产物 docking 适用")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> None:
    test_select_chains_only()
    test_build_identity_and_keep_hetero()
    test_build_explicit_box_whole_and_errors()
    test_prepare_combination_with_fake_parameterizer()
    test_products_write_and_validate()
    test_validation_incomplete_conflict_and_legacy()
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
    shutil.rmtree(TMP_HOME, ignore_errors=True)


if __name__ == "__main__":
    main()
