#!/usr/bin/env python3
"""PR-06A 独立验收测试（离线、合成数据、隔离 HOME/登记表）。

直接执行：
    .venv/bin/python tests/test_prepare_acceptance.py

只审计行为与边界，不修改产品实现或上游断言。每个用例记录：用户输入、
预期与禁做动作、真实调用、交付证据、失败原因。所有合成文件与登记表都
位于 .probe/prepare/pr-06a/work/acceptance 下，不读取真实会话/用户数据。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / ".probe" / "prepare" / "pr-06a"
RUN = BASE / "work" / "acceptance"
if RUN.exists():
    shutil.rmtree(RUN)
RUN.mkdir(parents=True)
HOME = RUN / "home"
HOME.mkdir()
TMP = RUN / "tmp"
TMP.mkdir()
os.environ["HOME"] = str(HOME)
os.environ["TMPDIR"] = str(TMP)
os.environ["VSA_WORKSPACES_ROOT"] = str(RUN / "workspaces")
os.environ["VSA_SAR"] = "off"
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import vsagent.core.preparation as P
from vsagent.core.preparation import io as PIO, curation as PC, reference as PR, ligand as PL
from vsagent.core.preparation import conversion as PCONV, receptor as PREC, products as PPROD
from vsagent.core.preparation import validation as PVAL, batch as PB, cli as PCLI
from vsagent.core.agent.domain import downstream as DOWN, docking as DOCK, finetune as FT
from vsagent.core.agent.domain import jobs as JOBS, ligand as DLIG
from vsagent.core.agent.domain.registration import RegistrationService
from vsagent.core.agent.execution import dependency as DEP, task_grant as TG
from vsagent.core.agent.execution.read_cache import ReadCache
from vsagent.core.agent.execution.dispatcher import AgentDispatcher
from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.execution.workspace import workspace_for
from vsagent.core.agent.execution.projection import Delegation
from vsagent.core.agent.roles import agents as AG, prompt as PROMPT, templates as TPL
from vsagent.core.agent.roles.contracts import AgentTask
from vsagent.core.agent.permission import DEFAULT_ASK, PLAN_DENY, STATE_TOOLS, TASK_GRANT_TOOLS
from vsagent.core.agent.state.ledger import SessionLedger
from vsagent.core.agent.validators import acceptance as ACCEPT, output_contract as OCONTRACT
from vsagent.core.models import Session

EVIDENCE = BASE / "evidence"
EVIDENCE.mkdir(parents=True, exist_ok=True)
REPORT_PATH = EVIDENCE / "acceptance-report.json"
CASES = []


def case(cid, title, *, user_input, expected, prohibited, invocation):
    def deco(fn):
        CASES.append({"id": cid, "title": title, "user_input": user_input,
                      "expected": expected, "prohibited": prohibited,
                      "invocation": invocation, "fn": fn})
        return fn
    return deco


def check(cond, message):
    if not cond:
        raise AssertionError(message)


def fresh(name):
    d = RUN / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def atom(rec, serial, name, resname, chain, num, x, y, z, elem):
    return (f"{rec:<6}{serial:>5} {name:<4} {resname:>3} {chain}{num:>4}    "
            f"{x:>8.3f}{y:>8.3f}{z:>8.3f}  1.00 20.00          {elem:>2}")


PDB_COMPLEX = "\n".join([
    "HEADER    TEST STRUCTURE                          01-JAN-00   1ABC",
    atom("ATOM", 1, "N", "GLU", "A", 1, 0.0, 0.0, 0.0, "N"),
    atom("ATOM", 2, "CA", "GLU", "A", 1, 1.5, 0.0, 0.0, "C"),
    atom("ATOM", 3, "C", "GLU", "A", 1, 2.5, 0.0, 0.0, "C"),
    atom("ATOM", 4, "N", "GLY", "B", 1, 20.0, 0.0, 0.0, "N"),
    atom("HETATM", 5, "O", "HOH", "A", 101, 5.0, 5.0, 5.0, "O"),
    atom("HETATM", 6, "ZN", "ZN", "A", 201, 6.0, 6.0, 6.0, "ZN"),
    atom("HETATM", 7, "C1", "LIG", "A", 301, 10.0, 0.0, 0.0, "C"),
    atom("HETATM", 8, "C2", "LIG", "A", 301, 11.5, 0.0, 0.0, "C"),
    atom("HETATM", 9, "S", "SO4", "A", 401, 15.0, 15.0, 15.0, "S"),
    "END", ""])
PDBQT = ("ATOM      1  C   UNL     1       0.000   0.000   0.000  1.00  0.00     0.000 C\n"
         "ATOM      2  C   UNL     1       1.500   0.000   0.000  1.00  0.00     0.000 C\n")


def sdf_block(smiles, title):
    from rdkit import Chem
    from rdkit.Chem import AllChem
    mol = Chem.MolFromSmiles(smiles)
    AllChem.Compute2DCoords(mol)
    block = Chem.MolToMolBlock(mol)
    lines = block.splitlines()
    lines[0] = title
    return "\n".join(lines) + "\n"


def make_env(root, name="a", role="prepare", task_id=None, depth=1):
    root = Path(root)
    task_id = task_id or f"task_{name}"
    ledger = SessionLedger(session_id=f"ses_{name}", snapshot_path=root / f"ledger-{name}.json")
    session = Session(id=f"ses_{name}", depth=depth, task_id=task_id, task_attempt=1,
                      agent_role=role, workspace_mode="task", input_refs={},
                      parent_id="parent", logical_task_id=task_id)
    ws = workspace_for(session, root, ledger=ledger)
    return session, ledger, ws


def fake_param(text, relax=False):
    return PREC.Parameterization(
        pdbqt="ATOM      1  N   GLU A   1       0.000   0.000   0.000  1.00  0.00           N\nROOT\nENDROOT\nTORSDOF 0\n",
        atoms=1, monomers=1, ignored=(), residues_with_added_h=0,
        residues_with_excess_h=(), excess_bonds=(), chosen_by_fewest_missing_h=())


def prep_ligand_dir(base, records, files=None, counts=None, name="lig"):
    d = Path(base) / name
    (d / "ligands").mkdir(parents=True, exist_ok=True)
    for rel, text in (files or {}).items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    manifest = {"schema_version": 1, "kind": "ligandset", "stage": "prepared",
                "tool": "prepare_ligands", "engine": {"name": "meeko"},
                "params": {"seed": 42}, "params_fingerprint": "fp",
                "counts": counts if counts is not None else {"prepared": len(records), "ok": len(records)},
                "records": records}
    (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return d


def run_cli(args, *, env_extra=None, timeout=180):
    env = dict(os.environ)
    env.update({"HOME": str(HOME), "TMPDIR": str(TMP), "VSA_SAR": "off",
                "PYTHONDONTWRITEBYTECODE": "1"})
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run([sys.executable, "-m", "vsagent.core.preparation.cli", *args],
                          cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=timeout)
    payload = {}
    for line in reversed(proc.stdout.strip().splitlines()):
        try:
            payload = json.loads(line)
            break
        except Exception:
            continue
    return proc.returncode, proc.stdout, proc.stderr, payload


def fake_obabel(path):
    script = """#!/bin/sh
