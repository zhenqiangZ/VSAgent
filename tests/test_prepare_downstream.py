"""PR-02B 专用测试：下游消费者读取契约（直接执行脚本）。

覆盖：T10 自定义程序生成的对接输入可被 Docking 读取；T11 亲和力训练数据保留标签/单位/来源；
T12 重对接参考共晶配体与坐标；T13 错误坐标系被阻止；T19 历史产物仍可读。
入口：.venv/bin/python tests/test_prepare_downstream.py（隔离 HOME、临时登记表）。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VSA_SAR", "off")

from vsagent.core.agent.domain import downstream  # noqa: E402
from vsagent.core.agent.domain import docking as docking_module  # noqa: E402
from vsagent.core.agent.domain import affinity as affinity_module  # noqa: E402
from vsagent.core.agent.domain import finetune as finetune_module  # noqa: E402
from vsagent.core.agent.domain import screen as screen_module  # noqa: E402
from vsagent.core.agent.domain import admet as admet_module  # noqa: E402
from vsagent.core.agent.domain import sar as sar_module  # noqa: E402
from vsagent.core.agent.domain import pharmacophore as pharmacophore_module  # noqa: E402
from vsagent.core.agent.domain import mechanism_report as mechanism_module  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.tools import ToolError  # noqa: E402

CHECKS: list[tuple[str, callable]] = []


def check(name):
    def wrap(fn):
        CHECKS.append((name, fn))
        return fn
    return wrap


PDBQT = (
    "ATOM      1  C   UNL     1       0.000   0.000   0.000  1.00  0.00     0.000 C\n"
    "ATOM      2  C   UNL     1       1.500   0.000   0.000  1.00  0.00     0.000 C\n"
)
PDB = "ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00  0.00           C\n"
LIGAND_PDB = "HETATM    1  C1  LIG A 900       1.000   2.000   3.000  1.00  0.00           C\n"
BOX = "center_x = 1.0\ncenter_y = 2.0\ncenter_z = 3.0\nsize_x = 10.0\nsize_y = 10.0\nsize_z = 10.0\n"


def work() -> Path:
    return Path(tempfile.mkdtemp(prefix="vsagent-pr02b-"))


def receptor(root: Path, **meta) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "receptor.pdb").write_text(PDB, encoding="utf-8")
    (root / "receptor.pdbqt").write_text(PDBQT, encoding="utf-8")
    (root / "ligand.pdb").write_text(LIGAND_PDB, encoding="utf-8")
    (root / "box.txt").write_text(BOX, encoding="utf-8")
    return root


def prepared_ligands(root: Path, rels: list[tuple[str, str]], **extra) -> Path:
    (root / "ligands").mkdir(parents=True, exist_ok=True)
    records = []
    for identifier, rel in rels:
        if rel and not rel.startswith("/") and ".." not in rel:
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(PDBQT, encoding="utf-8")
        records.append({"id": identifier, "name": identifier, "smiles": "CCO",
                        "heavy_atoms": 2, "quality_status": "ok", "status": "ok",
                        "pdbqt": rel})
    manifest = {"schema_version": 1, "kind": "ligandset", "stage": "prepared",
                "tool": "prepare_ligands", "engine": {"name": "meeko"},
                "params": {"seed": 42}, "params_fingerprint": "fp",
                "counts": {"selected": len(records)}, "records": records, **extra}
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


@check("T10 对接输入：新旧两套合法文件均可读，越界/缺文件/无记录被拒")
def test_docking_inputs() -> None:
    w = work()
    ledger = SessionLedger(session_id="s", snapshot_path=w / "ledger.json")
    r = ledger.add("receptor", path=receptor(w / "rec"), meta={
        "stage": "prepared", "pdb_file": "receptor.pdb", "pdbqt_file": "receptor.pdbqt",
        "ligand_file": "ligand.pdb", "box_file": "box.txt", "frame": "X:A"})
    pdbqt, box = docking_module._receptor_inputs(r)
    assert pdbqt.name == "receptor.pdbqt" and box.center == (1.0, 2.0, 3.0), (pdbqt, box)
    # 旧产物：pdbqt 裸文件名 + meta.pdbqt_dir 存在，不能被再拼一层
    nested = prepared_ligands(w / "nested", [("L1", "ligands/L1.pdbqt")], pdbqt_dir="ligands")
    e = ledger.add("ligandset", path=nested, meta={"kind": "ligandset", "stage": "prepared",
                                                  "pdbqt_dir": "ligands"})
    recs, inv = docking_module._ligand_records(e)
    assert len(recs) == 1 and recs[0]["source"].name == "L1.pdbqt", recs
    assert inv == {"known": ["L1"], "unusable": []}, inv
    # 历史产物：pdbqt 为裸文件名（无 ligands/ 前缀）仍可读
    legacy = prepared_ligands(w / "legacy", [("L2", "L2.pdbqt")])
    e2 = ledger.add("ligandset", path=legacy, meta={"kind": "ligandset", "stage": "prepared"})
    recs2, _ = docking_module._ligand_records(e2)
    assert len(recs2) == 1 and recs2[0]["id"] == "L2"
    # 越界与缺文件
    outside = prepared_ligands(w / "outside", [("L3", "../escape.pdbqt"), ("L4", "/etc/passwd"),
                                               ("L5", "ligands/missing.pdbqt")])
    e3 = ledger.add("ligandset", path=outside, meta={"kind": "ligandset", "stage": "prepared"})
    recs3, inv3 = docking_module._ligand_records(e3)
    assert [r["id"] for r in recs3] == ["L5"], recs3
    assert inv3["unusable"] == ["L3", "L4"], inv3
    try:
        downstream.resolve_product_path(outside, "ligands/missing.pdbqt")
    except downstream.ReadProblem as problem:
        assert problem.code == downstream.FILE_MISSING
    # 无有效记录
    empty = prepared_ligands(w / "empty", [("L6", "")])
    e4 = ledger.add("ligandset", path=empty, meta={"kind": "ligandset", "stage": "prepared"})
    recs4, inv4 = docking_module._ligand_records(e4)
    assert recs4 == [] and inv4["unusable"] == ["L6"]
    # stage 不对（manifest 不是 prepared）
    wrong = prepared_ligands(w / "wrong", [("L7", "ligands/L7.pdbqt")])
    m = json.loads((wrong / "manifest.json").read_text())
    m["stage"] = "raw"
    (wrong / "manifest.json").write_text(json.dumps(m))
    e5 = ledger.add("ligandset", path=wrong, meta={"kind": "ligandset", "stage": "prepared"})
    try:
        docking_module._ligand_records(e5)
    except ToolError as error:
        assert "有效记录" in str(error), str(error)
    else:
        raise AssertionError("manifest stage 不是 prepared 也应拒绝")


@check("T11 训练数据：保留 pChEMBL 标签、单位与来源；缺列返回空表")
def test_training_labels() -> None:
    w = work()
    table = w / "actives.csv"
    header = ("molecule_chembl_id,molecule_pref_name,smiles,pchembl_value,unit,relation,"
              "source_id,record_id,standard_type,standard_units,assay_type,standard_relation\n")
    rows = "".join(
        f"C{i},M{i},{smi},{pk},pChEMBL,=,chembl/actives#{i},r{i},Ki,nM,B,=\n"
        for i, (smi, pk) in enumerate([("CCO", 6.5), ("c1ccccc1", 7.1), ("CCN", 5.9)], 1)
    )
    table.write_text(header + rows, encoding="utf-8")
    got = finetune_module.read_actives(table)
    assert len(got) == 3 and got[0]["id"] == "C1" and got[0]["pchembl"] == 6.5, got
    assert got[0]["unit"] == "pChEMBL" and got[0]["source_id"] == "chembl/actives#1"
    assert got[0]["relation"] == "="
    # 目录布局：ligands.csv
    d = w / "set"
    d.mkdir()
    shutil.copy(table, d / "ligands.csv")
    assert len(finetune_module.read_actives(d)) == 3
    # 缺 pchembl_value 列 → 空表（由调用方提示）
    bare = w / "bare.csv"
    bare.write_text("id,name,smiles\nL1,a,CCO\n", encoding="utf-8")
    assert finetune_module.read_actives(bare) == []
    # 单位/类型不对 → 明确报错
    bad = w / "bad.csv"
    bad.write_text(header.replace("standard_units,", "x,") + "C1,M1,CCO,6.5,pChEMBL,=,s,r,nM,nM,B,=\n",
                   encoding="utf-8")
    try:
        finetune_module.read_actives(bad)
    except ValueError as error:
        assert "Ki" in str(error)
    else:
        raise AssertionError("非 Ki 单位应报错")


@check("T12 重对接参考：共晶配体坐标保留，两条路线仍可用")
def test_reference_routes() -> None:
    w = work()
    ledger = SessionLedger(session_id="s", snapshot_path=w / "ledger.json")
    r = ledger.add("receptor", path=receptor(w / "rec"), fingerprint="fp-rec",
                   meta={"stage": "prepared", "pdb_file": "receptor.pdb", "ligand_file": "ligand.pdb",
                         "box_file": "box.txt", "frame": "X:A"}, frame="X:A")
    inputs = finetune_module._receptor_inputs(ledger, r)
    assert inputs.ligand_coords == ((1.0, 2.0, 3.0),), inputs
    assert inputs.size is None and inputs.center == (1.0, 2.0, 3.0)
    # 显式口袋路线
    fp = str(r.fingerprint)
    pocket = ledger.add("artifact", path=w / "pocket", meta={
        "kind": "pocket", "center": [1.0, 2.0, 3.0], "size": [8.0, 8.0, 8.0],
        "source_structure_fingerprint": fp}, parents=[r.handle], frame="X:A")
    inputs2 = finetune_module._receptor_inputs(ledger, r, pocket)
    assert inputs2.size == (8.0, 8.0, 8.0) and not inputs2.ligand_coords
    # 缺共晶配体且不给口袋 → 拒绝
    r2 = ledger.add("receptor", path=receptor(w / "rec2"), meta={
        "stage": "prepared", "pdb_file": "receptor.pdb", "box_file": "box.txt"}, frame="Y:A")
    try:
        finetune_module._receptor_inputs(ledger, r2)
    except ToolError as error:
        assert "共晶配体" in str(error)
    else:
        raise AssertionError("缺共晶配体应拒绝")


@check("T13 坐标系：frame/来源结构不一致的口袋被拒，一致则通过")
def test_coordinates() -> None:
    w = work()
    ledger = SessionLedger(session_id="s", snapshot_path=w / "ledger.json")
    r = ledger.add("receptor", path=receptor(w / "rec"), fingerprint="fp-rec",
                   meta={"stage": "prepared", "pdb_file": "receptor.pdb", "box_file": "box.txt",
                         "frame": "X:A"}, frame="X:A")
    good = ledger.add("artifact", path=w / "p1", meta={
        "kind": "pocket", "center": [1.0, 2.0, 3.0], "size": [8.0, 8.0, 8.0],
        "source_structure_fingerprint": "fp-rec"}, parents=[r.handle], frame="X:A")
    bad_frame = ledger.add("artifact", path=w / "p2", meta={
        "kind": "pocket", "center": [1.0, 2.0, 3.0], "size": [8.0, 8.0, 8.0],
        "source_structure_fingerprint": "fp-rec"}, parents=[r.handle], frame="Z:B")
    bad_src = ledger.add("artifact", path=w / "p3", meta={
        "kind": "pocket", "center": [1.0, 2.0, 3.0], "size": [8.0, 8.0, 8.0],
        "source_structure_fingerprint": "other"}, parents=[r.handle], frame="X:A")
    from vsagent.core.agent.domain.compatibility import check_pocket_receptor
    assert check_pocket_receptor(ledger, good, r).ok
    assert not check_pocket_receptor(ledger, bad_frame, r).ok
    assert not check_pocket_receptor(ledger, bad_src, r).ok
    # 错误坐标：box 非有限数 → 报错
    (w / "rec" / "box.txt").write_text(BOX.replace("center_x = 1.0", "center_x = nan"))
    try:
        docking_module._receptor_inputs(r)
    except ToolError as error:
        assert "搜索空间" in str(error) or "NaN" in str(error), str(error)
    else:
        raise AssertionError("NaN 坐标应拒绝")


@check("T19 历史产物：旧 pdbqt 相对路径与旧 affinity 对接产物仍可读")
def test_historical() -> None:
    w = work()
    ledger = SessionLedger(session_id="s", snapshot_path=w / "ledger.json")
    # 旧 prepared 目录：records 里 pdbqt 是裸文件名
    old = prepared_ligands(w / "old", [("L1", "L1.pdbqt")])
    e = ledger.add("ligandset", path=old, meta={"kind": "ligandset", "stage": "prepared"})
    assert [r["id"] for r in affinity_module._ligand_records(e)[1]] == ["L1"]
    assert [r["id"] for r in screen_module._prepared_records(e)[0]] == ["L1"]
    # 兼容对接结果：pose_pdbqt
    docked = w / "dock"
    (docked / "poses").mkdir(parents=True)
    (docked / "poses" / "L1.pdbqt").write_text(PDBQT)
    (docked / "manifest.json").write_text(json.dumps({
        "kind": "docking", "results": [{"id": "L1", "status": "ok", "smiles": "CCO",
                                         "pose_pdbqt": "poses/L1.pdbqt", "score": -7.1}]}))
    d = ledger.add("artifact", path=docked, meta={"kind": "docking"})
    kind, recs = affinity_module._ligand_records(d)
    assert kind == "docking" and recs[0]["path"].endswith("poses/L1.pdbqt"), recs
    assert downstream.read_ligand_records(d, kind="docking").records[0]["score"] == -7.1
    # 历史 ligands.csv（带 id/name/smiles）仍可被 ADMET/SAR 读取
    old_dir = w / "oldset"
    old_dir.mkdir()
    (old_dir / "ligands.csv").write_text(
        "id,name,smiles,input_smiles,heavy_atoms,pchembl_value,source_index\n"
        "L1,L1,CCO,CCO,3,,1\nL2,L2,c1ccccc1,c1ccccc1,6,,2\n", encoding="utf-8")
    o = ledger.add("ligandset", path=old_dir, meta={"kind": "ligandset", "stage": "raw"})
    assert len(admet_module.downstream.read_ligand_records(o, kind="ligandset").records) == 2
    assert len(sar_module._ligand_table(o)) == 2
    assert mechanism_module._ligand_ids(o) == {"L1", "L2"}


@check("契约：规范相对路径解析、越界拒绝、缺项类别")
def test_contract_paths() -> None:
    w = work()
    root = w / "prod"
    (root / "ligands").mkdir(parents=True)
    (root / "ligands" / "a.pdbqt").write_text(PDBQT)
    (w / "escape.pdbqt").write_text(PDBQT)
    (root / "ligands" / "link.pdbqt").symlink_to(w / "escape.pdbqt")
    ok = downstream.resolve_product_path(root, "ligands/a.pdbqt")
    assert ok == (root / "ligands" / "a.pdbqt").resolve()
    assert downstream.resolve_product_path(root, "ligands/a.pdbqt").name == "a.pdbqt"
    for bad, code in (("../escape.pdbqt", downstream.PATH_ESCAPES),
                      ("ligands/../../escape.pdbqt", downstream.PATH_ESCAPES),
                      ("/etc/passwd", downstream.PATH_ESCAPES),
                      ("ligands/link.pdbqt", downstream.PATH_ESCAPES),
                      ("ligands/none.pdbqt", downstream.FILE_MISSING),
                      ("", downstream.BAD_NAME)):
        try:
            downstream.resolve_product_path(root, bad)
        except downstream.ReadProblem as problem:
            assert problem.code == code, (bad, problem.code, code)
        else:
            raise AssertionError(f"{bad!r} 应被拒")
    # 目录不是文件
    try:
        downstream.resolve_product_path(root, "ligands")
    except downstream.ReadProblem as problem:
        assert problem.code == downstream.FILE_MISSING
    # 单文件名
    for name in ("../x.pdb", "a/b.pdb", ".."):
        try:
            downstream.resolve_single_name(root, name, default="x", label="pdb_file")
        except downstream.ReadProblem as problem:
            assert problem.code == downstream.BAD_NAME
        else:
            raise AssertionError(name)


@check("只读交接：Analysis 可读候选表/对接分数，Mechanism 可读配体编号")
def test_readonly_handoff() -> None:
    w = work()
    ledger = SessionLedger(session_id="s", snapshot_path=w / "ledger.json")
    # 候选表（候选 rows + 分数列）
    cand = w / "cand"
    cand.mkdir()
    (cand / "candidates.json").write_text(json.dumps({
        "rows": [{"id": "L1", "name": "L1", "smiles": "CCO",
                  "scores": {"similarity": 0.91}, "gates": {}}]}))
    c = ledger.add("artifact", path=cand, meta={
        "kind": "candidates", "score_column": "similarity", "higher_is_better": True})
    assert downstream.read_candidate_rows(c)[0]["id"] == "L1"
    # 对接产物（Analysis._records_of）
    docked = w / "dock"
    (docked / "poses").mkdir(parents=True)
    (docked / "poses" / "L1.pdbqt").write_text(PDBQT)
    (docked / "manifest.json").write_text(json.dumps({
        "kind": "docking", "engine": {"name": "vina", "scoring": "vina"},
        "results": [{"id": "L1", "name": "L1", "smiles": "CCO", "score": -7.1,
                     "status": "ok", "pose_pdbqt": "poses/L1.pdbqt"}]}))
    d = ledger.add("artifact", path=docked, meta={"kind": "docking"})
    from vsagent.core.agent.domain import analysis as analysis_module
    label, records, higher, note = analysis_module._records_of(d, ledger)
    assert label == "dock" and higher is False and records[0]["score"] == -7.1, records
    # 机制报告读取配体编号
    old_dir = w / "set"
    old_dir.mkdir()
    (old_dir / "ligands.csv").write_text("id,name,smiles\nL1,L1,CCO\nL2,L2,CCN\n")
    s = ledger.add("ligandset", path=old_dir, meta={"kind": "ligandset", "stage": "raw"})
    assert mechanism_module._ligand_ids(s) == {"L1", "L2"}
    # 只读：未改写任何产物文件
    def snapshot(*dirs: Path) -> dict:
        return {p: p.read_bytes() for d in dirs for p in d.rglob("*") if p.is_file()}

    before = snapshot(cand, docked, old_dir)
    downstream.read_candidate_rows(c)
    downstream.read_ligand_records(d, kind="docking")
    downstream.read_ligand_table(s)
    after = snapshot(cand, docked, old_dir)
    assert before == after


@check("异常类别：缺目录/缺 manifest/坏 JSON 各有类别")
def test_error_classes() -> None:
    w = work()
    ledger = SessionLedger(session_id="s", snapshot_path=w / "ledger.json")
    e = ledger.add("ligandset", path=w / "nope", meta={"kind": "ligandset", "stage": "prepared"})
    try:
        downstream.read_ligand_records(e, kind="prepared")
    except downstream.ReadProblem as problem:
        assert problem.code == downstream.DIRECTORY_MISSING
    (w / "nope").mkdir()
    try:
        downstream.read_ligand_records(e, kind="prepared")
    except downstream.ReadProblem as problem:
        assert problem.code == downstream.MANIFEST_MISSING
    (w / "nope" / "manifest.json").write_text("{bad json")
    try:
        downstream.read_ligand_records(e, kind="prepared")
    except downstream.ReadProblem as problem:
        assert problem.code == downstream.MANIFEST_INVALID


def main() -> int:
    failed = 0
    for name, fn in CHECKS:
        try:
            fn()
        except Exception as error:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {type(error).__name__}: {error}")
        else:
            print(f"PASS {name}")
    print(f"{len(CHECKS) - failed}/{len(CHECKS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
