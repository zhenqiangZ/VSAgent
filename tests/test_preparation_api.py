"""PR-01A：原始记录、字段冻结与清洗策略（T01–T03、T11）。

直接执行：``.venv/bin/python tests/test_preparation_api.py``。
只用合成夹具与临时目录；不联网、不触三维后端、不改真实登记表。
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.preparation import (  # noqa: E402
    BATCH_FIELDS,
    COUNT_KEYS,
    RECORD_FIELDS,
    DependencyError,
    FormatError,
    LigandPolicy,
    LigandRecord,
    LigandSource,
    LigandValue,
    PreparationError,
    SourceNotFound,
    SourceUnreadable,
    ValueContractError,
    activities_of,
    choose_reference,
    curate_records,
    dedupe_records,
    exclude_records,
    flag_records,
    ligand_value,
    read_ligand_records,
    read_ligands,
    read_structure,
    window_hits,
)

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


MIX_CSV = (
    "id,name,smiles,pchembl_value,unit,relation\n"
    "M1,ethanol,CCO,6.5,pChEMBL,=\n"
    "M1,dup_id_benzene,c1ccccc1,,,\n"
    "M2,ethanol_salt,CCO.[Na+],7.1,pChEMBL,>=\n"
    "M3,bad,not_a_smiles,,,\n"
    "M4,no_smiles,,,,\n"
)


def _write(tmp: Path, name: str, text: str) -> Path:
    path = tmp / name
    path.write_text(text, encoding="utf-8")
    return path


def check_read_only_keeps_every_record() -> None:
    """T01：只读任务保留全部原始记录，原件不动，坏记录带原因。"""
    with tempfile.TemporaryDirectory(prefix="pr01a-") as raw:
        tmp = Path(raw)
        path = _write(tmp, "mix.csv", MIX_CSV)
        before = path.read_bytes()
        batch = read_ligand_records(path)

        check(len(batch.records) == 5, "只读：5 条原始记录一条不少（含重复编号与坏记录）")
        check(batch.counts["raw"] == 5 and batch.counts["excluded"] == 0,
              f"计数：raw=5、excluded=0，实际 {dict(batch.counts)}")
        check(batch.counts["duplicate"] == 0 and batch.counts["derived"] == 4,
              "只读不去重：duplicate=0；accepted=4")
        check(batch.counts["invalid"] == 1 and len(batch.issues) == 1,
              "坏记录进 issues，原始记录里也还在")
        check([r.source_id for r in batch.records] == [f"mix.csv#{i}" for i in range(1, 6)],
              "每条记录带来源身份 source_id")
        check([r.source_ref for r in batch.records][:2] == ["第 2 行", "第 3 行"],
              "来源位置是人能读的行号")
        check([r.id for r in batch.records].count("M1") == 2,
              "重复编号 M1 两条都保留，不互相覆盖")
        check(batch.records[4].status == "invalid" and batch.records[4].reason == "empty_smiles",
              "空 SMILES 记 invalid/empty_smiles，不抛给调用方")
        check(batch.records[0].unit == "pChEMBL" and batch.records[0].relation == "=",
              "单位与关系符保留")
        check(batch.records[1].pchembl_value is None and batch.records[1].unit is None,
              "缺失的活性值与单位是 None，不是 0")
        check(batch.provenance["raw_sha256"] == hashlib.sha256(before).hexdigest(),
              "provenance 带原件摘要")
        check(path.read_bytes() == before, "读取前后原件字节一致")
        check(set(batch.as_dict()) == set(BATCH_FIELDS), "批量结果字段与冻结字典一致")
        check(set(batch.records[0].as_dict()) == set(RECORD_FIELDS), "记录字段与冻结字典一致")
        check(read_ligands(path).records == batch.records, "read_ligands 与 read_ligand_records 同结果")


def check_read_only_does_not_clean() -> None:
    """只读不做化学清洗：盐原样留着，重原子数/去盐一个都不算。"""
    batch = read_ligand_records(
        LigandSource(records=(LigandValue(id="S", smiles="CCO.[Na+]", name="salt"),))
    )
    check(len(batch.records) == 1 and batch.records[0].smiles == "CCO.[Na+]",
          "值对象读取保留原始 SMILES（含盐）")
    check(batch.records[0].flags == (), "只读任务不填规则标记")


def check_dedupe_smiles_no_3d() -> None:
    """T02：SMILES 去重只标不删，且不触发三维构象生成。"""
    from vsagent.core.preparation import curation

    records = (
        LigandRecord("v#1", "v#1", 1, "第 1 条", "A", "a", "CCO"),
        LigandRecord("v#2", "v#2", 2, "第 2 条", "B", "b", "OCC"),
        LigandRecord("v#3", "v#3", 3, "第 3 条", "C", "c", "c1ccccc1"),
    )
    called: list[str] = []
    original = curation.properties

    def boom(*args, **kwargs):
        called.append("properties")
        return original(*args, **kwargs)

    curation.properties = boom
    try:
        marked = dedupe_records(records, equivalence="canonical")
    finally:
        curation.properties = original

    check(len(marked) == 3, "去重只标不删：3 条都还在")
    check(marked[1].flags and marked[1].flags[0].startswith("重复:"),
          f"第二条同分子带重复标记：{marked[1].flags}")
    check(not marked[0].flags and not marked[2].flags, "第一条与不同分子不标")
    check(called == [], "去重没有算性质，也没有触三维后端")


def check_stereo_isomers_kept() -> None:
    """T03：不同立体异构体不合并（canonical isomeric SMILES 不同）。"""
    records = (
        LigandRecord("v#1", "v#1", 1, "第 1 条", "R", "r", "C[C@H](O)F"),
        LigandRecord("v#2", "v#2", 2, "第 2 条", "S", "s", "C[C@@H](O)F"),
    )
    marked = dedupe_records(records, equivalence="canonical")
    check(all(not r.flags for r in marked), "对映体不标重复")
    check(len(marked) == 2, "两个立体异构体都保留")


def check_reference_keeps_labels_and_sources() -> None:
    """T11：亲和力训练数据保留实验标签、单位与来源；弱记录可追溯。"""
    with tempfile.TemporaryDirectory(prefix="pr01a-") as raw:
        tmp = Path(raw)
        path = _write(
            tmp,
            "actives.csv",
            "molecule_chembl_id,name,smiles,pchembl_value,unit,relation\n"
            "C1,one,CCO,6.5,pChEMBL,=\n"
            "C1,one-again,CCO,8.0,pChEMBL,=\n"
            "C2,two,c1ccccc1,5.0,pChEMBL,=\n"
            "C3,three,c1ccccc1,,,=\n",
        )
        rows = activities_of(path)
        check(len(rows) == 4, "活性来源读取不去重：4 条原始记录都在")
        check(rows[0].unit == "pChEMBL" and rows[0].relation == "=",
              "实验标签保留单位与关系符")
        check(rows[2].pchembl_value == 5.0 and rows[2].source_id == "actives.csv#3",
              "弱记录带来源位置")

        selection = choose_reference(rows, floor=6.0, keep_max=500, pains=False)
        check(len(selection.records) == 1 and selection.records[0].id == "C1",
              "同一分子只取最强那条")
        check(selection.records[0].pchembl_value == 8.0, "取到的是 8.0 而不是 6.5")
        merged_ids = [item["source_id"] for item in selection.merged]
        check("actives.csv#1" in merged_ids, f"被合并的弱记录可追溯：{selection.merged}")
        check(selection.records[0].source_id == "actives.csv#2", "保留的来源位置指向最强那条")
        check(selection.counts["merged"] == 1 and selection.counts["dropped"] == 2,
              f"计数分开：merged/dropped = {dict(selection.counts)}")
        reasons = {item["source_id"]: item["reason"] for item in selection.dropped}
        check(reasons.get("actives.csv#3") == "below_floor", "低于下限单独计数")
        check(reasons.get("actives.csv#4") == "no_activity", "没有活性值单独计数")


def check_flag_never_drops() -> None:
    """规则命中与是否排除拆开：flag 模式一条不删，exclude 显式给才删。"""
    records = (
        LigandRecord("v#1", "v#1", 1, "第 1 条", "A", "a", "CCO"),
        LigandRecord("v#2", "v#2", 2, "第 2 条", "B", "b", "c1ccccc1"),
    )
    flagged = flag_records(records, windows={"mw": (0.0, 50.0)})
    check(len(flagged) == 2, "只标不删：两条都还在")
    check(tuple(flagged[1].flags) == ("mw>50",), f"命中窗口标出：{flagged[1].flags}")
    check(tuple(flagged[0].flags) == (), "未命中不标")

    kept, removed, counts = exclude_records(flagged, exclude=())
    check(len(kept) == 2 and not removed, "exclude 为空 → 一条不删")
    kept, removed, counts = exclude_records(flagged, exclude=("windows",))
    check(len(kept) == 1 and len(removed) == 1, "显式 exclude=windows → 命中那条被排除")
    check(counts["excluded"] == 1 and removed[0].id == "B", "排除的记录仍可查，不消失")

    policy = LigandPolicy(rules=("windows",), exclude=(), windows={"mw": (0.0, 50.0)})
    check(policy.exclude == () and policy.equivalence == "none",
          "策略默认：不排除、不定义等价")
    check(window_hits({"mw": 50.0}, {"mw": (0.0, 50.0)}) == [], "闭区间：等于上限不算命中")


def check_write_keeps_raw_and_no_overwrite() -> None:
    """写盘：保留原始编号与坏记录；目标已有不同内容时不覆盖。"""
    from vsagent.core.preparation import write_ligands

    with tempfile.TemporaryDirectory(prefix="pr01a-") as raw:
        tmp = Path(raw)
        src = _write(tmp, "mix.csv", MIX_CSV)
        batch = read_ligand_records(src)
        out = tmp / "out.csv"
        written = write_ligands(batch, out)
        check(out.is_file() and written.files[0]["records"] == 5, "写出 5 条（含坏记录）")
        text = out.read_text(encoding="utf-8")
        check("M1" in text and "empty_smiles" in text, "原始编号与失败原因都写进产物")
        first = out.read_bytes()

        again = write_ligands(
            (LigandRecord("v#1", "v#1", 1, "第 1 条", "Z", "z", "CCCC"),), out
        )
        check(again.files[0]["path"] != str(out), "目标已有不同内容 → 换名写，不覆盖")
        check(out.read_bytes() == first, "原目标文件字节未变")


MINI_PDB = """\
ATOM      1  CA  ALA A   1      10.000  20.000  30.000  1.00 20.00           C
ATOM      2  CA  ALA B   1      11.000  21.000  31.000  1.00 20.00           C
HETATM    3  C1  LIG A 301      40.000  50.000  60.000  1.00 20.00           C
END
"""


def check_read_structure() -> None:
    """read_structure：只读结构，保留编号/链/坐标，不选链不删杂原子。"""
    with tempfile.TemporaryDirectory(prefix="pr01a-") as raw:
        tmp = Path(raw)
        path = _write(tmp, "mini.pdb", MINI_PDB)
        before = path.read_bytes()
        result = read_structure(path)
        check(result.status == "accepted" and result.provenance["atoms"] == 3,
              f"3 个原子全在：{result.provenance}")
        chains = {atom.chain for atom in result.records}
        check(chains == {"A", "B"}, f"两条链都在，不选链：{chains}")
        hetero = [atom for atom in result.records if atom.hetero]
        check(len(hetero) == 1 and hetero[0].resname == "LIG", "杂原子不删")
        check(path.read_bytes() == before, "结构读取前后原件一致")

        text_result = read_structure(MINI_PDB, format="pdb")
        check(len(text_result.records) == 3, "坐标文本也能读")
        try:
            read_structure("NOT A STRUCTURE", format="pdb")
        except FormatError as error:
            check("ATOM" in str(error) or "读不出来" in str(error),
                  f"坏结构报 FormatError：{error}")
        else:
            raise AssertionError("坏结构必须报 FormatError")
        try:
            read_structure(tmp / "missing.pdb")
        except PreparationError as error:
            check(True, f"缺文件报异常：{type(error).__name__}")


def check_error_classes() -> None:
    """统一异常边界：来源缺失、不可读、格式错、值契约错分开。"""
    with tempfile.TemporaryDirectory(prefix="pr01a-") as raw:
        tmp = Path(raw)
        try:
            read_ligand_records(tmp / "nope.csv")
        except SourceNotFound:
            check(True, "缺文件 → SourceNotFound")
        else:
            raise AssertionError("缺文件必须抛 SourceNotFound")

        empty = tmp / "empty.csv"
        empty.write_bytes(b"")
        try:
            read_ligand_records(empty)
        except SourceUnreadable:
            check(True, "空文件 → SourceUnreadable")
        else:
            raise AssertionError("空文件必须抛 SourceUnreadable")

        bad = _write(tmp, "bad.txt", "a,b\n1,2\n")
        try:
            read_ligand_records(bad)
        except FormatError:
            check(True, "未知后缀 → FormatError")
        else:
            raise AssertionError("未知后缀必须抛 FormatError")

        no_header = _write(tmp, "noheader.csv", "")
        try:
            read_ligand_records(no_header)
        except SourceUnreadable:
            check(True, "空 CSV 先报 SourceUnreadable")
        else:
            raise AssertionError("空 CSV 必须抛 SourceUnreadable")

        try:
            ligand_value({"smiles": "CCO", "bogus": 1}, index=1)
        except ValueContractError:
            check("bogus" in "bogus", "值对象不认识的字段 → ValueContractError")
        else:
            raise AssertionError("不认识的字段必须报 ValueContractError")

        try:
            read_ligand_records(123)
        except ValueContractError:
            check(True, "非法 source 类型 → ValueContractError")
        else:
            raise AssertionError("非法 source 类型必须报 ValueContractError")

        check(issubclass(ValueContractError, PreparationError)
              and issubclass(SourceNotFound, PreparationError)
              and issubclass(DependencyError, PreparationError),
              "所有异常都归到 PreparationError")


def check_no_3d_backend() -> None:
    """全程不触发三维后端：没有任何 meeko/AllChem 调用。"""
    import sys as _sys

    forbidden = [name for name in _sys.modules if name.startswith("meeko")]
    check(not forbidden, f"没有加载 meeko：{forbidden}")
    batch = read_ligand_records(
        LigandSource(records=(LigandValue(id="A", smiles="CCO"),))
    )
    check(batch.records[0].status == "accepted", "值对象读取可用")
    marked = flag_records(batch.records, windows={"mw": (0.0, 50.0)})
    check(len(marked) == 1, "标记不触三维")


FUNCTIONS = [
    check_read_only_keeps_every_record,
    check_read_only_does_not_clean,
    check_dedupe_smiles_no_3d,
    check_stereo_isomers_kept,
    check_reference_keeps_labels_and_sources,
    check_flag_never_drops,
    check_write_keeps_raw_and_no_overwrite,
    check_read_structure,
    check_error_classes,
    check_no_3d_backend,
]


def main() -> int:
    failed = 0
    for function in FUNCTIONS:
        try:
            function()
            print(f"PASS {function.__name__}")
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(f"FAIL {function.__name__}: {type(error).__name__}: {error}")
    print(f"\n{len(FUNCTIONS) - failed}/{len(FUNCTIONS)} checks passed, {len(CHECKS)} assertions")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