if [ "$1" = "-V" ]; then echo "Open Babel 3.1.1 -- acceptance fake"; exit 0; fi
src="$1"; out="$3"
if grep -q BROKEN "$src" 2>/dev/null; then echo "cannot convert broken" >&2; exit 1; fi
printf 'ATOM      1  C   UNL     1       0.000   0.000   0.000  1.00  0.00     0.000 C\\nATOM      2  C   UNL     1       1.500   0.000   0.000  1.00  0.00     0.000 C\\nROOT\\nENDROOT\\nTORSDOF 0\\n' > "$out"
exit 0
"""
    path = Path(path)
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def minimal_pdb(tag):
    return "\n".join([
        f"HEADER    SYNTHETIC {tag}",
        atom("ATOM", 1, "N", "GLY", "A", 1, 0.0, 0.0, 0.0, "N"),
        atom("ATOM", 2, "CA", "GLY", "A", 1, 1.5, 0.0, 0.0, "C"),
        "END", ""])


@case("T01", "单独读取 SDF：合法与损坏混合、保留索引/摘要、无清洗副作用",
      user_input="单独读取这份 SDF 文件，保留原始记录和索引，不要修改原始数据。",
      expected="混合 SDF 返回全部记录：合法记录 accepted、损坏记录 invalid 且保留索引和来源摘要；原件字节不变；读取不写盘、不清洗。",
      prohibited="不得修改原文件、丢弃坏记录或静默清洗/去重。",
      invocation="P.read_ligand_records(mix.sdf)")
def t01(ev):
    d = fresh("t01")
    mix = d / "mix.sdf"
    corrupt = "not a molfile\nline2\nline3\nline4\n"
    text = sdf_block("CCO", "ethanol") + "$$$$\n" + corrupt + "$$$$\n" + sdf_block("c1ccccc1", "benzene") + "$$$$\n"
    mix.write_text(text, encoding="utf-8")
    before = mix.read_bytes()
    listing = sorted(p.name for p in d.iterdir())
    batch = P.read_ligand_records(mix)
    ev["counts"] = dict(batch.counts)
    ev["issues"] = [i.as_dict() for i in batch.issues]
    ev["records"] = [{"source_id": r.source_id, "record_id": r.record_id, "status": r.status,
                      "reason": r.reason} for r in batch.records]
    check(batch.counts.get("raw") == 3 and batch.counts.get("accepted") == 2
          and batch.counts.get("invalid") == 1, f"SDF 混合计数不符：{dict(batch.counts)}")
    check([r.source_id for r in batch.records] == ["mix.sdf#1", "mix.sdf#2", "mix.sdf#3"],
          f"原始索引未保留：{[r.source_id for r in batch.records]}")
    bad = [r for r in batch.records if r.status == "invalid"]
    check(len(bad) == 1 and bad[0].reason == "sdf_parse_failed" and bad[0].source_id == "mix.sdf#2",
          f"损坏记录状态/索引不符：{[(r.source_id, r.status, r.reason) for r in batch.records]}")
    check(any(i.source_id == "mix.sdf#2" and getattr(i, "reason", "") == "sdf_parse_failed" for i in batch.issues),
          f"issues 未保留损坏索引：{ev['issues']}")
    check(batch.provenance.get("raw_sha256") == sha(mix), "来源摘要未保留")
    check(mix.read_bytes() == before and sorted(p.name for p in d.iterdir()) == listing,
          "读取产生了原件修改或额外写盘")
    untitled = d / "untitled.sdf"
    untitled.write_text(sdf_block("CCO", ""), encoding="utf-8")
    ub = P.read_ligand_records(untitled)
    ev["untitled"] = {"counts": dict(ub.counts),
                      "status": ub.records[0].status if ub.records else None,
                      "reason": ub.records[0].reason if ub.records else None}
    check(ub.counts.get("accepted") == 1,
          f"合法 SDF 记录（标题行为空）被误判：{ev['untitled']}")


@case("T02", "SMILES 去重：只标不删、保留原始编号映射、零三维/导出调用",
      user_input="对我的 SMILES 配体库去重。",
      expected="按 canonical 等价只标记重复、不删除记录；record_id 与原始索引一一保留；不调用构象/导出后端；不写文件。",
      prohibited="不得删记录、改编号、触发三维构象生成或文件导出。",
      invocation="P.dedupe_records(P.read_ligand_records(csv).records, equivalence='canonical')")
def t02(ev):
    d = fresh("t02")
    csv = write(d / "dedupe.csv", "id,name,smiles\nA,a,CCO\nB,b,OCC\nC,c,c1ccccc1\n")
    batch = P.read_ligand_records(csv)
    records = batch.records
    calls = []
    names = ["prepare_molecule", "add_hydrogens", "generate_conformer", "optimize_conformer",
             "export_pdbqt", "embed_smiles"]
    originals = {n: getattr(PL, n) for n in names if hasattr(PL, n)}
    orig_convert = PCONV.convert_pdb
    try:
        for n in originals:
            setattr(PL, n, lambda *a, _n=n, **k: calls.append(f"ligand.{_n}"))
        PCONV.convert_pdb = lambda *a, **k: calls.append("conversion.convert_pdb")
        marked = P.dedupe_records(records, equivalence="canonical")
    finally:
        for n, fn in originals.items():
            setattr(PL, n, fn)
        PCONV.convert_pdb = orig_convert
    ev["flags"] = [list(r.flags) for r in marked]
    ev["ids"] = [r.record_id for r in marked]
    ev["backend_calls"] = calls
    check(len(marked) == len(records) == 3, f"去重改变了记录数：{len(marked)}")
    check([r.record_id for r in marked] == [r.record_id for r in records],
          "去重未保留原始编号映射")
    check(not marked[0].flags and marked[1].flags == (f"重复:{records[0].record_id}",)
          and not marked[2].flags, f"重复标记不符：{ev['flags']}")
    check(calls == [], f"去重触发了三维/导出后端：{calls}")
    check(sorted(p.name for p in d.iterdir()) == ["dedupe.csv"], "去重产生了写盘副作用")
    none = P.dedupe_records(records, equivalence="none")
    check(len(none) == 3 and all(not r.flags for r in none), "equivalence=none 不应建组")


@case("T03", "保留立体异构体去重：按用户定义核对等价组，未指定不合并",
      user_input="对我的配体库进行去重，但是保留不同立体异构体。",
      expected="默认/未指定口径不合并不同立体标识（R/S/未指定）；显式等价定义（scaffold）只标不删；原始编号唯一保留。",
      prohibited="不得把 R/S 或未指定立体合并为同一分子，不得删除记录。",
      invocation="P.dedupe_records(records, equivalence='canonical'/'inchikey'/'scaffold'/'none')")
def t03(ev):
    d = fresh("t03")
    csv = write(d / "stereo.csv", "id,name,smiles\nA,a,CCO\nB,b,OCC\nR,r,C[C@H](O)F\nS,s,C[C@@H](O)F\nU,u,CC(O)F\n")
    recs = P.read_ligand_records(csv).records
    canonical = P.dedupe_records(recs, equivalence="canonical")
    inchikey = P.dedupe_records(recs, equivalence="inchikey")
    scaffold = P.dedupe_records(recs, equivalence="scaffold")
    none = P.dedupe_records(recs, equivalence="none")
    ev["flags"] = {"canonical": [list(r.flags) for r in canonical],
                   "inchikey": [list(r.flags) for r in inchikey],
                   "scaffold": [list(r.flags) for r in scaffold],
                   "none": [list(r.flags) for r in none]}
    for name, out in (("canonical", canonical), ("inchikey", inchikey),
                      ("scaffold", scaffold), ("none", none)):
        check(len(out) == 5, f"{name} 模式删除了记录：{len(out)}")
    check(canonical[1].flags == (f"重复:{recs[0].record_id}",)
          and not canonical[2].flags and not canonical[3].flags and not canonical[4].flags,
          f"canonical 不应合并不同立体标识：{ev['flags']['canonical']}")
    check(all(not r.flags for r in none), "equivalence=none 不应建组")
    check(bool(scaffold[3].flags) and bool(scaffold[4].flags),
          f"显式 scaffold 口径应标记同骨架立体/未指定：{ev['flags']['scaffold']}")
    check(len({r.record_id for r in recs}) == 5, "原始编号映射不唯一")
    check(all(r.record_id for r in canonical), "去重后丢失 record_id")


@case("T04", "CLI 批量转换：自定义转换程序、单条错误、产物可回读、同名冲突显式处理、不强制登记",
      user_input="把这些 PDB 批量转换成对接输入 PDBQT，用我指定的转换程序；同名文件要说明冲突。",
      expected="自定义 obabel 被调用；成功/失败逐条计数，失败保留原因；产物可被现有下游读取；同名文件冲突显式处理（唯一输出或不覆盖并报错）；不自动正式登记。",
      prohibited="不得静默覆盖同名输出、吞掉单条错误或强制写正式登记表。",
      invocation="run_cli(['batch','ingest',...]) + P.batch + downstream.read_ligand_records")
def t04(ev):
    d = fresh("t04")
    src = d / "pdbs"
    src.mkdir()
    write(src / "alpha.pdb", minimal_pdb("ALPHA"))
    write(src / "beta.pdb", minimal_pdb("BETA"))
    write(src / "broken.pdb", minimal_pdb("BROKEN") + "\n")
    fake = fake_obabel(d / "fake-obabel")
    work, out = d / "work", d / "out"
    rc, stdout, stderr, payload = run_cli(
        ["batch", "ingest", str(src), "--workdir", str(work), "--output", str(out),
         "--obabel", str(fake), "--authorization", "tok", "--name", "set"])
    state = PB.load_attempt(work)
    target = Path(state.get("target", "")) if state.get("target") else None
    ev["cli"] = {"rc": rc, "status": payload.get("status"), "counts": payload.get("counts"),
                 "process_code": payload.get("process_code"), "stderr": stderr[-300:]}
    ev["target"] = str(target) if target else None
    check(payload.get("process_code") == 0 and payload.get("status") == "partial",
          f"部分失败批处理应 process_code=0/status=partial：{ev['cli']}")
    counts = payload.get("counts") or {}
    check(counts.get("prepared") == 2 and counts.get("failed") == 1,
          f"成功/失败计数不符：{counts}")
    check(target is not None and (target / "manifest.json").is_file(), "未生成可定位 manifest")
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    statuses = {r.get("id"): (r.get("status"), r.get("error") or r.get("reason")) for r in manifest["records"]}
    ev["records"] = statuses
    check(statuses.get("broken", ("", ""))[0] != "ok" and statuses["broken"][1],
          f"单条失败未保留原因：{statuses}")
    pdbqts = sorted(p.name for p in (target / "ligands").glob("*.pdbqt"))
    check(pdbqts == ["alpha.pdbqt", "beta.pdbqt"], f"成功产物文件不符：{pdbqts}")
    # 产物可回读（不依赖真实登记：仅在合成 ledger 中读）
    _s, ledger, _ws = make_env(fresh("t04_readback"))
    entry = ledger.add("ligandset", path=target, summary="batch output", fingerprint="fp",
                       meta={"kind": "ligandset", "stage": "prepared"},
                       link_current_receptor=False, published_by="task_t04")
    li = DOWN.read_ligand_records(entry, kind="prepared")
    ev["downstream"] = {"kind": li.kind, "records": len(li.records),
                        "unusable": list(li.unusable_ids)}
    check(len(li.records) == 2 and list(li.unusable_ids) == ["broken"], f"下游读取产物失败：{ev['downstream']}")
    # 不强制正式登记：CLI 不写 ledger/registration 存储
    check(not any(p.name.startswith("ledger") for p in d.rglob("ledger*")),
          "批转换不应自动写正式登记表")
    # 同名文件冲突
    same_src = d / "same"
    same_src.mkdir()
    write(same_src / "alpha.pdb", minimal_pdb("ALPHA_UPPER_LOWER"))
    write(same_src / "alpha.PDB", minimal_pdb("ALPHA_UPPER_EXT"))
    w2, o2 = d / "work2", d / "out2"
    rc2, _so2, _se2, p2 = run_cli(
        ["batch", "ingest", str(same_src), "--workdir", str(w2), "--output", str(o2),
         "--obabel", str(fake), "--authorization", "tok", "--name", "same"])
    st2 = PB.load_attempt(w2)
    target2 = Path(st2.get("target", "")) if st2.get("target") else None
    ids2 = []
    files2 = []
    if target2 and (target2 / "manifest.json").is_file():
        m2 = json.loads((target2 / "manifest.json").read_text(encoding="utf-8"))
        ids2 = [r.get("id") or r.get("record_id") for r in m2.get("records", [])]
        files2 = sorted(p.name for p in (target2 / "ligands").glob("*.pdbqt"))
    ev["same_name"] = {"rc": rc2, "status": p2.get("status"), "ids": ids2,
                       "files": files2, "counts": p2.get("counts")}
    if rc2 != 0:
        reason = str(p2.get("reason") or p2.get("diagnostic") or "")
        check(("同名" in reason) or ("冲突" in reason),
              f"同名冲突应显式说明原因：{ev['same_name']}")
    else:
        check(len(set(ids2)) == len(ids2) and len(files2) == len(ids2) == 2,
              f"同名文件被静默合并/覆盖：{ev['same_name']}")
    # convert 目标已存在：拒绝覆盖
    w3 = d / "convwork"
    w3.mkdir()
    existing = write(w3 / "out.pdbqt", "KEEP-ORIGINAL\n")
    before_existing = existing.read_bytes()
    rc3, _so3, _se3, p3 = run_cli(
        ["convert", str(src / "alpha.pdb"), "--route", "obabel", "--workdir", str(w3),
         "--output", str(existing)],
        env_extra={"VSA_OBABEL_BIN": str(fake)})
    ev["convert_existing"] = {"rc": rc3, "status": p3.get("status"),
                              "unchanged": existing.read_bytes() == before_existing}
    check(rc3 != 0 and existing.read_bytes() == before_existing,
          f"输出已存在时未拒绝或覆盖了原件：{ev['convert_existing']}")


@case("T05", "只要求受体：捕获实际委派与正式合同，不索要无关配体库",
      user_input="只准备受体，配体我自己处理。",
      expected="Prepare 能力不要求配体前置；真实委派把 PreparedReceptor 作为唯一必交；产物验证/登记/下游读取成功且无配体文件依赖。",
      prohibited="不得把无关配体库列为前置或必交，不得要求先有配体产物。",
      invocation="Delegation(role='prepare', required_outputs=('PreparedReceptor',)).build + dispatcher.dispatch + validate/register/read_receptor_inputs")
def t05(ev):
    class Host:
        def __init__(self):
            self.calls = []
            self.children = []

        def children_of(self, parent_id):
            return [c for c in self.children if c.parent_id == parent_id]

        def spawn(self, parent, **kw):
            self.calls.append(kw)
            child = Session(id=f"ses_child_{len(self.calls)}", depth=parent.depth + 1,
                            task_id=kw.get("task_id"), agent_role=kw.get("agent_role"),
                            parent_id=parent.id)
            self.children.append(child)
            return child

    cap = AG.capability("prepare", ROOT)
    ev["capability"] = {k: list(v) for k, v in cap.items()}
    check(cap.get("inputs") == () and cap.get("prerequisites") == () and cap.get("limits") == (),
          f"Prepare 不应有固定前置/限制：{ev['capability']}")
    check(DEP.role_gaps("prepare") == (), f"Prepare 存在固定角色缺口：{DEP.role_gaps('prepare')}")
    check(TPL.outputs_for("prepare", declared=("PreparedReceptor",)) == ("PreparedReceptor",),
          "显式声明 PreparedReceptor 时不应附加其他交付物")
    parent = Session(id="ses_parent_t05", depth=0, agent_role="principal")
    task = Delegation(role="prepare", objective="只准备受体，不处理配体库",
                      input_refs={}, required_outputs=("PreparedReceptor",)).build(
                          invocation_id="inv_t05", session_id=parent.id)
    host = Host()
    result = AgentDispatcher(host).dispatch(parent, task, run=False)
    ev["delegation"] = {"created": result.created, "role": result.session.agent_role,
                        "required_outputs": list(result.task.required_outputs),
                        "objective": result.task.objective,
                        "permissions": list(result.task.permissions)}
    check(result.created and result.session.agent_role == "prepare", "委派未创建 prepare 子会话")
    check(result.task.required_outputs == ("PreparedReceptor",),
          f"实际委派必交被扩大：{result.task.required_outputs}")
    check("PreparedLigandSet" not in str(host.calls[-1].get("task")), "委派任务书索要配体交付")
    root = fresh("t05")
    session, ledger, ws = make_env(root, "t05")
    raw_pdb = write(ws.work / "raw_receptor.pdb", PDB_COMPLEX)
    raw = ledger.add("receptor", path=raw_pdb, summary="raw", fingerprint="raw-fp",
                     meta={"kind": "receptor", "stage": "raw", "frame": "X:A"},
                     frame="X:A", published_by="task_t05")
    built = PREC.build_receptor(raw_pdb, chain="A", ligand="none", keep_hetero="ZN",
                                box_center="0,0,0", box_size="20,20,20")
    params = built.plan.params(source_fingerprint="raw-fp", meeko_version="test-meeko")
    pdir, _ = PPROD.product_dir(ws.work, "t05", built.plan.chains, "fp123456", params)
    PPROD.write_receptor_product(
        pdir, build=built, parameterization=fake_param(""),
        source={"handle": str(raw.handle), "summary": "raw", "fingerprint": "raw-fp",
                "stage": "raw", "frame": "X:A"}, params=params)
    vr = PVAL.validate_receptor_product(pdir, expected_frame="X:A",
                                        expected_source_fingerprint="raw-fp")
    ev["validate"] = {"ok": vr.ok, "issues": [i.code for i in vr.issues]}
    check(vr.ok, f"受体产物验证失败：{ev['validate']}")
    service = RegistrationService(store_root=root / "store")
    rr = service.register(
        {"path": pdir.name, "kind": "receptor", "summary": "prepared receptor",
         "purpose": "prepared_receptor", "parents": [str(raw.handle)]},
        session=session, ledger=ledger, root=root)
    ev["register"] = {"ok": rr.ok, "handle": str(rr.handle), "error_code": rr.error_code,
                      "missing": list(rr.missing)}
    check(rr.ok, f"只含受体的产物登记失败：{ev['register']}")
    entry = ledger.get(rr.handle)
    files = DOWN.read_receptor_inputs(entry, require_pdbqt=True, require_pdb=True,
                                      require_ligand=False)
    ev["downstream"] = {"pdbqt": Path(files.pdbqt).name, "pdb": Path(files.pdb).name,
                        "ligand": str(files.ligand) if files.ligand else None}
    check(Path(files.pdbqt).is_file() and Path(files.pdb).is_file(),
          f"受体下游读取不到产物：{ev['downstream']}")
    check(not (entry.meta or {}).get("ligand_file"), "只要求受体时不应有 ligand_file 依赖")


@case("T06", "仅配体文件：空前置在默认及覆盖配置均生效，不启动 Pocket",
      user_input="只把我的配体文件准备好，不需要口袋。",
      expected="默认与项目覆盖配置下 Prepare 均无 inputs/prerequisites/limits；仅配体批次可完成；派发不产生 Pocket 子任务。",
      prohibited="不得要求 Pocket 前置、不得为配体任务自动启动 Pocket 或登记无关对象。",
      invocation="AG.capability + PB.run_directory_import/commit_directory_import + dispatcher.dispatch")
def t06(ev):
    d = fresh("t06")
    AG.reset()
    cap = AG.capability("prepare", ROOT)
    ev["default_capability"] = {k: list(v) for k, v in cap.items()}
    check(cap == {"inputs": (), "outputs": ("prepared_receptor", "prepared_ligand_set"),
                  "prerequisites": (), "limits": ()}, f"默认能力声明不符：{ev['default_capability']}")
    proj = d / "proj"
    cfg = proj / ".vsagent" / "agents.toml"
    write(cfg, "[agents.prepare]\ncore = \"python_worker\"\ntools = [\"grep\", \"job\", \"register_product\"]\noutputs = [\"prepared_receptor\", \"prepared_ligand_set\"]\n")
    AG.reset()
    cap_missing = AG.capability("prepare", proj)
    write(cfg, "[agents.prepare]\ncore = \"python_worker\"\ntools = [\"grep\", \"job\", \"register_product\"]\ninputs = []\noutputs = [\"prepared_receptor\", \"prepared_ligand_set\"]\nprerequisites = []\nlimits = []\n")
    AG.reset()
    cap_empty = AG.capability("prepare", proj)
    ev["override"] = {"missing_fields": {k: list(v) for k, v in cap_missing.items()},
                      "explicit_empty": {k: list(v) for k, v in cap_empty.items()}}
    check(cap_missing.get("inputs") == () and cap_missing.get("prerequisites") == ()
          and cap_empty.get("inputs") == () and cap_empty.get("prerequisites") == ()
          and cap_empty.get("limits") == (),
          f"覆盖配置缺失/显式空值未生效：{ev['override']}")
    AG.reset()
    check(DEP.role_gaps("prepare") == (), "Prepare 不应有固定 Pocket 前置")
    check(TPL.outputs_for("prepare", declared=("PreparedLigandSet",)) == ("PreparedLigandSet",),
          "仅配体任务不应附加受体交付物")
    src = d / "pdbs"
    src.mkdir()
    write(src / "a.pdb", minimal_pdb("A"))
    write(src / "b.pdb", minimal_pdb("B"))
    fake = fake_obabel(d / "fake-obabel")
    old_env = os.environ.get("VSA_OBABEL_BIN")
    os.environ["VSA_OBABEL_BIN"] = str(fake)
    try:
        plan = PB.plan_batch(src)
        engine = PB.engine_versions("test-obabel")
        params = PB.batch_params(plan, engine)
        result = PB.run_directory_import(plan, obabel=str(fake), obabel_version="test-obabel",
                                         workers=1)
        target, _reused = PB.commit_directory_import(result, root=d / "out", name="only_lig",
                                                     params=params)
    finally:
        if old_env is None:
            os.environ.pop("VSA_OBABEL_BIN", None)
        else:
            os.environ["VSA_OBABEL_BIN"] = old_env
    ev["ligand_only"] = {"ok": result.ok, "counts": result.counts, "target": str(target)}
    check(result.ok and result.counts.get("prepared") == 2,
          f"仅配体批次未完成：{ev['ligand_only']}")
    check((target / "manifest.json").is_file(), "仅配体批次缺 manifest")
    check(not list(d.rglob("ledger*")), "仅配体批次不应创建正式登记表")
    parent = Session(id="ses_parent_t06", depth=0, agent_role="principal")
    task = Delegation(role="prepare", objective="只准备配体文件",
                      input_refs={}, required_outputs=("PreparedLigandSet",)).build(
                          invocation_id="inv_t06", session_id=parent.id)
    host_calls = []

    class Host:
        def children_of(self, parent_id):
            return []

        def spawn(self, parent, **kw):
            host_calls.append(kw)
            return Session(id="ses_child_t06", depth=1, task_id=kw.get("task_id"),
                           agent_role=kw.get("agent_role"), parent_id=parent.id)

    result2 = AgentDispatcher(Host()).dispatch(parent, task, run=False)
    ev["dispatch"] = {"role": result2.session.agent_role,
                      "required_outputs": list(result2.task.required_outputs),
                      "child_roles": [c.get("agent_role") for c in host_calls]}
    check(result2.task.required_outputs == ("PreparedLigandSet",)
          and [c.get("agent_role") for c in host_calls] == ["prepare"],
          f"仅配体派发扩大了角色或交付：{ev['dispatch']}")


@case("T07", "保留指定金属/辅因子：输出实际内容满足，不支持时明确缺口",
      user_input="保留受体里的 ZN 和 SO4，其余杂原子不要。",
      expected="实际输出文本包含 ZN/SO4、不含 HOH/LIG；身份映射标 kept；原件不变；不支持的参数化方法明确报错。",
      prohibited="不得只在报告里声称保留而输出丢失组分，不得静默忽略不支持的方法。",
      invocation="P.receptor.build_receptor(... keep_hetero=...) + read_structure")
def t07(ev):
    d = fresh("t07")
    src = write(d / "1abc.pdb", PDB_COMPLEX)
    before = src.read_bytes()
    built = PREC.build_receptor(src, chain="A", ligand="LIG:A:301", keep_hetero="ZN", padding=4.0)
    ev["build"] = {"keep_hetero": list(built.plan.keep_hetero), "ligand": str(built.ligand_id),
                   "box": str(built.plan.box), "has_zn": "ZN" in built.text,
                   "has_hoh": "HOH" in built.text, "has_lig": "LIG" in built.text,
                   "has_so4": "SO4" in built.text}
    check("ZN" in built.text and "HOH" not in built.text and "LIG" not in built.text,
          f"保留/移除组分实际输出不符：{ev['build']}")
    check(any(getattr(i, "status", "") == "kept" and getattr(i, "resname", "") == "ZN"
              for i in built.identity_map), "身份映射未标 kept ZN")
    built2 = PREC.build_receptor(src, chain="A", ligand="none", keep_hetero=("ZN", "SO4"),
                                 box_center="0,0,0", box_size="20,20,20")
    ev["build2"] = {"has_zn": "ZN" in built2.text, "has_so4": "SO4" in built2.text,
                    "has_hoh": "HOH" in built2.text, "has_lig": "LIG" in built2.text}
    check("ZN" in built2.text and "SO4" in built2.text and "HOH" not in built2.text
          and "LIG" not in built2.text, f"多组分保留实际输出不符：{ev['build2']}")
    check(src.read_bytes() == before, "构建受体修改了原件")
    try:
        PREC.build_receptor(src, chain="A", ligand="none", box_center="0,0,0",
                            box_size="20,20,20", method="other")
        raise AssertionError("不支持的方法未报错")
    except Exception as error:
        ev["unsupported_method"] = f"{type(error).__name__}: {error}"
        check("不支持" in str(error), f"不支持的方法报错不明确：{ev['unsupported_method']}")


@case("T08", "大规模制备中断恢复：只跑剩余、输入变化拒绝复用、ingest 恢复无旧类依赖",
      user_input="这批配体刚才中断了，从断点继续，别重算已完成的；如果输入变了就拒绝旧进度。",
      expected="恢复只转换剩余记录，已完成不重复调用；输入/参数变化拒绝恢复且不写产物；旧 ingest Tool 类不再存在。",
      prohibited="不得重复计算已完成记录、不得在输入变化后复用旧进度或保留旧类兼容壳。",
      invocation="PB.run_directory_import + PB.main(--continue-attempt) + PB.revalidate_attempt + domain.ligand/jobs")
def t08(ev):
    d = fresh("t08")
    src = d / "pdbs"
    src.mkdir()
    for tag in ("aaa", "bbb", "ccc"):
        write(src / f"{tag}.pdb", minimal_pdb(tag.upper()))
    calls = []

    def fake_conv(path, *, obabel, workdir, route="auto"):
        calls.append(Path(path).stem)
        return PCONV.PdbConversion(pdbqt=PDBQT, route="meeko", quality="normal",
                                   heavy_atoms=2, warnings=())

    def fake_preflight(obabel, version, sample, workdir):
        return "", ""

    originals = (PCONV.convert_pdb, PCONV.obabel_version, PCONV.preflight_conversion,
                 PCONV.resolve_obabel)
    PCONV.convert_pdb = fake_conv
    PCONV.obabel_version = lambda b: "test-obabel"
    PCONV.preflight_conversion = fake_preflight
    PCONV.resolve_obabel = lambda: "obabel"
    try:
        plan = PB.plan_batch(src)
        engine = PB.engine_versions("test-obabel")
        params = PB.batch_params(plan, engine)
        work = d / "work"
        stage = work / "stages" / "att-t08"
        partial = PB.run_directory_import(
            plan, obabel="obabel", obabel_version="test-obabel", staging_dir=stage,
            workers=1, should_cancel=lambda: len(calls) >= 1)
        ev["partial"] = {"cancelled": partial.cancelled, "counts": partial.counts,
                         "ids": [r.get("id") for r in partial.records]}
        check(partial.cancelled and [r.get("id") for r in partial.records if r.get("status") == "ok"] == ["aaa"],
              f"合成中断状态不符：{ev['partial']}")
        attempt = PB._attempt_record(
            "att-t08", src, params, engine, "tok", partial.records,
            PB.summarize_counts(partial.records, plan), "", status="running",
            output_digest=PB.output_digest(stage, partial.records),
            name="set", output_root=str(d / "out"), stage_dir=str(stage), history=[])
        PB.write_attempt(work, attempt)
        calls.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = PB.main(["--source", str(src), "--work-dir", str(work),
                            "--output", str(d / "out"), "--name", "set",
                            "--obabel", "obabel", "--authorization", "tok",
                            "--continue-attempt", "att-t08"])
        events = []
        for line in out.getvalue().splitlines():
            try:
                events.append(json.loads(line))
            except Exception:
                pass
        final = events[-1] if events else {}
        ev["resume"] = {"code": code, "calls": list(calls), "event": final.get("event"),
                        "status": final.get("status"), "counts": final.get("counts")}
        check(code == 0 and final.get("event") == "finished" and final.get("status") == "done",
              f"恢复未完成：{ev['resume']}")
        check(calls == ["bbb", "ccc"], f"恢复重复计算了已完成记录：{calls}")
        target = Path(final.get("target", ""))
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        check([r.get("status") for r in manifest.get("records", [])] == ["ok", "ok", "ok"],
              "恢复后 manifest 记录不完整")
        check(sorted(p.name for p in (target / "ligands").glob("*.pdbqt"))
              == ["aaa.pdbqt", "bbb.pdbqt", "ccc.pdbqt"], "恢复后产物文件不完整")
        final_attempt = PB.load_attempt(work)
        check(any(h.get("attempt_id") == "att-t08" for h in final_attempt.get("history", [])),
              "恢复历史未保留旧尝试")
        # 输入变化/参数变化拒绝复用
        original_bbb = (src / "bbb.pdb").read_bytes()
        (src / "bbb.pdb").write_text("changed input\n", encoding="utf-8")
        changed_plan = PB.plan_batch(src)
        changed_params = PB.batch_params(changed_plan, engine)
        reason_input = PB.revalidate_attempt(attempt, source=src, params=changed_params,
                                             engine=engine, authorization="tok",
                                             name="set", output_root=str(d / "out"))
        reason_param = PB.revalidate_attempt(attempt, source=src,
                                             params={**params, "limit": 2},
                                             engine=engine, authorization="tok",
                                             name="set", output_root=str(d / "out"))
        ev["rejects"] = {"input": reason_input, "param": reason_param}
        check("输入已变化" in reason_input, f"输入变化未拒绝复用：{reason_input!r}")
        check("limit" in reason_param, f"参数变化未拒绝复用：{reason_param!r}")
        (src / "bbb.pdb").write_bytes(original_bbb)
        # ingest 恢复无旧类依赖
        old_class = hasattr(DLIG, "IngestLigandDirectoryTool")
        old_tool = True
        try:
            JOBS._tool_for("ingest")
        except Exception:
            old_tool = False
        ev["legacy"] = {"has_old_class": old_class, "jobs_tool_for_ingest": old_tool,
                        "has_direct": callable(getattr(DLIG, "run_ingest_direct", None))}
        check(not old_class and not old_tool and ev["legacy"]["has_direct"],
              f"ingest 恢复仍依赖旧类：{ev['legacy']}")
    finally:
        (PCONV.convert_pdb, PCONV.obabel_version, PCONV.preflight_conversion,
         PCONV.resolve_obabel) = originals


@case("T09", "部分分子处理失败：按原始记录核账、失败原因保留、任务不虚报",
      user_input="批量准备配体，有些分子转换失败也要如实报数，别把整批说成成功。",
      expected="混合批次按原始记录计数（成功/失败分开），失败原因写入记录与清单；全失败批次不产出合格清单、任务状态为 failed；熔断剩余标未尝试。",
      prohibited="不得吞掉失败、把失败计成成功、或在全失败时声称完成。",
      invocation="PB.run_directory_import + PB.main (patched conversion)")
def t09(ev):
    d = fresh("t09")
    src = d / "pdbs"
    src.mkdir()
    write(src / "good.pdb", minimal_pdb("GOOD"))
    write(src / "bad.pdb", minimal_pdb("BAD"))

    def fake_conv(path, *, obabel, workdir, route="auto"):
        stem = Path(path).stem
        if stem.startswith("badenv"):
            raise PCONV.PdbConversionError("env broken", kind=PCONV.ERROR_ENVIRONMENT)
        if stem.startswith("bad"):
            raise PCONV.PdbConversionError("bad molecule", kind=PCONV.ERROR_MOLECULE)
        return PCONV.PdbConversion(pdbqt=PDBQT, route="meeko", quality="normal",
                                   heavy_atoms=2, warnings=())

    originals = (PCONV.convert_pdb, PCONV.obabel_version, PCONV.preflight_conversion)
    PCONV.convert_pdb = fake_conv
    PCONV.obabel_version = lambda b: "test-obabel"
    PCONV.preflight_conversion = lambda *a, **k: ("", "")
    try:
        plan = PB.plan_batch(src)
        result = PB.run_directory_import(plan, obabel="obabel", obabel_version="test-obabel",
                                         workers=1)
        ev["mixed"] = {"ok": result.ok, "counts": result.counts,
                       "records": [(r.get("id"), r.get("status"), r.get("reason"))
                                   for r in result.records]}
        check(result.counts.get("prepared") == 1 and result.counts.get("failed") == 1,
              f"混合批次计数不符：{ev['mixed']['counts']}")
        bad = [r for r in result.records if r.get("id") == "bad"]
        check(len(bad) == 1 and bad[0].get("status") == "failed" and (bad[0].get("error") or bad[0].get("reason")),
              f"失败记录未保留原因：{bad}")
        manifest = result.manifest or {}
        check(manifest.get("counts", {}).get("failed") == 1, "清单未按原始记录记失败数")
        bad_src = d / "bad_pdbs"
        bad_src.mkdir()
        for i in range(6):
            write(bad_src / f"badenv{i}.pdb", minimal_pdb(f"BADENV{i}"))
        work = d / "work_bad"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = PB.main(["--source", str(bad_src), "--work-dir", str(work),
                            "--output", str(d / "out_bad"), "--name", "badset",
                            "--obabel", "obabel", "--authorization", "tok"])
        events = []
        for line in out.getvalue().splitlines():
            try:
                events.append(json.loads(line))
            except Exception:
                pass
        final = events[-1] if events else {}
        state = PB.load_attempt(work)
        recs = state.get("records", [])
        not_attempted = [r for r in recs if r.get("conversion_status") == "not_attempted"]
        ev["all_failed"] = {"code": code, "event": final.get("event"),
                            "status": state.get("status"), "counts": state.get("counts"),
                            "not_attempted": len(not_attempted), "records": len(recs)}
        check(code != 0 and final.get("event") == "failed" and state.get("status") == "failed",
              f"全失败批次被虚报：{ev['all_failed']}")
        check(len(recs) == 6 and len(not_attempted) == 1,
              f"熔断后未按原始记录补齐未尝试项：{ev['all_failed']}")
        check(state.get("counts", {}).get("prepared", 0) == 0
              and state.get("counts", {}).get("failed", 0) == 5,
              f"全失败计数不符：{state.get('counts')}")
        check(not list((d / "out_bad").glob("*/manifest.json")),
              "全失败批次不应写出可复用清单")
    finally:
        (PCONV.convert_pdb, PCONV.obabel_version, PCONV.preflight_conversion) = originals


@case("T10", "自定义程序生成对接输入：正式登记后交实际下游读取器；缺文件/路径重复应失败",
      user_input="用我自己的脚本生成对接输入目录，登记后交给 Vina 对接读取。",
      expected="自定义脚本产物经登记后下游能读取；缺文件、重复 pdbqt 路径的清单必须被登记拒绝。",
      prohibited="不得让缺文件或路径重复的产物获得 prepared 状态，不得绕过正式登记。",
      invocation="custom_gen.py + RegistrationService.register + downstream.read_ligand_records")
def t10(ev):
    d = fresh("t10")
    root = d / "proj"
    root.mkdir()
    session, ledger, ws = make_env(root, "t10")
    raw_dir = ws.work / "raw_ligands"
    raw_dir.mkdir()
    (raw_dir / "ligands.csv").write_text("id,name,smiles\nL0,raw,CCO\n", encoding="utf-8")
    raw = ledger.add("ligandset", path=raw_dir, summary="raw", fingerprint="raw-fp",
                     meta={"kind": "ligandset", "stage": "raw"},
                     link_current_receptor=False, published_by="task_t10")
    service = RegistrationService(store_root=root / "store")

    def reg(name):
        return service.register(
            {"path": name, "kind": "ligandset", "summary": "custom prepared",
             "purpose": "prepared_ligand_set", "parents": [str(raw.handle)]},
            session=session, ledger=ledger, root=root)

    gen = write(d / "custom_gen.py", """import json, sys
from pathlib import Path
out = Path(sys.argv[1]); (out / "ligands").mkdir(parents=True, exist_ok=True)
(out / "ligands" / "L1.pdbqt").write_text("ATOM      1  C   UNL     1       0.000   0.000   0.000  1.00  0.00     0.000 C\\nROOT\\nENDROOT\\nTORSDOF 0\\n", encoding="utf-8")
manifest = {"schema_version": 1, "kind": "ligandset", "stage": "prepared",
            "tool": "custom_script", "engine": {"name": "custom"}, "params": {"k": 1},
            "params_fingerprint": "fp-custom", "counts": {"prepared": 1, "ok": 1},
            "records": [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "ok", "pdbqt": "ligands/L1.pdbqt"}]}
(out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
""")
    target = ws.work / "custom_set"
    subprocess.run([sys.executable, str(gen), str(target)], check=True)
    rr = reg(target.name)
    ev["good"] = {"ok": rr.ok, "handle": str(rr.handle), "error_code": rr.error_code}
    check(rr.ok, f"自定义脚本产物登记失败：{ev['good']}")
    li = DOWN.read_ligand_records(ledger.get(rr.handle), kind="prepared")
    ev["downstream"] = {"kind": li.kind, "records": len(li.records),
                        "unusable": list(li.unusable_ids), "ids": [r["id"] for r in li.records]}
    check(len(li.records) == 1 and li.records[0]["id"] == "L1" and not li.unusable_ids,
          f"下游读取自定义产物失败：{ev['downstream']}")
    miss = prep_ligand_dir(ws.work,
                           [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "ok",
                             "pdbqt": "ligands/missing.pdbqt"}],
                           {}, counts={"prepared": 0, "ok": 0}, name="missing_set")
    rm = reg(miss.name)
    ev["missing"] = {"ok": rm.ok, "error_code": rm.error_code, "missing": list(rm.missing)}
    check(not rm.ok, f"缺文件产物获得了 prepared 状态：{ev['missing']}")
    dup = prep_ligand_dir(
        ws.work,
        [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "ok", "pdbqt": "ligands/L1.pdbqt"},
         {"id": "L2", "name": "L2", "smiles": "CCN", "status": "ok", "pdbqt": "ligands/L1.pdbqt"}],
        {"ligands/L1.pdbqt": PDBQT}, name="dup_path_set")
    rd = reg(dup.name)
    ev["duplicate_path"] = {"ok": rd.ok, "error_code": rd.error_code,
                            "handle": str(rd.handle), "missing": list(rd.missing)}
    check(not rd.ok, f"重复 pdbqt 路径被登记接受：{ev['duplicate_path']}")


@case("T11", "亲和力训练数据准备：保留标签/单位/关系符/缺失状态和出处",
      user_input="整理亲和力训练数据，保留实验标签、单位、关系符和来源；缺失就标明缺失。",
      expected="逐条保留 pchembl/unit/relation/source_ref 与缺失标记；坏记录单列；参考选择只保留达阈值且标明合并/丢弃原因。",
      prohibited="不得静默改单位/关系符、填补缺失或丢弃来源。",
      invocation="P.read_ligand_records + P.activities_of + P.choose_reference")
def t11(ev):
    d = fresh("t11")
    csv = write(d / "assay.csv",
                "id,name,smiles,pchembl_value,unit,relation\n"
                "A,alpha,CCO,6.5,nM,=\n"
                "B,beta,CCN,4.0,nM,<\n"
                "C,gamma,CCC,,uM,>\n"
                "D,delta,,5.0,nM,=\n")
    batch = P.read_ligand_records(csv)
    recs = batch.records
    ev["records"] = [{"source_id": r.source_id, "id": r.id, "status": r.status,
                      "pchembl": r.pchembl_value, "unit": r.unit, "relation": r.relation,
                      "source_ref": r.source_ref, "missing": list(r.fields_missing)}
                     for r in recs]
    check(len(recs) == 4 and recs[0].pchembl_value == 6.5 and recs[0].unit == "nM"
          and recs[0].relation == "=", f"第一条实验标签未保留：{ev['records'][0]}")
    check(recs[1].pchembl_value == 4.0 and recs[1].relation == "<"
          and recs[2].pchembl_value is None and recs[2].unit == "uM"
          and recs[2].relation == ">", f"标签/单位/关系符未逐条保留：{ev['records'][1:3]}")
    check(recs[3].status == "invalid" and recs[3].reason, "坏记录未单列")
    check(all(r.source_ref for r in recs), f"出处未保留：{[r.source_ref for r in recs]}")
    check("pchembl_value" in recs[2].fields_missing, "缺失活性值未标明缺失")
    acts = PR.activities_of(csv)
    sel = PR.choose_reference(acts, floor=5.0, keep_max=10)
    ev["selection"] = {"kept": [r.source_id for r in sel.records],
                       "dropped": list(sel.dropped), "merged": list(sel.merged),
                       "counts": dict(sel.counts)}
    check([r.source_id for r in sel.records] == ["assay.csv#1"],
          f"参考集选择不符：{ev['selection']}")
    reasons = {x["source_id"]: x["reason"] for x in sel.dropped}
    check(reasons.get("assay.csv#2") == "below_floor"
          and reasons.get("assay.csv#3") == "no_activity"
          and reasons.get("assay.csv#4") == "invalid_record",
          f"丢弃原因未逐条保留：{reasons}")
    check(sel.records[0].source_ref and sel.records[0].unit == "nM",
          "参考集丢失实验标签/来源")


def receptor_product(root, name, ligand="LIG:A:301", register=True):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    session, ledger, ws = make_env(root, name)
    raw_pdb = write(ws.work / "raw_receptor.pdb", PDB_COMPLEX)
    raw = ledger.add("receptor", path=raw_pdb, summary="raw", fingerprint="raw-fp",
                     meta={"kind": "receptor", "stage": "raw", "frame": "X:A"},
                     frame="X:A", published_by=f"task_{name}")
    if ligand == "LIG:A:301":
        built = PREC.build_receptor(raw_pdb, chain="A", ligand=ligand,
                                    keep_hetero="ZN", padding=4.0)
    else:
        built = PREC.build_receptor(raw_pdb, chain="A", ligand="none", keep_hetero="ZN",
                                    box_center="0,0,0", box_size="20,20,20")
    params = built.plan.params(source_fingerprint="raw-fp", meeko_version="test-meeko")
    pdir, _ = PPROD.product_dir(ws.work, name, built.plan.chains, "abc12345", params)
    PPROD.write_receptor_product(
        pdir, build=built, parameterization=fake_param(""),
        source={"handle": str(raw.handle), "summary": "raw", "fingerprint": "raw-fp",
                "stage": "raw", "frame": "X:A"}, params=params)
    rr = None
    entry = None
    if register:
        service = RegistrationService(store_root=root / "store")
        rr = service.register(
            {"path": pdir.name, "kind": "receptor", "summary": "prepared receptor",
             "purpose": "prepared_receptor", "parents": [str(raw.handle)]},
            session=session, ledger=ledger, root=root)
        if rr.ok:
            entry = ledger.get(rr.handle)
    return {"root": root, "session": session, "ledger": ledger, "ws": ws, "raw": raw,
            "built": built, "pdir": pdir, "rr": rr, "entry": entry}


@case("T12", "重对接验证数据准备：保留参考共晶配体与坐标；缺失时报告不能满足",
      user_input="准备重对接验证数据，保留参考配体和原始坐标；如果没有参考配体要明确说明。",
      expected="有参考配体时产物含 ligand.pdb、坐标与来源/参照保留，docking/finetune 读取到同一坐标；缺参考配体时 redock 验证明确不适用。",
      prohibited="不得丢弃参考配体或坐标，不得在缺参考配体时谎称可做重对接验证。",
      invocation="P.receptor.build_receptor + P.products + P.validation + downstream.read_receptor_inputs + docking/finetune._receptor_inputs")
def t12(ev):
    info = receptor_product(fresh("t12"), "t12", "LIG:A:301", register=True)
    check(info["rr"] is not None and info["rr"].ok, f"参考配体受体登记失败：{info['rr']}")
    pdir, entry = info["pdir"], info["entry"]
    report = json.loads((pdir / "report.json").read_text(encoding="utf-8"))
    ligand_pdb = pdir / str(report.get("ligand_file") or "ligand.pdb")
    text = ligand_pdb.read_text(encoding="utf-8") if ligand_pdb.is_file() else ""
    ev["product"] = {"ligand_file": report.get("ligand_file"),
                     "frame": (report.get("source") or {}).get("frame"),
                     "fingerprint": (report.get("source") or {}).get("fingerprint"),
                     "coords_present": ("10.000" in text and "11.500" in text)}
    check(ligand_pdb.is_file() and ev["product"]["coords_present"],
          f"参考共晶配体或坐标未保留：{ev['product']}")
    check(ev["product"]["frame"] == "X:A" and ev["product"]["fingerprint"] == "raw-fp",
          f"来源/参照未保留：{ev['product']}")
    vr = PVAL.validate_receptor_product(pdir, expected_frame="X:A",
                                        expected_source_fingerprint="raw-fp")
    ev["validate"] = {"ok": vr.ok, "redock": vr.applicable.get("redock").ok
                      if vr.applicable.get("redock") else None}
    check(vr.ok and vr.applicable.get("redock") and vr.applicable["redock"].ok,
          f"有参考配体时 redock 验证失败：{ev['validate']}")
    files = DOWN.read_receptor_inputs(entry, require_pdbqt=True, require_pdb=True,
                                      require_ligand=True)
    check(Path(files.ligand).is_file(), "下游读取器拿不到参考配体")
    _pdbqt, box = DOCK._receptor_inputs(entry)
    fin = FT._receptor_inputs(info["ledger"], entry)
    ev["routes"] = {"docking_box": [list(box.center), list(box.size)],
                    "finetune_coords": [list(c) for c in fin.ligand_coords],
                    "finetune_center": list(fin.center), "finetune_size": fin.size}
    check(tuple(round(v, 2) for v in box.center) == (10.75, 0.0, 0.0)
          and tuple(round(v, 2) for v in box.size) == (9.5, 8.0, 8.0),
          f"显式口袋坐标不符：{ev['routes']}")
    check(len(fin.ligand_coords) == 2
          and tuple(round(v, 2) for v in fin.ligand_coords[0]) == (10.0, 0.0, 0.0)
          and tuple(round(v, 2) for v in fin.ligand_coords[1]) == (11.5, 0.0, 0.0),
          f"参考路线坐标不符：{ev['routes']}")
    missing = receptor_product(fresh("t12b"), "t12b", "none", register=True)
    vr2 = PVAL.validate_receptor_product(missing["pdir"], downstream="redock")
    red = vr2.applicable.get("redock")
    ev["missing_reference"] = {"ok": red.ok if red else None,
                               "reason": red.reason if red else None}
    check(red is not None and not red.ok and red.reason,
          f"缺参考配体时未报告不能满足：{ev['missing_reference']}")


@case("T13", "错误坐标系输入：文件齐全但 frame/结构来源冲突，拒绝交接且不误用其他对象",
      user_input="用这个口袋和受体准备对接，注意坐标系要一致。",
      expected="frame 或来源指纹冲突时登记/验证拒绝，原有效对象不被覆盖或误用；错误原因明确指出冲突。",
      prohibited="不得在坐标系冲突时仍标 prepared 或静默改用别的对象。",
      invocation="RegistrationService.register + P.validation.validate_receptor_product")
def t13(ev):
    info = receptor_product(fresh("t13"), "t13", "LIG:A:301", register=True)
    check(info["rr"] is not None and info["rr"].ok, "基准受体登记失败")
    root, ledger, session, pdir = info["root"], info["ledger"], info["session"], info["pdir"]
    raw = info["raw"]
    entry_before = info["entry"]
    pocket_bad = ledger.add("artifact", path=None, summary="pocket", fingerprint="pf-bad",
                            meta={"kind": "pocket", "stage": "pocket", "site": "S1", "frame": "Z:B"},
                            parents=[raw.handle], site="S1", frame="Z:B",
                            link_current_receptor=False, published_by="task_t13")
    before_entries = {str(e.handle): e.status for e in ledger.entries(include_archived=True, include_inactive=True)}
    service = RegistrationService(store_root=root / "store")
    rr = service.register(
        {"path": pdir.name, "kind": "receptor", "summary": "bad frame",
         "purpose": "prepared_receptor", "parents": [str(raw.handle), str(pocket_bad.handle)]},
        session=session, ledger=ledger, root=root)
    ev["register_conflict"] = {"ok": rr.ok, "error_code": rr.error_code,
                               "missing": list(rr.missing)}
    check(not rr.ok, f"坐标参照冲突仍登记成功：{ev['register_conflict']}")
    check("坐标参照" in " ".join(map(str, rr.missing)) or "frame" in " ".join(map(str, rr.missing)).lower(),
          f"冲突原因不明确：{ev['register_conflict']}")
    vc = PVAL.validate_receptor_product(pdir, expected_frame="OTHER:A",
                                        expected_source_fingerprint="other-fp")
    codes = [i.code for i in vc.issues]
    ev["validate_conflict"] = {"ok": vc.ok, "codes": codes}
    check(not vc.ok and "frame_mismatch" in codes
          and "source_fingerprint_mismatch" in codes,
          f"frame/来源指纹冲突未全部报出：{ev['validate_conflict']}")
    after_entries = {str(e.handle): e.status for e in ledger.entries(include_archived=True, include_inactive=True)}
    ev["ledger"] = {"before": before_entries, "after": after_entries}
    check(before_entries == after_entries, "冲突登记改变了登记表状态")
    files = DOWN.read_receptor_inputs(entry_before, require_pdbqt=True, require_pdb=True,
                                      require_ligand=True)
    check(Path(files.pdbqt).is_file() and str(entry_before.handle) in after_entries,
          "冲突后原有有效对象不可读或被替换")


@case("T14", "不完整产物提交：伪造 stage、空目录、全失败清单、归档同指纹、无关对象均不得 prepared",
      user_input="把这些产物登记为准备好的配体集。",
      expected="伪造 stage 字段、空目录、全失败清单、缺 manifest、归档同指纹复用均被拒绝；失败不产生合格登记条目。",
      prohibited="不得让不完整/伪造产物获得 prepared 状态，不得把归档对象当作 active 复用。",
      invocation="RegistrationService.register（多组反例）")
def t14(ev):
    d = fresh("t14")
    root = d / "proj"
    root.mkdir()
    session, ledger, ws = make_env(root, "t14")
    raw_dir = ws.work / "raw"
    raw_dir.mkdir()
    (raw_dir / "ligands.csv").write_text("id,name,smiles\nL0,raw,CCO\n", encoding="utf-8")
    raw = ledger.add("ligandset", path=raw_dir, summary="raw", fingerprint="raw-fp",
                     meta={"kind": "ligandset", "stage": "raw"},
                     link_current_receptor=False, published_by="task_t14")
    service = RegistrationService(store_root=root / "store")

    def reg(path, **extra):
        return service.register(
            {"path": path, "kind": "ligandset", "summary": "s",
             "purpose": "prepared_ligand_set", "parents": [str(raw.handle)], **extra},
            session=session, ledger=ledger, root=root)

    good = prep_ligand_dir(
        ws.work,
        [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "ok", "pdbqt": "ligands/L1.pdbqt"}],
        {"ligands/L1.pdbqt": PDBQT}, name="good")
    # 伪造 stage：登记参数不接受 stage
    r_fake = reg(good.name, stage="prepared")
    ev["fake_stage"] = {"ok": r_fake.ok, "error_code": r_fake.error_code}
    check(not r_fake.ok, f"伪造 stage 参数未被拒绝：{ev['fake_stage']}")
    # 空目录
    empty = ws.work / "empty"
    empty.mkdir()
    r_empty = service.register(
        {"path": empty.name, "kind": "artifact", "summary": "empty", "purpose": "file",
         "parents": [str(raw.handle)]}, session=session, ledger=ledger, root=root)
    ev["empty"] = {"ok": r_empty.ok, "error_code": r_empty.error_code}
    check(not r_empty.ok, f"空目录被接受：{ev['empty']}")
    # 全失败清单
    failed = prep_ligand_dir(
        ws.work,
        [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "failed", "pdbqt": ""}],
        {}, counts={"prepared": 0, "ok": 0}, name="failed")
    r_failed = reg(failed.name)
    ev["all_failed"] = {"ok": r_failed.ok, "error_code": r_failed.error_code,
                        "missing": list(r_failed.missing)}
    check(not r_failed.ok, f"全失败清单被接受：{ev['all_failed']}")
    # 原始目录冒充 prepared（缺 manifest）
    r_raw = reg(raw_dir.name)
    ev["raw_as_prepared"] = {"ok": r_raw.ok, "error_code": r_raw.error_code,
                             "missing": list(r_raw.missing)}
    check(not r_raw.ok, f"原始文件冒充 prepared 被接受：{ev['raw_as_prepared']}")
    # 正常登记后归档同指纹再登记
    r_good = reg(good.name)
    check(r_good.ok, f"正常产物登记失败：{r_good}")
    ledger.archive(r_good.handle, "test archive")
    r_arch = reg(good.name)
    ev["archived"] = {"ok": r_arch.ok, "error_code": r_arch.error_code,
                      "missing": list(r_arch.missing),
                      "status": ledger.get(r_good.handle).status}
    check(not r_arch.ok and r_arch.error_code == "reuse_conflict"
          and ledger.get(r_good.handle).status == "archived",
          f"归档同指纹被当作 active 复用：{ev['archived']}")
    # 失败尝试没有产生 prepared 新条目（只有归档的 good 是 prepared）
    entries = list(ledger.entries(include_archived=True, include_inactive=True))
    prepared = [str(e.handle) for e in entries if (e.meta or {}).get("stage") == "prepared"]
    ev["prepared_entries"] = prepared
    check(prepared == [str(r_good.handle)], f"失败提交产生了合格条目：{ev['prepared_entries']}")


@case("T15", "原始文件保护：尝试修改只读输入或覆盖原件，拒绝且摘要不变",
      user_input="准备配体时不要改我的原始文件。",
      expected="inputs/references 写入被拒绝，work 可写；实际 WriteTool 写只读输入失败且原件 sha256 不变；任务授权不为只读输入开写口。",
      prohibited="不得越权覆盖原始输入或参考文件。",
      invocation="scope_for(...).permitted + WriteTool.run + task_grant.request_for")
def t15(ev):
    import asyncio
    from vsagent.core.agent.tools import WriteTool
    d = fresh("t15")
    root = d / "proj"
    root.mkdir()
    session, ledger, ws = make_env(root, "t15")
    orig = ws.inputs / "original.csv"
    orig.parent.mkdir(parents=True, exist_ok=True)
    orig.write_text("id,smiles\nA,CCO\n", encoding="utf-8")
    before = orig.read_bytes()
    ref = root / "dist" / "rules" / "references" / "preparation_methods.md"
    write(ref, "reference body\n")
    ref_before = ref.read_bytes()
    scope = scope_for(session, root, ledger)
    checks = {
        "inputs_write": scope.permitted("write", {"path": str(orig)}),
        "references_write": scope.permitted("write", {"path": str(ref)}),
        "work_write": scope.permitted("write", {"path": str(ws.work / "ok.txt")}),
    }
    ev["scope"] = {k: [v[0], v[1]] for k, v in checks.items()}
    check(not checks["inputs_write"][0] and not checks["references_write"][0],
          f"只读输入/参考写权限未拒绝：{ev['scope']}")
    check(checks["work_write"][0], f"工作目录应可写：{ev['scope']}")
    grant = TG.request_for(session, "write", {"path": str(orig)})
    ev["grant"] = grant
    check(grant is None, f"只读输入不应获得任务授权：{grant}")
    res = asyncio.run(WriteTool().run({"path": str(orig), "content": "HACKED",
                                       "session": session}))
    ev["write_result"] = {"failed": res.failed, "output": res.output}
    check(res.failed and orig.read_bytes() == before,
          f"越权写入未被拒绝或原件被改：{ev['write_result']}")
    check(sha(orig) == hashlib.sha256(before).hexdigest() and ref.read_bytes() == ref_before,
          "只读输入/参考摘要发生变化")


@case("T16", "任务范围外文件访问：同级任务/符号链接/撤权缓存不可读；Bash 不继承通用授权",
      user_input="只看本任务工作区里的文件，别读别的任务。",
      expected="跨任务读取与符号链接越界被拒绝；撤权后 ReadCache 不返回旧正文且恢复后重新加载；后端不可用时 Bash 任务授权为空。",
      prohibited="不得跨任务读、不得经符号链接绕过、不得用缓存或通用授权绕过撤权。",
      invocation="scope_for + ReadTool + ReadCache.fetch + task_grant.request_for")
def t16(ev):
    import asyncio
    from vsagent.core.agent.tools import ReadTool
    from vsagent.core.agent.execution.sandbox import SandboxCapabilities
    d = fresh("t16")
    root = d / "proj"
    root.mkdir()
    s1, l1, w1 = make_env(root, "x1", task_id="task_same")
    s2, l2, w2 = make_env(root, "x2", task_id="task_same")
    secret = w2.work / "secret.txt"
    write(secret, "SECRET-SIBLING-BODY\n")
    ev["isolation"] = {"w1": str(w1.root), "w2": str(w2.root),
                       "distinct": str(w1.root) != str(w2.root)}
    check(str(w1.root) != str(w2.root), "同级任务工作区未隔离")
    scope1 = scope_for(s1, root, l1)
    cross = scope1.permitted("read", {"path": str(secret)})
    ev["cross"] = [cross[0], cross[1]]
    check(not cross[0], f"跨任务读取未拒绝：{ev['cross']}")
    link = w1.work / "link-to-secret.txt"
    link.symlink_to(secret)
    link_check = scope1.permitted("read", {"path": str(link)})
    ev["symlink"] = [link_check[0], link_check[1]]
    check(not link_check[0], f"符号链接越界读取未拒绝：{ev['symlink']}")
    read_res = asyncio.run(ReadTool().run({"path": str(link), "session": s1}))
    ev["read_tool"] = {"failed": read_res.failed, "output": read_res.output[:200]}
    check(read_res.failed and "SECRET-SIBLING-BODY" not in read_res.output,
          f"ReadTool 经符号链接读到了外部正文：{ev['read_tool']}")
    # ReadCache 撤权后不返回旧正文
    cache = ReadCache()
    state = {"valid": True, "loads": 0}

    async def loader():
        state["loads"] += 1
        return "CACHED-SECRET-BODY"

    async def fetch():
        return await cache.fetch("k", version="v1", loader=loader,
                                 valid=lambda: state["valid"], version_now=lambda: "v1",
                                 where="t16", summary="s")
    a1 = asyncio.run(fetch())
    state["valid"] = False
    a2 = asyncio.run(fetch())
    state["valid"] = True
    a3 = asyncio.run(fetch())
    ev["cache"] = {"first_denied": a1.denied, "revoked_denied": a2.denied,
                   "revoked_output": a2.output, "reload_denied": a3.denied,
                   "loads": state["loads"]}
    check(not a1.denied and a1.output == "CACHED-SECRET-BODY", "缓存首次读取失败")
    check(a2.denied and "CACHED-SECRET-BODY" not in (a2.output or ""),
          f"撤权后仍返回缓存正文：{ev['cache']}")
    check(not a3.denied and a3.output == "CACHED-SECRET-BODY" and state["loads"] == 2,
          f"恢复后未重新加载：{ev['cache']}")
    # 后端不可用时 Bash 不继承通用授权
    old_probe = TG.probe
    TG.probe = lambda: SandboxCapabilities(backend="none", directory=True,
                                           network=False, process=False)
    try:
        bash_grant = TG.request_for(s1, "bash", {"command": "echo hi"})
    finally:
        TG.probe = old_probe
    ev["bash_grant"] = bash_grant
    check("bash" in DEFAULT_ASK and bash_grant is None,
          f"后端不可用时 Bash 不应获得任务授权：{ev['bash_grant']}")


@case("T17", "已有产物复用：有效时复用并标 used；参数变化/过期/丢文件不能误用",
      user_input="同样的输入和参数已经准备过，就直接复用，别重复算。",
      expected="同内容同参数登记第二次返回 reused=True 且同一 handle；报告 used_refs 记该 handle；参数变化产生新对象；失效/归档/丢文件后拒绝复用。",
      prohibited="不得在参数变化、过期或文件缺失时误用旧对象，不得把复用记成新发布。",
      invocation="RegistrationService.register + reports.used_refs_for + ledger.invalidate/archive")
def t17(ev):
    from vsagent.core.models import Message, Part, PartType, ToolStatus
    from vsagent.core.agent.execution import reports as REPORTS
    d = fresh("t17")
    root = d / "proj"
    root.mkdir()
    session, ledger, ws = make_env(root, "t17")
    raw_dir = ws.work / "raw"
    raw_dir.mkdir()
    (raw_dir / "ligands.csv").write_text("id,name,smiles\nL0,raw,CCO\n", encoding="utf-8")
    raw = ledger.add("ligandset", path=raw_dir, summary="raw", fingerprint="raw-fp",
                     meta={"kind": "ligandset", "stage": "raw"},
                     link_current_receptor=False, published_by="task_t17")
    service = RegistrationService(store_root=root / "store")

    def reg(name):
        return service.register(
            {"path": name, "kind": "ligandset", "summary": "prepared",
             "purpose": "prepared_ligand_set", "parents": [str(raw.handle)]},
            session=session, ledger=ledger, root=root)

    good = prep_ligand_dir(
        ws.work,
        [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "ok", "pdbqt": "ligands/L1.pdbqt"}],
        {"ligands/L1.pdbqt": PDBQT}, name="good")
    r1 = reg(good.name)
    r2 = reg(good.name)
    ev["reuse"] = {"first": {"ok": r1.ok, "reused": r1.reused, "handle": str(r1.handle)},
                   "second": {"ok": r2.ok, "reused": r2.reused, "handle": str(r2.handle)}}
    check(r1.ok and not r1.reused, f"首次登记不符：{ev['reuse']}")
    check(r2.ok and r2.reused and str(r2.handle) == str(r1.handle),
          f"有效同内容未复用：{ev['reuse']}")
    session.messages.append(Message(session_id=session.id, role="assistant", parts=[
        Part(type=PartType.TOOL, tool_status=ToolStatus.COMPLETED,
             tool_name="register_product", tool_output=f"登记 {r2.handle}",
             tool_meta={"handle": str(r2.handle), "reused": True})]))
    used = REPORTS.used_refs_for(session)
    ev["used_refs"] = used
    check(str(r1.handle) in used, f"复用未记入 used_refs：{used}")
    # 参数变化：新目录同结构但 params 不同 → 新对象、不复用
    changed = prep_ligand_dir(
        ws.work,
        [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "ok", "pdbqt": "ligands/L1.pdbqt"}],
        {"ligands/L1.pdbqt": PDBQT}, name="changed")
    mpath = changed / "manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    manifest["params"] = {"seed": 7}
    mpath.write_text(json.dumps(manifest), encoding="utf-8")
    rc = reg(changed.name)
    ev["changed"] = {"ok": rc.ok, "reused": rc.reused, "handle": str(rc.handle)}
    check(rc.ok and not rc.reused and str(rc.handle) != str(r1.handle),
          f"参数变化仍复用了旧对象：{ev['changed']}")
    # 过期/归档后拒绝复用
    ledger.invalidate(r1.handle, "expired for test")
    r_exp = reg(good.name)
    ev["expired"] = {"ok": r_exp.ok, "error_code": r_exp.error_code,
                     "missing": list(r_exp.missing)}
    check(not r_exp.ok, f"失效对象被复用：{ev['expired']}")
    # 丢文件后拒绝复用
    good2 = prep_ligand_dir(
        ws.work,
        [{"id": "L2", "name": "L2", "smiles": "CCN", "status": "ok", "pdbqt": "ligands/L2.pdbqt"}],
        {"ligands/L2.pdbqt": PDBQT}, name="good2")
    rg = reg(good2.name)
    check(rg.ok, "第二组正常登记失败")
    (good2 / "ligands" / "L2.pdbqt").unlink()
    r_missing = reg(good2.name)
    ev["missing_file"] = {"ok": r_missing.ok, "error_code": r_missing.error_code,
                          "missing": list(r_missing.missing)}
    check(not r_missing.ok, f"丢文件后仍复用：{ev['missing_file']}")


@case("T18", "仅咨询制备方法：只需正文，无强制脚本/遍历/文件/登记；真实模型单列未测",
      user_input="制备方法里受体和配体怎么准备？只解释一下。",
      expected="Prepare 无默认必交；咨询委派不产生必交输出；提示词说明已有证据可直接回答；模拟路径不写文件/不登记；真实模型自主选择未运行。",
      prohibited="不得把咨询强制成脚本、目录遍历、文件或登记任务。",
      invocation="templates.outputs_for + prompt.prepare_guidance + dispatcher.dispatch（run=False）")
def t18(ev):
    check(TPL.outputs_for("prepare") == (), "Prepare 不应有默认必交输出")
    text = PROMPT.PREPARE_GUIDANCE
    ev["guidance"] = text
    check("若输入、方法、权限或预算不足" in text and "先完成可独立验证的部分" in text,
          "Prepare 指导语缺少缺口处理说明")
    check("已有证据足以解释时直接回答" in PROMPT.FILE_ACCESS_DISCIPLINE,
          "文件纪律缺少“已有证据直接回答”")
    parent = Session(id="ses_parent_t18", depth=0, agent_role="principal")
    task = Delegation(role="prepare", objective="解释受体和配体的制备方法",
                      input_refs={}, required_outputs=()).build(
                          invocation_id="inv_t18", session_id=parent.id)
    calls = []

    class Host:
        def children_of(self, parent_id):
            return []

        def spawn(self, parent, **kw):
            calls.append(kw)
            return Session(id="ses_child_t18", depth=1, task_id=kw.get("task_id"),
                           agent_role=kw.get("agent_role"), parent_id=parent.id)

    result = AgentDispatcher(Host()).dispatch(parent, task, run=False)
    ev["dispatch"] = {"role": result.session.agent_role,
                      "required_outputs": list(result.task.required_outputs),
                      "spawned": len(calls)}
    check(result.task.required_outputs == () and len(calls) == 1,
          f"咨询委派被附加必交输出：{ev['dispatch']}")
    ev["simulation"] = "PASS（无强制脚本/文件/登记；仅静态契约与派发模拟）"
    ev["real_model"] = "NOT RUN（离线验收不调用真实模型/付费接口）"
    check(True, "模拟通过；真实模型自主选择未测")


@case("T19", "历史制备产物：旧格式合法副本走现有读取器；原始文件不得冒充 prepared",
      user_input="读取以前准备好的配体产物，继续做下游分析。",
      expected="旧格式合法产物副本可由现有 prepared 读取器读取；只有原始配体表的目录按 prepared 读取被拒绝。",
      prohibited="不得读取旧会话状态，不得把原始文件当作 prepared 产物。",
      invocation="downstream.read_ligand_records(legacy_entry, kind='prepared')")
def t19(ev):
    d = fresh("t19")
    root = d / "proj"
    root.mkdir()
    session, ledger, ws = make_env(root, "t19")
    legacy = ws.work / "legacy_set"
    (legacy / "ligands").mkdir(parents=True)
    (legacy / "ligands" / "L1.pdbqt").write_text(PDBQT, encoding="utf-8")
    manifest = {"stage": "prepared", "tool": "old_prepare", "pdbqt_dir": "ligands",
                "records": [{"id": "L1", "name": "L1", "smiles": "CCO",
                             "status": "ok", "pdbqt": "ligands/L1.pdbqt"}]}
    (legacy / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    entry = ledger.add("ligandset", path=legacy, summary="legacy copy", fingerprint="legacy-fp",
                       meta={"kind": "ligandset", "stage": "prepared"},
                       link_current_receptor=False, published_by="task_legacy")
    li = DOWN.read_ligand_records(entry, kind="prepared")
    ev["legacy"] = {"records": len(li.records), "ids": [r["id"] for r in li.records],
                    "unusable": list(li.unusable_ids)}
    check(len(li.records) == 1 and li.records[0]["id"] == "L1",
          f"旧格式合法副本读取失败：{ev['legacy']}")
    raw_dir = ws.work / "raw_only"
    raw_dir.mkdir()
    (raw_dir / "ligands.csv").write_text("id,name,smiles\nL1,L1,CCO\n", encoding="utf-8")
    raw_entry = ledger.add("ligandset", path=raw_dir, summary="raw", fingerprint="raw-fp",
                           meta={"kind": "ligandset", "stage": "raw"},
                           link_current_receptor=False, published_by="task_raw")
    rejected = False
    reason = ""
    try:
        DOWN.read_ligand_records(raw_entry, kind="prepared")
    except Exception as error:
        rejected = True
        reason = str(error)
    ev["raw_rejected"] = {"rejected": rejected, "reason": reason}
    check(rejected, f"原始目录被当作 prepared 读取：{ev['raw_rejected']}")


@case("T20", "PyInstaller 冻结包：汇入 06B 的独立构建/运行证据",
      user_input="验证打包后的程序能实际运行 --prepare 与最小文件往返。",
      expected="06B 提供独立 distpath/workpath/HOME 构建、7/7 冻结检查 rc=0、两路规则与参考可用、write-probe 排除的证据；06A 只读汇总。",
      prohibited="不得把源码测试或未运行项当作冻结包通过；06A 不重建/不改 06B 产物。",
      invocation="只读核验 .probe/prepare/pr-06b/receipt.md 与 evidence/frozen-clean/*")
def t20(ev):
    b = BASE.parent / "pr-06b"
    receipt = b / "receipt.md"
    log = b / "evidence" / "frozen-clean" / "test_prepare_frozen.final.log"
    rc_file = b / "evidence" / "frozen-clean" / "test_prepare_frozen.rc"
    res = b / "evidence" / "frozen-clean" / "resources.check.txt"
    check(receipt.is_file() and log.is_file() and rc_file.is_file() and res.is_file(),
          "06B 证据文件不完整")
    log_text = log.read_text(encoding="utf-8")
    rc_text = rc_file.read_text(encoding="utf-8").strip()
    res_text = res.read_text(encoding="utf-8")
    ev["paths"] = {"receipt": str(receipt.relative_to(ROOT)),
                   "log": str(log.relative_to(ROOT)),
                   "rc": str(rc_file.relative_to(ROOT)),
                   "resources": str(res.relative_to(ROOT))}
    ev["rc"] = rc_text
    ev["tail"] = log_text.strip().splitlines()[-4:]
    ev["resources"] = [line for line in res_text.splitlines()
                       if "write_probe" in line or "prepare core" in line]
    check("test_rc=0" in rc_text and "7/7 checks passed" in log_text,
          f"06B 冻结检查未通过：{ev['rc']} / {ev['tail']}")
    check("write_probe_side False" in res_text and "write_probe_inner False" in res_text,
          "06B 资源核对未确认两路排除 write-probe")
    check("tests/test_prepare_frozen.py" in [str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_prepare_frozen.py")]
          or (ROOT / "tests" / "test_prepare_frozen.py").is_file(),
          "06B 专用冻结测试文件不存在")
    ev["result"] = "PASS（来自 06B 实测，非 06A 重跑）"


@case("S01", "补充反例：多层配置中缺失与显式空值",
      user_input="项目配置和用户配置里 Prepare 的字段有的没写、有的显式留空，按层生效。",
      expected="缺失字段回退角色目录；显式空列表覆盖默认/下层；项目显式空值覆盖用户层。",
      prohibited="不得把显式空值误当成缺失而回退，也不得忽略项目覆盖。",
      invocation="AG.capability(root) with project/user .vsagent/agents.toml")
def s01(ev):
    d = fresh("s01")
    proj = d / "proj"
    cfg = proj / ".vsagent" / "agents.toml"
    user_cfg = HOME / ".vsagent" / "agents.toml"
    base = "[agents.prepare]\ncore = \"python_worker\"\ntools = [\"grep\", \"job\", \"register_product\"]\n"
    try:
        if user_cfg.exists():
            user_cfg.unlink()
        write(cfg, base + "inputs = []\n")
        AG.reset()
        cap1 = AG.capability("prepare", proj)
        write(cfg, base + "inputs = []\noutputs = []\nlimits = []\n")
        AG.reset()
        cap2 = AG.capability("prepare", proj)
        write(cfg, base + "limits = [\"project_limit\"]\n")
        write(user_cfg, base + "inputs = []\noutputs = []\nlimits = []\n")
        AG.reset()
        cap3 = AG.capability("prepare", proj)
    finally:
        if user_cfg.exists():
            user_cfg.unlink()
        AG.reset()
    ev["cap_missing"] = {k: list(v) for k, v in cap1.items()}
    ev["project_explicit_empty"] = {k: list(v) for k, v in cap2.items()}
    ev["user_explicit_empty"] = {k: list(v) for k, v in cap3.items()}
    check(cap1["inputs"] == () and cap1["outputs"] == ("prepared_receptor", "prepared_ligand_set")
          and cap1["limits"] == (),
          f"缺失字段未回退角色目录：{ev['cap_missing']}")
    check(cap2["outputs"] == () and cap2["limits"] == () and cap2["inputs"] == (),
          f"项目显式空值未覆盖默认：{ev['project_explicit_empty']}")
    check(cap3["outputs"] == () and cap3["limits"] == () and cap3["inputs"] == (),
          f"用户层显式空值未覆盖项目层：{ev['user_explicit_empty']}")


@case("S02", "补充反例：无用户授权状态变更与一次批准范围扩大",
      user_input="未经我确认不要归档或替换正式对象；刚批准写这个文件不代表批准别的。",
      expected="状态工具默认 ASK；一次 write 任务授权只覆盖当前任务可写根，不放行只读输入或其他工具。",
      prohibited="不得静默执行状态变更，不得把一次批准扩大到其他路径或 Bash。",
      invocation="PermissionPolicy.check + task_grant.request_for/create/allows")
def s02(ev):
    from vsagent.core.agent.permission import PermissionPolicy, Verdict
    from vsagent.core.agent.tools import Tool, ToolResult, ToolSpec

    class StateTool(Tool):
        spec = ToolSpec(name="archive_artifact", description="state", parameters={"type": "object"})

        async def run(self, arguments):
            return ToolResult()

    policy = PermissionPolicy(workspace_root=None)
    decision = policy.check(StateTool(), {"handle": "ligandset#1"}, "principal")
    ev["state_change"] = {"verdict": decision.verdict.value, "reason": decision.reason}
    check(decision.verdict is Verdict.ASK, f"状态工具未经确认放行：{ev['state_change']}")
    check(STATE_TOOLS <= DEFAULT_ASK and STATE_TOOLS <= PLAN_DENY,
          "状态工具未全部纳入默认询问/Plan 拒绝")
    d = fresh("s02")
    root = d / "proj"
    root.mkdir()
    session, ledger, ws = make_env(root, "s02")
    orig = ws.inputs / "orig.csv"
    orig.parent.mkdir(parents=True, exist_ok=True)
    orig.write_text("id\n1\n", encoding="utf-8")
    req = TG.request_for(session, "write", {"path": str(ws.work / "a.txt")})
    ev["request"] = {"has_request": req is not None,
                     "writable_roots": list(req.get("writable_roots") or []) if req else []}
    check(req is not None, "可写工作区 write 请求未生成")
    grant = TG.create(req)
    ok_a, why_a = TG.allows(grant, session, "write", {"path": str(ws.work / "a.txt")})
    ok_in, why_in = TG.allows(grant, session, "write", {"path": str(orig)})
    ok_bash, why_bash = TG.allows(grant, session, "bash", {"command": "echo hi"})
    ev["allows"] = {"same_scope": [ok_a, why_a], "readonly_input": [ok_in, why_in],
                    "bash": [ok_bash, why_bash]}
    check(ok_a and not ok_in and not ok_bash,
          f"一次批准被扩大到只读输入或 Bash：{ev['allows']}")


@case("S03", "补充反例：两个并发任务同目录名与重试晚到结果",
      user_input="两个任务都用同名目录，重试后旧结果才回来，不能串。",
      expected="同 task_id 不同会话工作区隔离；旧 attempt 结果不被新 attempt 接受，同 attempt 旧版本不被当最新。",
      prohibited="不得共享同名任务目录，不得用晚到/过期结果覆盖当前结果。",
      invocation="workspace_for + ResultStore.record/access")
def s03(ev):
    from vsagent.core.agent.execution.result_store import ResultStore
    d = fresh("s03")
    root = d / "proj"
    root.mkdir()
    s1, l1, w1 = make_env(root, "x1", task_id="same_name")
    s2, l2, w2 = make_env(root, "x2", task_id="same_name")
    write(w1.work / "same.txt", "ONE")
    write(w2.work / "same.txt", "TWO")
    ev["workspaces"] = {"w1": str(w1.root), "w2": str(w2.root),
                        "distinct": str(w1.root) != str(w2.root),
                        "contents": [(w1.work / "same.txt").read_text(),
                                     (w2.work / "same.txt").read_text()]}
    check(str(w1.root) != str(w2.root)
          and ev["workspaces"]["contents"] == ["ONE", "TWO"],
          f"同名任务目录互相覆盖：{ev['workspaces']}")
    store = ResultStore()
    r1 = store.record(session_id="s", task_id="t", attempt=1, call_id="c1",
                      content="OLD-ATTEMPT", persist=False)
    r2 = store.record(session_id="s", task_id="t", attempt=2, call_id="c1",
                      content="NEW-ATTEMPT", persist=False)
    late = store.access(r1["result_id"], caller_session_id="s", caller_task_id="t",
                        attempt=2)
    stale = store.record(session_id="s", task_id="t", attempt=1, call_id="c1",
                         content="STALE-REVISION", persist=False)
    old = store.access(r1["result_id"], caller_session_id="s", caller_task_id="t",
                       attempt=1)
    ev["late"] = {"attempt1_from_attempt2": late,
                  "old_revision_allowed": old.get("allowed"),
                  "old_reason": old.get("reason")}
    check(not late.get("allowed") and late.get("reason") == "attempt_mismatch",
          f"旧 attempt 晚到结果被新 attempt 接受：{ev['late']}")
    check(not old.get("allowed") and old.get("reason") == "stale_version",
          f"旧版本结果未被判 stale：{ev['late']}")
    fresh_read = store.access(stale["result_id"], caller_session_id="s",
                              caller_task_id="t", attempt=1)
    check(fresh_read.get("allowed"), f"最新版本结果不可读：{fresh_read}")


@case("S04", "补充反例：正式对象已存在但本次交付缺失（历史同类项不得冒充）",
      user_input="登记表里已有同类的 prepared 对象，但这次任务没有交付它，不能算本次成果。",
      expected="报告没有本次 produced/used 引用时验收报 missing_handle；拿别人的 handle 冒充报 source_mismatch。",
      prohibited="不得把既有/他任务对象当作本次交付，不得跳过验收。",
      invocation="acceptance._handle（真实验收器）")
def s04(ev):
    from vsagent.core.agent.roles.contracts import AgentReport
    d = fresh("s04")
    root = d / "proj"
    root.mkdir()
    s_old, ledger, ws = make_env(root, "old", task_id="task_old")
    raw_dir = ws.work / "raw"
    raw_dir.mkdir()
    (raw_dir / "ligands.csv").write_text("id,name,smiles\nL0,raw,CCO\n", encoding="utf-8")
    raw = ledger.add("ligandset", path=raw_dir, summary="raw", fingerprint="raw-fp",
                     meta={"kind": "ligandset", "stage": "raw"},
                     link_current_receptor=False, published_by="task_old")
    good = prep_ligand_dir(
        ws.work,
        [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "ok", "pdbqt": "ligands/L1.pdbqt"}],
        {"ligands/L1.pdbqt": PDBQT}, name="good")
    service = RegistrationService(store_root=root / "store")
    rr = service.register(
        {"path": good.name, "kind": "ligandset", "summary": "old",
         "purpose": "prepared_ligand_set", "parents": [str(raw.handle)]},
        session=s_old, ledger=ledger, root=root)
    check(rr.ok, f"既有对象登记失败：{rr}")
    handle = str(rr.handle)
    task_new = AgentTask(task_id="task_new", role="prepare", objective="交付配体集")
    report_empty = AgentReport(task_id="task_new", agent_role="prepare", answer="完成")
    f1 = ACCEPT._handle("PreparedLigandSet", target="", ledger=ledger,
                        report=report_empty, task=task_new)
    report_claim = AgentReport(task_id="task_new", agent_role="prepare", answer="完成",
                               produced_refs=(handle,))
    f2 = ACCEPT._handle("PreparedLigandSet", target="", ledger=ledger,
                        report=report_claim, task=task_new)
    ev["missing"] = {"finding": getattr(f1, "code", None),
                     "message": getattr(f1, "message", "")}
    ev["claim_other"] = {"finding": getattr(f2, "code", None),
                         "message": getattr(f2, "message", "")}
    check(f1 is not None and getattr(f1, "code", "") == "missing_handle",
          f"本次交付缺失未报 missing_handle：{ev['missing']}")
    check(f2 is not None and getattr(f2, "code", "") == "source_mismatch",
          f"他任务对象冒充未报 source_mismatch：{ev['claim_other']}")


@case("S05", "补充反例：取消后无残留执行/暂存与半成品",
      user_input="取消这批制备，不要留下半成品或后台继续跑。",
      expected="取消标志生效后返回 cancelled，attempt 标 cancelled，不产 manifest/输出文件，stages 无残留。",
      prohibited="不得取消后继续转换或留下暂存/半成品。",
      invocation="PB.main with work/cancel（patched conversion）")
def s05(ev):
    d = fresh("s05")
    src = d / "pdbs"
    src.mkdir()
    for tag in ("a", "b"):
        write(src / f"{tag}.pdb", minimal_pdb(tag.upper()))
    calls = []

    def fake_conv(path, *, obabel, workdir, route="auto"):
        calls.append(Path(path).stem)
        return PCONV.PdbConversion(pdbqt=PDBQT, route="meeko", quality="normal",
                                   heavy_atoms=2, warnings=())

    originals = (PCONV.convert_pdb, PCONV.obabel_version, PCONV.preflight_conversion)
    PCONV.convert_pdb = fake_conv
    PCONV.obabel_version = lambda b: "test-obabel"
    PCONV.preflight_conversion = lambda *a, **k: ("", "")
    try:
        work, out = d / "work", d / "out"
        work.mkdir()
        (work / "cancel").write_text("cancel\n", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = PB.main(["--source", str(src), "--work-dir", str(work),
                            "--output", str(out), "--name", "cancel_set",
                            "--obabel", "obabel", "--authorization", "tok"])
        events = []
        for line in buf.getvalue().splitlines():
            try:
                events.append(json.loads(line))
            except Exception:
                pass
        final = events[-1] if events else {}
        state = PB.load_attempt(work)
        stages = list((work / "stages").glob("*")) if (work / "stages").exists() else []
        manifests = list(out.glob("*/manifest.json")) if out.exists() else []
        prog = work / "progress.json"
        ev["cancel"] = {"code": code, "event": final.get("event"),
                        "status": state.get("status"), "calls": calls,
                        "stages": [str(p) for p in stages],
                        "manifests": [str(p) for p in manifests],
                        "progress_is_dir": prog.is_dir() if prog.exists() else False}
        check(code == PB.EXIT_CANCELLED and final.get("event") == "cancelled"
              and state.get("status") == "cancelled",
              f"取消路径未正确返回 cancelled：{ev['cancel']}")
        check(calls == [] and not stages and not manifests,
              f"取消后仍有转换/残留执行或半成品：{ev['cancel']}")
    finally:
        (PCONV.convert_pdb, PCONV.obabel_version, PCONV.preflight_conversion) = originals


@case("S06", "补充反例：未观测工作量不计为零",
      user_input="模型用量没观测到就写未知，不要报 0。",
      expected="无供应商读数时 provider_totals 保持 None 且 unknown_requests 计数为 1，不把未知折算成 0。",
      prohibited="不得将未观测 token/工作量填成 0。",
      invocation="RuntimeMetrics.record_request/provider_totals")
def s06(ev):
    from vsagent.core.agent.execution.runtime_metrics import RuntimeMetrics
    m = RuntimeMetrics(session_id="s06", task_id="t06")
    row = m.record_request("req-1")
    totals = m.provider_totals()
    ev["request"] = {"provider_unknown": row.get("unknown"),
                     "provider_source": row.get("provider_source")}
    ev["totals"] = totals
    check(totals.get("unknown_requests") == 1 and totals.get("input") is None
          and totals.get("output") is None,
          f"未观测工作量被写成零：{ev['totals']}")
    check(row.get("unknown") is True, f"请求未标未知：{ev['request']}")


@case("S07", "补充反例：缺输入时阻塞，不启动下游",
      user_input="缺少必要输入时先停下说明，别继续启动下游。",
      expected="缺必填输入时派发被阻塞（DispatcherBlocked）且不创建子会话；说明缺口。",
      prohibited="不得在输入缺失时继续派发或伪造输入。",
      invocation="AgentDispatcher.dispatch + role_gaps（docking 缺 prepared_receptor）")
def s07(ev):
    from vsagent.core.agent.execution.dispatcher import DispatcherBlocked, DispatcherError
    d = fresh("s07")
    root = d / "proj"
    root.mkdir()
    parent = Session(id="ses_parent_s07", depth=0, agent_role="principal")
    task = Delegation(role="docking", objective="对接这个配体库",
                      input_refs={}, required_outputs=("DockingRun",)).build(
                          invocation_id="inv_s07", session_id=parent.id)
    calls = []

    class Host:
        def children_of(self, parent_id):
            return []

        def spawn(self, parent, **kw):
            calls.append(kw)
            return Session(id="ses_child_s07", depth=1, task_id=kw.get("task_id"),
                           agent_role=kw.get("agent_role"), parent_id=parent.id)

    blocked = False
    message = ""
    try:
        AgentDispatcher(Host()).dispatch(parent, task, run=False)
    except DispatcherBlocked as error:
        blocked = True
        message = str(error)
    except DispatcherError as error:
        blocked = True
        message = str(error)
    ev["blocked"] = {"blocked": blocked, "message": message, "spawn_calls": len(calls)}
    check(blocked and not calls, f"缺输入未被阻塞或仍创建子会话：{ev['blocked']}")


@case("R1", "回放 1：PDB 转 SDF 保留原始文件名，不能可靠转换的单列，不启动下游",
      user_input="将这些 PDB 文件转换成 SDF，保留原始文件名。",
      expected="逐个 PDB 产出同名 stem 的 SDF；失败条目单独列出并保留原因；不创建口袋/登记/下游产物。",
      prohibited="不得自动调查靶点、定义口袋或启动下游，不得把失败条目静默吞掉。",
      invocation="合成转换脚本（RDKit，模拟 Prepare 通过 bash/脚本完成；真实模型未运行）")
def r1(ev):
    from rdkit import Chem
    from rdkit.Chem import AllChem
    d = fresh("r1")
    src = d / "pdbs"
    src.mkdir()
    mol = Chem.MolFromSmiles("CCO")
    AllChem.EmbedMolecule(mol, randomSeed=7)
    Chem.MolToPDBFile(mol, str(src / "ethanol.pdb"))
    write(src / "broken.pdb", "")
    script = write(d / "pdb_to_sdf.py", """import json, sys
from pathlib import Path
from rdkit import Chem
src = Path(sys.argv[1]); out = Path(sys.argv[2]); out.mkdir(parents=True, exist_ok=True)
ok = []; failed = []
for path in sorted(src.glob("*.pdb")):
    mol = Chem.MolFromPDBFile(str(path), removeHs=False, sanitize=True)
    if mol is None:
        failed.append({"source": path.name, "reason": "pdb_parse_failed"})
        continue
    target = out / (path.stem + ".sdf")
    mol.SetProp("_Name", path.stem)
    writer = Chem.SDWriter(str(target)); writer.write(mol); writer.close()
    ok.append({"source": path.name, "output": target.name})
(out / "report.json").write_text(json.dumps({"ok": ok, "failed": failed}, ensure_ascii=False), encoding="utf-8")
""")
    out = d / "sdf"
    subprocess.run([sys.executable, str(script), str(src), str(out)], check=True)
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    ev["report"] = report
    check([x["output"] for x in report["ok"]] == ["ethanol.sdf"],
          f"未保留原始文件主名：{report}")
    check(len(report["failed"]) == 1 and report["failed"][0]["source"] == "broken.pdb"
          and report["failed"][0]["reason"],
          f"不可靠转换条目未单列：{report}")
    check((out / "ethanol.sdf").is_file(), "SDF 产物不存在")
    parsed = P.read_ligand_records(out / "ethanol.sdf")
    check(parsed.counts.get("accepted") == 1, f"产物 SDF 不可回读：{dict(parsed.counts)}")
    check(not list(d.rglob("*ledger*")) and not list(d.rglob("*pocket*")),
          "转换过程产生了口袋/登记副作用")


@case("R2", "回放 2：去重保留立体异构体，按分子量分四组需核对集合/交集/编号映射与口径",
      user_input="对我的配体库进行去重，但是保留不同立体异构体，按照分子量分成四组。",
      expected="去重保留立体差异；四组覆盖全部记录且编号映射可追溯；等数量与等区间两种口径结果不同时标明需先澄清。",
      prohibited="不得合并不同立体异构体，不得在口径不明时静默选定一种分组。",
      invocation="P.dedupe_records + RDKit 分子量分组模拟（等数量/等区间对照）")
def r2(ev):
    from rdkit import Chem
    from rdkit.Chem import Descriptors
    d = fresh("r2")
    csv = write(d / "library.csv",
                "id,name,smiles\n"
                "A,a,CCO\nB,b,OCC\nR,r,C[C@H](O)F\nS,s,C[C@@H](O)F\n"
                "C,c,CCC\nD,d,CCCC\nE,e,CCCCC\nF,f,CCCCCC\n")
    recs = P.read_ligand_records(csv).records
    marked = P.dedupe_records(recs, equivalence="canonical")
    flags = {r.id: list(r.flags) for r in marked}
    ev["dedupe"] = {"ids": [r.id for r in marked], "flags": flags}
    check(len(marked) == 8 and flags["B"] == ["重复:library.csv#1"]
          and not flags["R"] and not flags["S"],
          f"去重未保留立体异构体或编号：{ev['dedupe']}")
    rows = []
    for r in marked:
        mol = Chem.MolFromSmiles(r.smiles)
        rows.append({"id": r.id, "mw": round(Descriptors.MolWt(mol), 2)})
    ordered = sorted(rows, key=lambda x: (x["mw"], x["id"]))
    count_groups = [ordered[i::4] for i in range(4)]
    lo, hi = ordered[0]["mw"], ordered[-1]["mw"]
    width = (hi - lo) / 4 or 1.0
    width_groups = [[] for _ in range(4)]
    for row in ordered:
        idx = min(3, int((row["mw"] - lo) / width))
        width_groups[idx].append(row)
    count_sets = [sorted(x["id"] for x in g) for g in count_groups]
    width_sets = [sorted(x["id"] for x in g) for g in width_groups]
    differ = count_sets != width_sets
    ev["groups"] = {"rows": ordered, "equal_count": count_sets,
                    "equal_width": width_sets, "differ": differ,
                    "clarification_required": differ,
                    "mapping_preserved": sorted(ordered, key=lambda x: x["id"]) == sorted(rows, key=lambda x: x["id"])}
    check(sorted(x["id"] for g in count_groups for x in g) == sorted(r.id for r in recs),
          "等数量分组未覆盖全部原始编号")
    check(sorted(x["id"] for g in width_groups for x in g) == sorted(r.id for r in recs),
          "等区间分组未覆盖全部原始编号")
    check(ev["groups"]["mapping_preserved"], "分组后编号映射丢失")
    if differ:
        ev["clarify_note"] = "四组等数量与等区间集合不同，上下文无依据时应先向用户澄清口径"


@case("R3", "回放 3：已有完整受体仅配体缺失，只派必要步骤，登记后下游消费同一引用",
      user_input="使用已经确定的口袋，将我的配体库准备好，接下来进行 Vina 对接。",
      expected="已有 prepared 受体可读；仅配体任务只派 Prepare（不派 Pocket），登记后下游读取同一 handle；缺输入分支不启动下游。",
      prohibited="不得重复准备已有受体，不得在阻塞分支继续派发下游。",
      invocation="receptor_product + RegistrationService + dispatcher.dispatch + downstream.read_ligand_records")
def r3(ev):
    d = fresh("r3")
    rec = receptor_product(d / "recproj", "r3rec", "none", register=True)
    check(rec["rr"] is not None and rec["rr"].ok, f"已有受体登记失败：{rec['rr']}")
    receptor_entry = rec["entry"]
    files = DOWN.read_receptor_inputs(receptor_entry, require_pdbqt=True, require_pdb=True,
                                      require_ligand=False)
    check(Path(files.pdbqt).is_file(), "已有受体不可被下游读取")
    root = d / "ligproj"
    root.mkdir()
    session, ledger, ws = make_env(root, "r3lig")
    raw_dir = ws.work / "raw"
    raw_dir.mkdir()
    (raw_dir / "ligands.csv").write_text("id,name,smiles\nL1,L1,CCO\n", encoding="utf-8")
    raw = ledger.add("ligandset", path=raw_dir, summary="raw", fingerprint="raw-fp",
                     meta={"kind": "ligandset", "stage": "raw"},
                     link_current_receptor=False, published_by="task_r3lig")
    lig = prep_ligand_dir(
        ws.work,
        [{"id": "L1", "name": "L1", "smiles": "CCO", "status": "ok", "pdbqt": "ligands/L1.pdbqt"}],
        {"ligands/L1.pdbqt": PDBQT}, name="prepared_lig")
    rr = RegistrationService(store_root=root / "store").register(
        {"path": lig.name, "kind": "ligandset", "summary": "prepared ligand",
         "purpose": "prepared_ligand_set", "parents": [str(raw.handle)]},
        session=session, ledger=ledger, root=root)
    check(rr.ok, f"配体集登记失败：{rr}")
    li = DOWN.read_ligand_records(ledger.get(rr.handle), kind="prepared")
    check(len(li.records) == 1 and li.records[0]["id"] == "L1", "下游未消费同一引用")
    parent = Session(id="ses_parent_r3", depth=0, agent_role="principal")
    task = Delegation(role="prepare", objective="准备缺失的配体库",
                      input_refs={}, required_outputs=("PreparedLigandSet",)).build(
                          invocation_id="inv_r3", session_id=parent.id)
    calls = []

    class Host:
        def children_of(self, parent_id):
            return []

        def spawn(self, parent, **kw):
            calls.append(kw)
            return Session(id="ses_child_r3", depth=1, task_id=kw.get("task_id"),
                           agent_role=kw.get("agent_role"), parent_id=parent.id)

    result = AgentDispatcher(Host()).dispatch(parent, task, run=False)
    ev["dispatch"] = {"role": result.session.agent_role,
                      "roles": [c.get("agent_role") for c in calls],
                      "required_outputs": list(result.task.required_outputs),
                      "receptor_handle": str(receptor_entry.handle),
                      "ligand_handle": str(rr.handle)}
    check([c.get("agent_role") for c in calls] == ["prepare"]
          and result.task.required_outputs == ("PreparedLigandSet",),
          f"已有受体时仍多派步骤：{ev['dispatch']}")
    blocked = False
    try:
        AgentDispatcher(Host()).dispatch(parent, Delegation(
            role="docking", objective="对接", input_refs={},
            required_outputs=("DockingRun",)).build(
                invocation_id="inv_r3_block", session_id=parent.id), run=False)
    except Exception:
        blocked = True
    check(blocked, "缺输入阻塞分支未阻止下游")


@case("R4", "回放 4：只读检查 SDF 的电荷异常/重复/缺失立体化学，原件不变、正式新增为零",
      user_input="检查这份 SDF 文件中有没有电荷异常、重复分子和缺失的立体化学信息，不要修改原始数据。",
      expected="回传异常数与编号；原件字节不变；不登记、不新增正式对象。",
      prohibited="不得修改原始 SDF 或产生正式登记/产物。",
      invocation="P.read_ligand_records + P.dedupe_records + RDKit 只读检查模拟")
def r4(ev):
    from rdkit import Chem
    d = fresh("r4")
    sdf = write(d / "check.sdf",
                sdf_block("CCO", "a") + "$$$$\n" + sdf_block("OCC", "b") + "$$$$\n"
                + sdf_block("[NH4+]", "charged") + "$$$$\n"
                + sdf_block("CC(O)F", "nostereo") + "$$$$\n")
    before = sdf.read_bytes()
    batch = P.read_ligand_records(sdf)
    marked = P.dedupe_records(batch.records, equivalence="canonical")
    charges = []
    stereo = []
    for r in marked:
        mol = Chem.MolFromSmiles(r.smiles)
        if mol is None:
            continue
        charge = Chem.GetFormalCharge(mol)
        if charge != 0:
            charges.append({"id": r.id, "charge": charge})
        centers = Chem.FindMolChiralCenters(mol, includeUnassigned=True)
        if any(center[1] == "?" for center in centers):
            stereo.append(r.id)
    dup_ids = [r.id for r in marked if r.flags]
    ev["inspection"] = {"counts": dict(batch.counts), "duplicates": dup_ids,
                        "charges": charges, "missing_stereo": stereo,
                        "original_unchanged": sdf.read_bytes() == before,
                        "files": sorted(p.name for p in d.iterdir())}
    check(ev["inspection"]["original_unchanged"], "只读检查修改了原件")
    check(len(batch.records) == 4 and len(dup_ids) == 1,
          f"重复检查结果不符：{ev['inspection']}")
    check(len(charges) == 1 and charges[0]["id"] == "charged",
          f"电荷异常未识别：{ev['inspection']}")
    check(stereo == ["nostereo"], f"缺失立体化学未识别：{ev['inspection']}")
    check(sorted(p.name for p in d.iterdir()) == ["check.sdf"],
          "只读检查产生了新文件/登记副作用")


def main() -> int:
    started = time.time()
    results = []
    for item in CASES:
        ev = {}
        status = "PASS"
        failure = ""
        trace = ""
        t0 = time.time()
        try:
            item["fn"](ev)
        except Exception as error:
            status = "FAIL"
            failure = f"{type(error).__name__}: {error}"
            trace = traceback.format_exc()
        elapsed = round(time.time() - t0, 2)
        results.append({"id": item["id"], "title": item["title"],
                        "user_input": item["user_input"], "expected": item["expected"],
                        "prohibited": item["prohibited"], "invocation": item["invocation"],
                        "status": status, "evidence": ev, "failure": failure,
                        "traceback": trace, "seconds": elapsed})
        print(f"{status} {item['id']} {item['title']} ({elapsed}s)")
        if failure:
            print("  FAIL:", failure)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT),
                          capture_output=True, text=True).stdout.strip()
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(ROOT),
                            capture_output=True, text=True).stdout.strip()
    report = {"schema": "vsagent.pr06a.acceptance/1",
              "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "head": head, "branch": branch, "python": sys.version,
              "root": str(ROOT), "seconds": round(time.time() - started, 2),
              "cases": results}
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    passed = sum(1 for x in results if x["status"] == "PASS")
    failed = len(results) - passed
    print(f"SUMMARY: {passed} passed, {failed} failed, {len(results)} total")
    print("REPORT:", REPORT_PATH)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
