"""PR-03A 专用测试：正式科学产物登记与交付归属（直接执行脚本）。

覆盖：工具契约与权限检查接口、可信任务身份与获准路径、metadata 白名单、
纯附件受控输入、用途/来源校验、prepared 受体与配体集及下游读取、
目录逐项检查与大小/成员/深度限制、受控副本校验、校验失败不发布、
同指纹复用与归档/待确认/失效不自动激活、并发重复只产生一条、
持久化后登记失败/取消的待恢复状态、工作区清理后仍可读、二次登记不重发、
正式验收/输出合同/报告区分本次产出与复用，以及 Pocket register_artifact 回归。

入口：.venv/bin/python tests/test_product_registration.py（隔离 HOME 与临时登记表，
不联网、不调用模型、不复制真实用户数据）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VSA_SAR", "off")

from vsagent.core.agent.domain import registration, downstream  # noqa: E402
from vsagent.core.agent.domain.registration import (  # noqa: E402
    RegisterProductTool,
    RegistrationError,
    RegistrationLimits,
    RegistrationService,
    check_registration_path,
    registration_permission_check,
)
from vsagent.core.agent.domain.script_artifact import RegisterArtifactTool  # noqa: E402
from vsagent.core.agent.execution.workspace import workspace_for  # noqa: E402
from vsagent.core.agent.roles.contracts import AgentReport, AgentTask  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.tools import FailureKind  # noqa: E402
from vsagent.core.agent.execution import reports  # noqa: E402
from vsagent.core.agent.validators import acceptance, output_contract  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402

CHECKS: list[tuple[str, Any]] = []
PDB = "ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00  0.00           C\n"
PDBQT = "ATOM      1  C   UNL     1       0.000   0.000   0.000  1.00  0.00     0.000 C\n"
LIGAND_PDB = "HETATM    1  C1  LIG A 900       1.000   2.000   3.000  1.00  0.00           C\n"
BOX = (
    "center_x = 1.0\ncenter_y = 2.0\ncenter_z = 3.0\n"
    "size_x = 10.0\nsize_y = 10.0\nsize_z = 10.0\n"
)
EXPECTED_DESCRIPTION = (
    "将已经生成并检查过的文件或目录登记为可复用科研对象。提供实际路径、对象类型、内容摘要及已有输入来源。"
    "需要交给其他 Agent 使用时说明下游用途。系统核查文件、来源和适用性，计算指纹并返回正式引用或具体缺项。"
    "登记不会执行制备、切换当前对象、覆盖已有文件或替代旧产物。临时文件和无需复用的普通交付文件不必登记。"
)


def check(name: str):
    def wrap(fn):
        CHECKS.append((name, fn))
        return fn
    return wrap


def must(condition: bool, message: str = "") -> None:
    if not condition:
        raise AssertionError(message or "断言失败")


@contextmanager
def isolated():
    old = {key: os.environ.get(key) for key in ("HOME", "VSA_WORKSPACES_ROOT")}
    root = Path(tempfile.mkdtemp(prefix="vsagent-pr03a-"))
    (root / "home").mkdir()
    os.environ["HOME"] = str(root / "home")
    os.environ["VSA_WORKSPACES_ROOT"] = str(root / "workspaces")
    try:
        yield root
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(root, ignore_errors=True)


def make_env(
    root: Path,
    *,
    task_id: str = "task_a",
    session_id: str = "ses_a",
    role: str = "prepare",
    refs: dict[str, str] | None = None,
    attempt: int = 1,
    depth: int = 1,
    mode: str = "task",
):
    ledger = SessionLedger(session_id=session_id, snapshot_path=root / "ledger.json")
    session = Session(
        id=session_id, depth=depth, task_id=task_id, task_attempt=attempt,
        agent_role=role, workspace_mode=mode, input_refs=dict(refs or {}),
        parent_id="parent" if depth else "", logical_task_id=task_id if depth else "",
    )
    workspace = workspace_for(session, root, ledger=ledger)
    return session, ledger, workspace


def add_raw_receptor(ledger: SessionLedger, *, frame: str = "X:A", task: str = "task_a"):
    return ledger.add(
        "receptor", path=None, summary="raw receptor", fingerprint="raw-fp",
        meta={"kind": "receptor", "stage": "raw", "frame": frame},
        frame=frame, published_by=task,
    )


def add_pocket(ledger: SessionLedger, raw_handle: Any, *, task: str = "task_a"):
    return ledger.add(
        "artifact", path=None, summary="pocket", fingerprint="pocket-fp",
        parents=[raw_handle], meta={"kind": "pocket", "stage": "pocket", "site": "S1", "frame": "X:A"},
        site="S1", frame="X:A", link_current_receptor=False, published_by=task,
    )


def make_prepared_receptor_dir(root: Path, name: str = "receptor_product") -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "receptor.pdb").write_text(PDB, encoding="utf-8")
    (directory / "receptor.pdbqt").write_text(PDBQT, encoding="utf-8")
    (directory / "ligand.pdb").write_text(LIGAND_PDB, encoding="utf-8")
    (directory / "box.txt").write_text(BOX, encoding="utf-8")
    return directory


def make_prepared_ligand_dir(root: Path, name: str = "ligand_product") -> Path:
    directory = root / name
    (directory / "ligands").mkdir(parents=True, exist_ok=True)
    (directory / "ligands" / "L1.pdbqt").write_text(PDBQT, encoding="utf-8")
    manifest = {
        "schema_version": 1, "kind": "ligandset", "stage": "prepared",
        "tool": "prepare_ligands", "engine": {"name": "meeko"},
        "params": {"seed": 42}, "params_fingerprint": "fp",
        "counts": {"prepared": 1, "ok": 1},
        "records": [{
            "id": "L1", "name": "L1", "smiles": "CCO", "status": "ok",
            "pdbqt": "ligands/L1.pdbqt",
        }],
    }
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


@check("T-01 工具契约、描述原文与权限检查接口")
def test_tool_contract_and_permission_interface() -> None:
    tool = RegisterProductTool()
    spec = tool.spec
    must(spec.name == "register_product", spec.name)
    must(spec.description == EXPECTED_DESCRIPTION, "description 不是 PR-03A 原文")
    props = spec.parameters["properties"]
    must(set(props) == {"path", "kind", "summary", "parents", "purpose", "metadata"}, str(set(props)))
    must(spec.parameters["required"] == ["path", "kind", "summary"], str(spec.parameters["required"]))
    must(spec.parameters["additionalProperties"] is False, "工具 schema 必须拒绝额外字段")
    must("stage" not in props and "status" not in props, "schema 不能暴露 stage/status 写入")
    must(str(props["metadata"]["description"]).find("stage") >= 0, "metadata 说明应提示禁止 stage")
    must(registration.domain_tools() and registration.domain_tools()[0].spec.name == "register_product", "domain_tools")
    must(registration_permission_check is check_registration_path, "权限检查别名应指向同一接口")
    import vsagent.core.agent.domain as domain_package
    from vsagent.core.agent.domain import all_tools
    must("registration" in domain_package.__all__, "registration 已加入 domain 包")
    must(
        any(module.__name__.endswith(".registration") for module in all_tools.MODULES),
        "registration 已注册到全局 MODULES",
    )
    must("register_product" in all_tools.all_names(), "全局领域工具清单包含 register_product")
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        note = workspace.work / "note.txt"
        note.write_text("hello", encoding="utf-8")
        ok, reason = check_registration_path(session, {"path": "note.txt"}, root=root, ledger=ledger)
        must(ok and reason == "", f"有效任务文件应获准：{reason}")
        must(check_registration_path(session, {"path": "missing.txt"}, root=root, ledger=ledger)[0] is False,
             "不存在文件不应获准")
        root_session = Session(id="root", depth=0, task_id="task_a", workspace_mode="task")
        must(check_registration_path(root_session, {"path": "note.txt"}, root=root, ledger=ledger)[0] is False,
             "根会话不能发布任务产物")
        no_task = Session(id="no_task", depth=1, task_id="", workspace_mode="task")
        must(check_registration_path(no_task, {"path": "note.txt"}, root=root, ledger=ledger)[0] is False,
             "缺少任务身份必须拒绝")


@check("T-02 普通文件登记、可信归属、复用与 metadata 白名单")
def test_plain_file_metadata_and_reuse() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        current_before = ledger.current_receptor
        note = workspace.work / "note.txt"
        note.write_text("hello", encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        args = {
            "path": "note.txt", "kind": "artifact", "summary": "a reusable note",
            "purpose": "file", "parents": [str(raw.handle)],
            "metadata": {"label": "Note", "tags": ["demo"], "notes": "ok"},
        }
        result = service.register(args, session=session, ledger=ledger, root=root)
        must(result.ok, result.message or str(result.missing))
        must(result.kind == "artifact" and result.purpose == "file" and result.stage == "file", str(result))
        must(result.handle.startswith("artifact#") and not result.reused, str(result))
        saved = Path(result.path)
        must(saved.is_file() and saved.read_text(encoding="utf-8") == "hello", "发布副本不可读")
        entry = ledger.get(result.handle)
        must(entry.status == "active" and entry.file_state == "ok", "登记状态")
        must(entry.published_by == "task_a", "published_by 必须来自可信身份")
        must(entry.meta.get("stage") == "file" and entry.meta.get("purpose") == "file", "用途/阶段")
        must(entry.meta.get("task_id") == "task_a", "meta.task_id 必须由运行时写入")
        must(entry.meta.get("metadata") == {"label": "Note", "tags": ["demo"], "notes": "ok"}, "白名单元数据")
        must(entry.meta.get("registration", {}).get("task_id") == "task_a", "registration 身份")
        must(str(raw.handle) in {str(p) for p in entry.parents}, "parents 血缘")
        must(ledger.current_receptor == current_before, "登记不能切换当前受体")

        again = service.register(args, session=session, ledger=ledger, root=root)
        must(again.ok and again.reused and again.handle == result.handle, f"同内容应复用：{again}")
        entries = [e for e in ledger.entries() if e.handle.kind == "artifact"]
        must(len(entries) == 1, "二次登记不能产生重复条目")

        async def invoke(payload: dict[str, Any]):
            return await RegisterProductTool().run({
                **payload, "ledger": ledger, "session": session, "root": root,
            })

        tool_result = asyncio.run(invoke({
            "path": "note.txt", "kind": "artifact", "summary": "a reusable note",
            "purpose": "file", "parents": [str(raw.handle)],
        }))
        must(not tool_result.failed, tool_result.output)
        must(tool_result.meta.get("reused") is True and tool_result.meta.get("handle") == result.handle,
             f"工具返回复用标志与句柄：{tool_result.meta}")

        unknown = asyncio.run(invoke({
            "path": "note.txt", "kind": "artifact", "summary": "x",
            "purpose": "file", "parents": [str(raw.handle)], "stage": "prepared",
        }))
        must(unknown.failed and unknown.failure_kind is FailureKind.ARGUMENT, f"额外 stage 参数应拒绝：{unknown}")
        must(unknown.meta.get("error_code") == "invalid_argument", str(unknown.meta))

        for key, value in (
            ("stage", "prepared"), ("status", "active"), ("auth_root", str(root)),
            ("allowed_roots", [str(root)]), ("fingerprint", "fake"),
            ("current_receptor", str(raw.handle)), ("published_by", "another-task"),
        ):
            bad = service.register(
                {**args, "metadata": {key: value}},
                session=session, ledger=ledger, root=root,
            )
            must(not bad.ok and bad.error_code == "invalid_metadata", f"{key} 应被 metadata 拒绝：{bad}")
            must(bad.missing and any(key in item for item in bad.missing), f"{key} 缺项应点名：{bad.missing}")
        must(len([e for e in ledger.entries() if e.handle.kind == "artifact"]) == 1,
             "被拒的 metadata 不得新增条目")
        must(ledger.get(result.handle).meta.get("stage") == "file", "被拒 metadata 不得改状态")


@check("T-03 可信身份、获准路径与副本边界")
def test_identity_and_path_boundaries() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        note = workspace.work / "inside.txt"
        note.write_text("inside", encoding="utf-8")
        outside = root / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        service = RegistrationService(store_root=root / "store")

        root_session = Session(id="root", depth=0, task_id="task_a", workspace_mode="task")
        r = service.register(
            {"path": str(note), "kind": "artifact", "summary": "x", "purpose": "file", "parents": [str(raw.handle)]},
            session=root_session, ledger=ledger, root=root,
        )
        must(not r.ok and r.error_code == "out_of_scope", f"根会话应拒绝：{r}")

        no_task = Session(id="nt", depth=1, task_id="", workspace_mode="task")
        r = service.register(
            {"path": str(note), "kind": "artifact", "summary": "x", "purpose": "file", "parents": [str(raw.handle)]},
            session=no_task, ledger=ledger, root=root,
        )
        must(not r.ok and r.error_code == "missing_identity", f"无任务身份应拒绝：{r}")

        for path in (str(outside), "../outside.txt"):
            r = service.register(
                {"path": path, "kind": "artifact", "summary": "x", "purpose": "file", "parents": [str(raw.handle)]},
                session=session, ledger=ledger, root=root,
            )
            must(not r.ok and r.error_code in ("out_of_scope", "denied"), f"越界路径应拒绝：{path} {r}")

        link = workspace.work / "link.txt"
        link.symlink_to(outside)
        r = service.register(
            {"path": "link.txt", "kind": "artifact", "summary": "x", "purpose": "file", "parents": [str(raw.handle)]},
            session=session, ledger=ledger, root=root,
        )
        must(not r.ok and r.error_code in ("out_of_scope", "denied"), f"符号链接应拒绝：{r}")

        r = service.register(
            {"path": ".", "kind": "artifact", "summary": "x", "purpose": "file", "parents": [str(raw.handle)]},
            session=session, ledger=ledger, root=root,
        )
        must(not r.ok and r.error_code in ("out_of_scope", "denied"), f"工作区根不应作为目录登记：{r}")
        must(len([e for e in ledger.entries() if e.handle.kind == "artifact"]) == 0,
             "所有拒绝不得新增条目")


@check("T-04 纯附件受控输入与原始受体不升格")
def test_controlled_input_raw_receptor() -> None:
    with isolated() as root:
        source = root / "source.pdb"
        source.write_text(PDB, encoding="utf-8")
        ledger = SessionLedger(session_id="ses_input", snapshot_path=root / "ledger.json")
        raw = ledger.add(
            "receptor", path=source, summary="provided receptor", fingerprint="provided-fp",
            meta={"kind": "receptor", "stage": "raw"}, link_current_receptor=False,
            published_by="task_in",
        )
        session = Session(
            id="ses_input", depth=1, task_id="task_in", logical_task_id="task_in",
            task_attempt=1, agent_role="prepare", workspace_mode="task",
            input_refs={"structure": str(raw.handle)}, parent_id="parent",
        )
        workspace = workspace_for(session, root, ledger=ledger)
        copy_file = workspace.work / "copy.pdb"
        copy_file.write_text(PDB, encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        result = service.register(
            {"path": "copy.pdb", "kind": "receptor", "summary": "raw receptor copy",
             "purpose": "raw_receptor"},
            session=session, ledger=ledger, root=root,
        )
        must(result.ok, result.message or str(result.missing))
        entry = ledger.get(result.handle)
        must(entry.meta.get("stage") == "raw" and entry.meta.get("purpose") == "raw_receptor", str(entry.meta))
        source_input = entry.meta.get("source_input")
        must(isinstance(source_input, dict), f"纯附件应记录受控输入来源：{entry.meta}")
        must(source_input.get("ref") == str(raw.handle), str(source_input))
        must(source_input.get("source_sha256") == hashlib.sha256(PDB.encode()).hexdigest(), str(source_input))
        must(source_input.get("content_sha256") == source_input.get("source_sha256"), str(source_input))
        must(entry.parents == (), f"纯附件不能凭空造父句柄：{entry.parents}")
        must(Path(result.path).read_text(encoding="utf-8") == PDB, "原文件只读并复制成功")
        must(source.read_text(encoding="utf-8") == PDB, "原始输入保持不变")

        unrelated = workspace.work / "unrelated.txt"
        unrelated.write_text("other payload", encoding="utf-8")
        bad = service.register(
            {"path": "unrelated.txt", "kind": "artifact", "summary": "unrelated", "purpose": "file"},
            session=session, ledger=ledger, root=root,
        )
        must(not bad.ok and bad.error_code == "validation_failed", f"无来源文件应拒绝：{bad}")
        must(any("受控输入" in item for item in bad.missing), f"缺项应说明受控输入：{bad.missing}")


@check("T-05 prepared 受体：来源保留、口袋与下游/对接读取")
def test_prepared_receptor_lineage_and_consumers() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        pocket = add_pocket(ledger, raw.handle)
        current_before = ledger.current_receptor
        product = make_prepared_receptor_dir(workspace.work)
        service = RegistrationService(store_root=root / "store")
        result = service.register({
            "path": product.name, "kind": "receptor", "summary": "prepared receptor",
            "purpose": "prepared_receptor", "parents": [str(raw.handle), str(pocket.handle)],
        }, session=session, ledger=ledger, root=root)
        must(result.ok, result.message or str(result.missing))
        must(result.kind == "receptor" and result.purpose == "prepared_receptor" and result.stage == "prepared",
             str(result))
        entry = ledger.get(result.handle)
        meta = entry.meta
        must(meta.get("stage") == "prepared" and meta.get("source_handle") == str(raw.handle), str(meta))
        must(meta.get("prepared_from") == str(raw.handle), "prepared_from 应保留原始来源")
        must(meta.get("pocket") == str(pocket.handle) and meta.get("pocket_handle") == str(pocket.handle),
             f"口袋与口袋句柄应保留：{meta}")
        must(meta.get("site") == "S1" and meta.get("frame") == "X:A" and entry.frame == "X:A", str(meta))
        must(meta.get("pdb_file") == "receptor.pdb" and meta.get("pdbqt_file") == "receptor.pdbqt", str(meta))
        must(meta.get("box_file") == "box.txt" and meta.get("ligand_file") == "ligand.pdb", str(meta))
        files = downstream.read_receptor_inputs(entry, require_pdbqt=True, require_pdb=True, require_ligand=True)
        must(files.root == Path(result.path) and files.pdbqt is not None and files.pdb is not None, str(files))
        from vsagent.core.agent.domain import docking
        pdbqt, box = docking._receptor_inputs(entry)
        must(Path(pdbqt).is_file(), "对接读取 PDBQT")
        must(box.center == (1.0, 2.0, 3.0) and box.size == (10.0, 10.0, 10.0), str(box))
        must(ledger.current_receptor == current_before, "登记 prepared 受体不能切换当前受体")
        must(ledger.get(raw.handle).meta.get("stage") == "raw", "原始受体条目不能自动变 prepared")
        must(len(entry.parents) == 2 and str(pocket.handle) in {str(p) for p in entry.parents}, str(entry.parents))

        # 同内容再次登记只复用，flush 不重复发布
        reused = service.register({
            "path": product.name, "kind": "receptor", "summary": "again",
            "purpose": "prepared_receptor", "parents": [str(raw.handle), str(pocket.handle)],
        }, session=session, ledger=ledger, root=root)
        must(reused.ok and reused.reused and reused.handle == result.handle, f"复用失败：{reused}")
        must(len([e for e in ledger.entries() if e.handle.kind == "receptor"]) == 2, "不能重复受体条目")


@check("T-06 prepared 配体集：manifest、血缘与拒绝升格")
def test_prepared_ligandset_and_no_forged_identity() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        raw_lig = ledger.add(
            "ligandset", path=None, summary="raw ligand input", fingerprint="raw-lig",
            meta={"kind": "ligandset", "stage": "raw"}, link_current_receptor=False,
            published_by="task_a",
        )
        product = make_prepared_ligand_dir(workspace.work)
        service = RegistrationService(store_root=root / "store")
        result = service.register({
            "path": product.name, "kind": "ligandset", "summary": "prepared ligands",
            "purpose": "prepared_ligand_set", "parents": [str(raw_lig.handle)],
        }, session=session, ledger=ledger, root=root)
        must(result.ok, result.message or str(result.missing))
        must(result.kind == "ligandset" and result.purpose == "prepared_ligand_set" and result.stage == "prepared",
             str(result))
        entry = ledger.get(result.handle)
        must(entry.meta.get("source_handle") == str(raw_lig.handle), str(entry.meta))
        must(entry.meta.get("counts") == {"prepared": 1, "ok": 1}, str(entry.meta))
        must(entry.meta.get("engine") == {"name": "meeko"}, str(entry.meta))
        records = downstream.read_ligand_records(entry, kind="prepared")
        must(tuple(r["id"] for r in records.records) == ("L1",), str(records))
        must(Path(records.records[0]["path"]).is_file(), str(records))

        # 只有 ligands.csv 的原始目录不能借 prepared 用途升格
        raw_dir = workspace.work / "rawset"
        raw_dir.mkdir()
        (raw_dir / "ligands.csv").write_text("id,name,smiles\nL1,lig,CCO\n", encoding="utf-8")
        bad = service.register({
            "path": raw_dir.name, "kind": "ligandset", "summary": "raw table",
            "purpose": "prepared_ligand_set", "parents": [str(raw_lig.handle)],
        }, session=session, ledger=ledger, root=root)
        must(not bad.ok and bad.error_code == "validation_failed", f"缺 manifest 不能升格：{bad}")
        must(any("manifest" in item.lower() for item in bad.missing), str(bad.missing))

        # 缺 id 不能从文件名臆造身份
        forged = make_prepared_ligand_dir(workspace.work, "forged_lig")
        manifest = json.loads((forged / "manifest.json").read_text(encoding="utf-8"))
        manifest["records"][0].pop("id")
        (forged / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        bad2 = service.register({
            "path": forged.name, "kind": "ligandset", "summary": "forged",
            "purpose": "prepared_ligand_set", "parents": [str(raw_lig.handle)],
        }, session=session, ledger=ledger, root=root)
        must(not bad2.ok and bad2.error_code == "validation_failed", f"缺 id 应拒绝：{bad2}")
        must(any("id" in item for item in bad2.missing), str(bad2.missing))
        must(len([e for e in ledger.entries() if e.handle.kind == "ligandset"]) == 2, "拒绝不得新增条目")


@check("T-07 对接与候选表：用途校验、清单/来源与下游读取")
def test_docking_and_candidates() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        raw_lig = ledger.add(
            "ligandset", path=None, summary="ligand input", fingerprint="lig",
            meta={"kind": "ligandset", "stage": "raw"}, link_current_receptor=False,
            published_by="task_a",
        )
        put_dir = workspace.work / "dock_product"
        (put_dir / "poses").mkdir(parents=True)
        (put_dir / "poses" / "pose1.pdbqt").write_text(PDBQT, encoding="utf-8")
        dock_manifest = {
            "schema_version": 1, "kind": "docking",
            "receptor": {"handle": str(raw.handle)}, "ligands": {"handle": str(raw_lig.handle)},
            "results": [{"id": "p1", "status": "ok", "pose_pdbqt": "poses/pose1.pdbqt"}],
            "engine": {"name": "vina"}, "params": {"seed": 7}, "counts": {"ok": 1}, "scoring": {},
        }
        (put_dir / "manifest.json").write_text(json.dumps(dock_manifest), encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        r = service.register({
            "path": put_dir.name, "kind": "artifact", "summary": "dock result",
            "purpose": "docking", "parents": [str(raw.handle), str(raw_lig.handle)],
        }, session=session, ledger=ledger, root=root)
        must(r.ok, r.message or str(r.missing))
        entry = ledger.get(r.handle)
        must(entry.meta.get("kind") == "docking" and entry.meta.get("stage") == "docking", str(entry.meta))
        must(entry.meta.get("receptor") == str(raw.handle) and entry.meta.get("ligands") == str(raw_lig.handle), str(entry.meta))
        must(entry.meta.get("source_handle") == str(raw.handle), str(entry.meta))
        ok, problems = downstream.read_pose_files(entry)
        must("p1" in ok and not problems and Path(ok["p1"]).is_file(), f"位姿不可读：{ok} {problems}")

        cand_dir = workspace.work / "cand_product"
        cand_dir.mkdir()
        (cand_dir / "candidates.json").write_text(json.dumps({
            "rows": [{"id": "L1", "name": "L1", "smiles": "CCO"}],
            "sources": [str(raw_lig.handle)], "summary": {"total": 1}, "counts": {"total": 1},
        }), encoding="utf-8")
        r2 = service.register({
            "path": cand_dir.name, "kind": "artifact", "summary": "candidates",
            "purpose": "candidates", "parents": [str(raw.handle), str(raw_lig.handle)],
        }, session=session, ledger=ledger, root=root)
        must(r2.ok, r2.message or str(r2.missing))
        entry2 = ledger.get(r2.handle)
        must(entry2.meta.get("kind") == "candidates" and entry2.meta.get("stage") == "candidates", str(entry2.meta))
        rows = downstream.read_candidate_rows(entry2)
        must(rows == [{"id": "L1", "name": "L1", "smiles": "CCO"}], str(rows))


def _staged(store: Path) -> list[Path]:
    path = store / ".staging"
    return list(path.iterdir()) if path.is_dir() else []


@check("T-08 目录逐项检查、资源上限与校验失败不发布")
def test_directory_checks_limits_and_no_publish_on_invalid() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        service = RegistrationService(store_root=root / "store")

        good = workspace.work / "good_dir"
        (good / "sub").mkdir(parents=True)
        (good / "sub" / "a.txt").write_text("alpha", encoding="utf-8")
        (good / "b.txt").write_text("beta", encoding="utf-8")
        r = service.register({
            "path": good.name, "kind": "artifact", "summary": "good directory",
            "purpose": "file", "parents": [str(raw.handle)],
        }, session=session, ledger=ledger, root=root)
        must(r.ok, r.message or str(r.missing))
        saved = Path(r.path)
        must(saved.is_dir() and (saved / "sub" / "a.txt").read_text() == "alpha", "目录内容应复制")
        marker = saved / registration.REGISTRATION_MANIFEST
        must(marker.is_file(), "持久目录应写登记标记")
        assert json.loads(marker.read_text(encoding="utf-8"))["content_sha256"] == r.content_sha256
        count_before = len(ledger.entries())

        empty = workspace.work / "empty_dir"
        empty.mkdir()
        bad = service.register({
            "path": empty.name, "kind": "artifact", "summary": "empty",
            "purpose": "file", "parents": [str(raw.handle)],
        }, session=session, ledger=ledger, root=root)
        must(not bad.ok and bad.error_code == "empty_source", f"空目录应拒绝：{bad}")

        linked = workspace.work / "linked_dir"
        linked.mkdir()
        (linked / "real.txt").write_text("data", encoding="utf-8")
        (linked / "link.txt").symlink_to(good / "b.txt")
        bad = service.register({
            "path": linked.name, "kind": "artifact", "summary": "linked",
            "purpose": "file", "parents": [str(raw.handle)],
        }, session=session, ledger=ledger, root=root)
        must(not bad.ok and bad.error_code == "denied", f"目录内链接应拒绝：{bad}")
        must(any("链接" in item or "符号" in item for item in bad.missing), str(bad.missing))

        special = workspace.work / "special_dir"
        special.mkdir()
        os.mkfifo(special / "pipe")
        bad = service.register({
            "path": special.name, "kind": "artifact", "summary": "special",
            "purpose": "file", "parents": [str(raw.handle)],
        }, session=session, ledger=ledger, root=root)
        must(not bad.ok and bad.error_code == "denied", f"特殊文件应拒绝：{bad}")

        for limits, name, expected_code in (
            (RegistrationLimits(max_bytes=2), "three.txt", "oversize"),
            (RegistrationLimits(max_files=1), "many", "oversize"),
            (RegistrationLimits(max_depth=1), "deep", "oversize"),
            (RegistrationLimits(max_members=1), "deep", "oversize"),
        ):
            target = workspace.work / name
            if name == "three.txt":
                target.write_text("abc", encoding="utf-8")
            else:
                (target / "sub").mkdir(parents=True, exist_ok=True)
                (target / "sub" / "a.txt").write_text("a", encoding="utf-8")
                (target / "b.txt").write_text("b", encoding="utf-8")
            limited = RegistrationService(store_root=root / ("store-" + name), limits=limits)
            bad = limited.register({
                "path": target.name, "kind": "artifact", "summary": "limit",
                "purpose": "file", "parents": [str(raw.handle)],
            }, session=session, ledger=ledger, root=root)
            must(not bad.ok and bad.error_code == expected_code, f"{limits} {name} 应拒绝：{bad}")

        # 校验失败不发布、不新增登记、清理自建暂存
        invalid_receptor = workspace.work / "invalid_receptor"
        invalid_receptor.mkdir()
        (invalid_receptor / "receptor.pdb").write_text(PDB, encoding="utf-8")
        receptor_store = root / "store" / "receptor"
        before_dirs = len(list(receptor_store.iterdir())) if receptor_store.is_dir() else 0
        try:
            service.prepare({
                "path": invalid_receptor.name, "kind": "receptor", "summary": "bad receptor",
                "purpose": "prepared_receptor", "parents": [str(raw.handle)],
            }, session=session, ledger=ledger, root=root)
        except RegistrationError as error:
            must(error.code == "validation_failed", f"应报验证失败：{error.code}")
            must(any("pdbqt" in item for item in error.missing), str(error.missing))
        else:
            raise AssertionError("缺 PDBQT 的 prepared 受体不应通过")
        after_dirs = len(list(receptor_store.iterdir())) if receptor_store.is_dir() else 0
        must(after_dirs == before_dirs, "验证失败不能留下持久发布目录")
        must(len(ledger.entries()) == count_before, "验证失败不能新增登记条目")
        must(not _staged(root / "store"), "验证失败后应清理本次暂存")


@check("T-09 复制期间源变化、受控副本验证与清理后仍可读")
def test_controlled_copy_mutation_and_cleanup() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        pocket = add_pocket(ledger, raw.handle)
        service = RegistrationService(store_root=root / "store")

        changing = workspace.work / "changing.txt"
        changing.write_text("alpha", encoding="utf-8")
        before_count = len(ledger.entries())
        original_write = registration.atomic.write_bytes
        mutated = [False]

        def write_then_mutate(path, data):
            if not mutated[0]:
                mutated[0] = True
                changing.write_text("beta", encoding="utf-8")
            return original_write(path, data)

        registration.atomic.write_bytes = write_then_mutate
        try:
            changed = service.register({
                "path": changing.name, "kind": "artifact", "summary": "changing",
                "purpose": "file", "parents": [str(raw.handle)],
            }, session=session, ledger=ledger, root=root)
        finally:
            registration.atomic.write_bytes = original_write
        must(not changed.ok and changed.error_code == "source_changed", f"源变化应拒绝：{changed}")
        must(len(ledger.entries()) == before_count and not _staged(root / "store"), "源变化不得发布/漏清理")

        product = make_prepared_receptor_dir(workspace.work, "controlled_receptor")
        prepared = service.prepare({
            "path": product.name, "kind": "receptor", "summary": "controlled receptor",
            "purpose": "prepared_receptor", "parents": [str(raw.handle), str(pocket.handle)],
        }, session=session, ledger=ledger, root=root)
        must(isinstance(prepared, registration.PreparedRegistration), f"prepare 应返回受控登记：{prepared}")
        # prepare 之后改/删原件，commit 必须只验证并发布已快照副本
        (product / "receptor.pdb").write_text("mutated after snapshot", encoding="utf-8")
        (product / "box.txt").unlink()
        committed = service.commit(prepared, ledger)
        must(committed.ok, committed.message or str(committed.missing))
        frozen = Path(committed.path)
        must((frozen / "receptor.pdb").read_text(encoding="utf-8") == PDB, "发布副本应来自受控副本而非修改后的原件")
        must((frozen / "box.txt").is_file(), "受控副本应保留盒子文件")
        entry = ledger.get(committed.handle)
        files = downstream.read_receptor_inputs(entry, require_pdbqt=True)
        must(files.pdb is not None and files.pdb.read_text(encoding="utf-8") == PDB, "持久副本可读")

        # 清理工作目录后持久副本和下游消费者仍可读取
        shutil.rmtree(workspace.root)
        must(not workspace.root.exists(), "工作区应已清理")
        must(frozen.is_dir() and (frozen / "receptor.pdbqt").is_file(), "工作区清理后持久副本仍存在")
        again = downstream.read_receptor_inputs(entry, require_pdbqt=True)
        must(again.pdb is not None and again.pdb.read_text(encoding="utf-8") == PDB, "清理后下游仍可读")
        finding = output_contract.verify_handle(
            "PreparedReceptor", ledger=ledger, kind="receptor", exact=str(entry.handle),
            purpose="prepared_receptor", stage="prepared", require_active=True,
        )
        must(finding is None, f"清理工作区后正式句柄仍应通过合同：{finding}")


@check("T-10 并发重复只发布一次；内容被替换不能静默复用")
def test_concurrent_duplicate_and_tampered_copy() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        note = workspace.work / "note.txt"
        note.write_text("hello concurrency", encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        args = {
            "path": note.name, "kind": "artifact", "summary": "concurrent",
            "purpose": "file", "parents": [str(raw.handle)],
        }

        def call(_index: int):
            return service.register(args, session=session, ledger=ledger, root=root)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(call, range(2)))
        must(all(item.ok for item in results), str(results))
        must(results[0].handle == results[1].handle, str(results))
        must(sum(1 for item in results if not item.reused) == 1, f"只应发布一次：{results}")
        must(sum(1 for item in results if item.reused) == 1, f"另一路应复用：{results}")
        artifacts = [e for e in ledger.entries() if e.handle.kind == "artifact"]
        must(len(artifacts) == 1, f"并发只能产生一个条目：{artifacts}")
        artifact_root = root / "store" / "artifact"
        published = [p for p in artifact_root.iterdir() if p.is_dir()] if artifact_root.is_dir() else []
        must(len(published) == 1, f"并发只应有一个持久目录：{published}")
        must(not _staged(root / "store"), "成功后不应留下暂存")

        Path(results[0].path).write_text("tampered", encoding="utf-8")
        tampered = service.register(args, session=session, ledger=ledger, root=root)
        must(not tampered.ok and tampered.error_code == "reuse_conflict", f"损坏副本不能复用：{tampered}")
        must(len([e for e in ledger.entries() if e.handle.kind == "artifact"]) == 1, "不能发布替代假条目")


@check("T-11 同指纹归档/待确认/失效项不自动激活")
def test_inactive_same_fingerprint_not_reactivated() -> None:
    for mode in ("archived", "provisional", "invalidated"):
        with isolated() as root:
            session, ledger, workspace = make_env(root)
            raw = add_raw_receptor(ledger)
            note = workspace.work / "note.txt"
            note.write_text(f"state {mode}", encoding="utf-8")
            service = RegistrationService(store_root=root / "store")
            args = {
                "path": note.name, "kind": "artifact", "summary": "state check",
                "purpose": "file", "parents": [str(raw.handle)],
            }
            prepared = service.prepare(args, session=session, ledger=ledger, root=root)
            must(isinstance(prepared, registration.PreparedRegistration), str(prepared))
            key = prepared.reuse_key
            service.discard_staging(prepared.staged_root)
            old = ledger.add(
                "artifact", path=None, summary="old " + mode, fingerprint=key,
                meta={"kind": "file", "purpose": "file", "stage": "file"},
                status="provisional" if mode == "provisional" else "active",
                parents=[raw.handle], link_current_receptor=False, published_by="task_a",
            )
            if mode == "archived":
                ledger.archive(old.handle, "already archived")
            elif mode == "invalidated":
                ledger.invalidate(old.handle, "already invalid", cascade=False)
            expected = ledger.get(old.handle).status
            result = service.register(args, session=session, ledger=ledger, root=root)
            must(not result.ok and result.error_code == "reuse_conflict", f"{mode} 不应复用/重建：{result}")
            must(ledger.get(old.handle).status == expected, f"{mode} 状态不能自动激活")
            active_artifacts = [
                e for e in ledger.entries()
                if e.handle.kind == "artifact" and e.status == "active"
            ]
            must(not active_artifacts, f"{mode} 不应新增 active 条目：{active_artifacts}")
            must(ledger.get(old.handle).handle == old.handle, f"{mode} 旧条目应保留可追溯")
            artifact_root = root / "store" / "artifact"
            must(not artifact_root.exists() or not list(artifact_root.iterdir()),
                 f"{mode} 不应发布新副本")


def _recovery_files(store: Path) -> list[Path]:
    root = store / ".recovery"
    return sorted(root.glob("pending-*.json")) if root.is_dir() else []


@check("T-12 取消路径：无虚假交付、暂存清理与待恢复记录")
def test_cancellation_paths() -> None:
    # 1) 开始前已取消：不复制、不发布、不登记
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        note = workspace.work / "note.txt"
        note.write_text("cancel early", encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        cancel = threading.Event()
        cancel.set()
        args = {
            "path": note.name, "kind": "artifact", "summary": "cancelled",
            "purpose": "file", "parents": [str(raw.handle)],
        }
        result = service.register(args, session=session, ledger=ledger, root=root, cancel=cancel)
        must(not result.ok and result.error_code == "cancelled", f"提前取消应返回 cancelled：{result}")
        must(not [e for e in ledger.entries() if e.handle.kind == "artifact"], "提前取消不能登记")
        must(not (root / "store" / "artifact").exists() and not _staged(root / "store"), "提前取消不能发布/留暂存")

    # 2) prepare 后、commit 前取消：提交拒绝并清理暂存
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        note = workspace.work / "note.txt"
        note.write_text("cancel commit", encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        args = {
            "path": note.name, "kind": "artifact", "summary": "cancel commit",
            "purpose": "file", "parents": [str(raw.handle)],
        }
        prepared = service.prepare(args, session=session, ledger=ledger, root=root)
        must(isinstance(prepared, registration.PreparedRegistration), str(prepared))
        cancel = threading.Event()
        cancel.set()
        try:
            service.commit(prepared, ledger, cancel=cancel)
        except registration.RegistrationCancelled:
            pass
        else:
            raise AssertionError("commit 前取消应抛 RegistrationCancelled")
        must(not [e for e in ledger.entries() if e.handle.kind == "artifact"], "取消不能登记")
        must(not (root / "store" / "artifact").exists() and not _staged(root / "store"), "取消应清理暂存")

    # 3) 目录已发布但尚未登记时取消：无登记、记录待恢复、清理暂存
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        pocket = add_pocket(ledger, raw.handle)
        product = make_prepared_receptor_dir(workspace.work, "cancel_published")
        service = RegistrationService(store_root=root / "store")
        original = registration._write_tree_publication
        cancel = threading.Event()

        def publish_then_cancel(snapshot, candidate, marker, limits):
            original(snapshot, candidate, marker, limits)
            cancel.set()

        registration._write_tree_publication = publish_then_cancel
        try:
            result = service.register({
                "path": product.name, "kind": "receptor", "summary": "cancel after publish",
                "purpose": "prepared_receptor", "parents": [str(raw.handle), str(pocket.handle)],
            }, session=session, ledger=ledger, root=root, cancel=cancel)
        finally:
            registration._write_tree_publication = original
        must(not result.ok and result.error_code == "cancelled", f"发布后取消应返回 cancelled：{result}")
        must(len([e for e in ledger.entries() if e.handle.kind == "receptor"]) == 1,
             "取消不能留下新受体登记")
        must(not _staged(root / "store"), "取消应清理本次暂存")
        recovery = _recovery_files(root / "store")
        must(len(recovery) == 1, f"应记录待恢复状态：{recovery}")
        payload = json.loads(recovery[0].read_text(encoding="utf-8"))
        must(payload.get("reason") == "cancelled_before_ledger_add", str(payload))
        must(payload.get("publication_key") and payload.get("content_sha256"), str(payload))
        must(Path(payload.get("path", "")).is_dir(), f"已发布副本应留待恢复审计：{payload}")


@check("T-13 持久化后登记失败/取消：待恢复记录与可重试")
def test_ledger_failure_and_cancel_after_add() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        note = workspace.work / "note.txt"
        note.write_text("ledger failure", encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        args = {
            "path": note.name, "kind": "artifact", "summary": "ledger failure",
            "purpose": "file", "parents": [str(raw.handle)],
        }
        original_add = ledger.add

        def failing_add(*a, **kw):
            if a and a[0] == "artifact":
                raise RuntimeError("simulated ledger failure")
            return original_add(*a, **kw)

        ledger.add = failing_add
        try:
            failed = service.register(args, session=session, ledger=ledger, root=root)
        finally:
            ledger.add = original_add
        must(not failed.ok and failed.error_code == "ledger_add_failed", f"登记失败应返回：{failed}")
        must("待恢复" in failed.message, failed.message)
        must(not [e for e in ledger.entries() if e.handle.kind == "artifact"], "不能有虚假登记条目")
        must(not _staged(root / "store"), "失败后暂存应清理")
        recovery = _recovery_files(root / "store")
        must(len(recovery) == 1, f"应记录 pending recovery：{recovery}")
        payload = json.loads(recovery[0].read_text(encoding="utf-8"))
        must(payload.get("reason") == "ledger_add_failed" and "simulated ledger failure" in str(payload.get("error")),
             str(payload))
        saved = Path(payload.get("saved", ""))
        must(saved.is_file() and saved.read_text(encoding="utf-8") == "ledger failure", "已发布副本保留待恢复")
        retried = service.register(args, session=session, ledger=ledger, root=root)
        must(retried.ok, f"登记恢复后同内容应可重试：{retried}")
        must(Path(retried.path).read_text(encoding="utf-8") == "ledger failure", "重试产物可读")
        must(len([e for e in ledger.entries() if e.handle.kind == "artifact"]) == 1, "重试只登记一次")

    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        note = workspace.work / "note.txt"
        note.write_text("cancel after add", encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        args = {
            "path": note.name, "kind": "artifact", "summary": "cancel after add",
            "purpose": "file", "parents": [str(raw.handle)],
        }
        cancel = threading.Event()
        original_add = ledger.add

        def add_then_cancel(*a, **kw):
            entry = original_add(*a, **kw)
            cancel.set()
            return entry

        ledger.add = add_then_cancel
        try:
            cancelled = service.register(args, session=session, ledger=ledger, root=root, cancel=cancel)
        finally:
            ledger.add = original_add
        must(not cancelled.ok and cancelled.error_code == "cancelled", f"登记后取消应取消：{cancelled}")
        must(not [e for e in ledger.entries() if e.handle.kind == "artifact"], "迟到的登记必须移除")
        must(not _staged(root / "store"), "取消后暂存应清理")
        recovery = _recovery_files(root / "store")
        must(len(recovery) == 1, f"登记后取消应留恢复记录：{recovery}")
        payload = json.loads(recovery[0].read_text(encoding="utf-8"))
        must(payload.get("reason") == "cancelled_after_ledger_add", str(payload))
        must(payload.get("removed") is True, f"应记录登记条目已移除：{payload}")
        must(Path(payload.get("saved", "")).is_file(), "持久副本保留供恢复核对")


@check("T-14 正式 Prepare 验收：精确句柄、声明范围与归属")
def test_formal_acceptance_exact_and_declared() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        pocket = add_pocket(ledger, raw.handle)
        product = make_prepared_receptor_dir(workspace.work)
        service = RegistrationService(store_root=root / "store")
        published = service.register({
            "path": product.name, "kind": "receptor", "summary": "prepared receptor",
            "purpose": "prepared_receptor", "parents": [str(raw.handle), str(pocket.handle)],
        }, session=session, ledger=ledger, root=root)
        must(published.ok, published.message or str(published.missing))
        handle = published.handle

        ambiguous = output_contract.verify_handle(
            "PreparedReceptor", ledger=ledger, kind="receptor",
            purpose="prepared_receptor", stage="prepared", require_active=True,
        )
        must(ambiguous is not None and ambiguous.code == "ambiguous_handle",
             f"多个同类条目不能沿用最后一条：{ambiguous}")
        good_exact = output_contract.verify_handle(
            "PreparedReceptor", ledger=ledger, kind="receptor", exact=handle,
            purpose="prepared_receptor", stage="prepared", require_active=True,
        )
        must(good_exact is None, f"精确 prepared 句柄应通过：{good_exact}")
        raw_exact = output_contract.verify_handle(
            "PreparedReceptor", ledger=ledger, kind="receptor", exact=str(raw.handle),
            purpose="prepared_receptor", stage="prepared", require_active=True,
        )
        must(raw_exact is not None and raw_exact.code == "purpose_mismatch",
             f"原始受体不能冒充 prepared：{raw_exact}")

        task = AgentTask(
            task_id="task_a", role="prepare", objective="prepare receptor",
            input_refs={"structure": str(raw.handle)},
            acceptance_criteria=[{
                "kind": "handle_registered", "target": "handle:receptor",
                "output": "PreparedReceptor", "source": "contract",
            }],
        )
        no_decl = AgentReport(task_id="task_a", agent_role="prepare", answer="done", produced_refs=(), used_refs=())
        failed = acceptance.check(task, report=no_decl, ledger=ledger, session=session)
        must(not failed.ok and any(f.code == "missing_handle" for f in failed.findings),
             f"未声明引用不能通过正式验收：{failed.findings}")
        ok_report = AgentReport(
            task_id="task_a", agent_role="prepare", answer="done",
            produced_refs=(handle,), used_refs=(),
        )
        passed = acceptance.check(task, report=ok_report, ledger=ledger, session=session)
        must(passed.ok, f"本次声明的 prepared 产出应通过正式验收：{passed.findings}")
        raw_report = AgentReport(
            task_id="task_a", agent_role="prepare", answer="raw borrowed",
            produced_refs=(str(raw.handle),), used_refs=(),
        )
        raw_failed = acceptance.check(task, report=raw_report, ledger=ledger, session=session)
        must(not raw_failed.ok and any(f.code == "purpose_mismatch" for f in raw_failed.findings),
             f"原始受体产出不能通过 prepared 验收：{raw_failed.findings}")

        foreign = ledger.add(
            "receptor", path=Path(published.path), summary="foreign same content",
            fingerprint="foreign-fp",
            meta={"kind": "receptor", "stage": "prepared", "purpose": "prepared_receptor",
                  "source_handle": str(raw.handle), "prepared_from": str(raw.handle)},
            parents=[raw.handle], link_current_receptor=False, published_by="other_task",
        )
        foreign_report = AgentReport(
            task_id="task_a", agent_role="prepare", answer="foreign",
            produced_refs=(str(foreign.handle),), used_refs=(),
        )
        foreign_failed = acceptance.check(task, report=foreign_report, ledger=ledger, session=session)
        must(not foreign_failed.ok and any(f.code == "source_mismatch" for f in foreign_failed.findings),
             f"别的任务产物不能冒领为本次产出：{foreign_failed.findings}")

        ledger.invalidate(handle, "expired", cascade=False)
        invalid_exact = output_contract.verify_handle(
            "PreparedReceptor", ledger=ledger, kind="receptor", exact=handle,
            purpose="prepared_receptor", stage="prepared", require_active=True,
        )
        must(invalid_exact is not None and invalid_exact.code == "artifact_invalidated",
             f"失效句柄不能当正式交付：{invalid_exact}")


@check("T-15 普通交付文件独立验收，不借登记表同类历史")
def test_plain_deliverable_acceptance() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        plain = workspace.work / "plain.txt"
        plain.write_text("ordinary deliverable", encoding="utf-8")
        report = AgentReport(
            task_id="task_a", agent_role="prepare", answer="plain file ready",
            deliverables=[{"ref": "", "path": str(plain), "kind": "file", "readable": True}],
        )
        task = AgentTask(
            task_id="task_a", role="prepare", objective="deliver a plain file",
            acceptance_criteria=[{
                "kind": "artifact_exists", "target": "path:plain.txt",
                "output": "PlainFile", "source": "contract",
            }],
        )
        passed = acceptance.check(task, report=report, ledger=ledger, workspace=workspace.work)
        must(passed.ok, f"普通可读文件应通过独立验收：{passed.findings}")

        missing_task = AgentTask(
            task_id="task_a", role="prepare", objective="deliver a plain file",
            acceptance_criteria=[{
                "kind": "artifact_exists", "target": "path:absent.txt",
                "output": "PlainFile", "source": "contract",
            }],
        )
        failed = acceptance.check(missing_task, report=report, ledger=ledger, workspace=workspace.work)
        must(not failed.ok and any(f.code == "missing_path" for f in failed.findings),
             f"普通文件缺失不能借登记表历史补足：{failed.findings}")


@check("T-16 报告区分新发布与复用，父级结算不把复用冒领为产出")
def test_reports_produced_vs_used_and_returned() -> None:
    with isolated() as root:
        f1 = root / "new.txt"
        f1.write_text("new", encoding="utf-8")
        f2 = root / "old.txt"
        f2.write_text("old", encoding="utf-8")
        ledger = SessionLedger(session_id="child", snapshot_path=root / "ledger.json")
        e1 = ledger.add("artifact", path=f1, summary="new", fingerprint="n", meta={"kind": "file"},
                        link_current_receptor=False, published_by="task_a")
        e2 = ledger.add("artifact", path=f2, summary="old", fingerprint="o", meta={"kind": "file"},
                        link_current_receptor=False, published_by="task_a")
        child = Session(id="child", task_id="task_a", logical_task_id="task_a", depth=1,
                        workspace_mode="task", parent_id="parent")
        message = child.add_message(Message(role="assistant", session_id=child.id))
        message.add_part(Part(type=PartType.TOOL, tool_name="register_product",
                              tool_status=ToolStatus.COMPLETED, tool_output="已登记 artifact#1",
                              tool_meta={"handle": "artifact#1", "reused": False}))
        message.add_part(Part(type=PartType.TOOL, tool_name="register_product",
                              tool_status=ToolStatus.COMPLETED, tool_output="已复用 artifact#2",
                              tool_meta={"handle": "artifact#2", "reused": True}))
        produced = reports.produced_refs_for(child)
        used = reports.used_refs_for(child)
        must(produced == [str(e1.handle)], f"新发布才进 produced_refs：{produced}")
        must(str(e2.handle) in used and str(e1.handle) not in used, f"复用进 used_refs：{used}")
        returned = reports.returned_refs_for(child, None, ledger)
        must(returned == [str(e1.handle)], f"父级结算只交出新发布且可读的引用：{returned}")
        foreign_file = root / "foreign.txt"
        foreign_file.write_text("foreign", encoding="utf-8")
        foreign = ledger.add("artifact", path=foreign_file, summary="foreign", fingerprint="f",
                             meta={"kind": "file"}, link_current_receptor=False, published_by="other")
        message.add_part(Part(type=PartType.TOOL, tool_name="register_product",
                              tool_status=ToolStatus.COMPLETED, tool_output="已登记 artifact#3",
                              tool_meta={"handle": str(foreign.handle), "reused": False}))
        must(str(foreign.handle) not in reports.returned_refs_for(child, None, ledger),
             "别的任务登记的引用不能结算成本次产出")


@check("T-17 Pocket register_artifact 回归：共用复制服务与复用不重复")
def test_pocket_register_artifact_regression() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        source = workspace.work / "pocket_result.txt"
        source.write_text("pocket output", encoding="utf-8")

        async def run():
            return await RegisterArtifactTool().run({
                "path": source.name, "summary": "pocket script result", "parents": [],
                "label": "probe", "ledger": ledger, "session": session, "root": root,
            })

        first = asyncio.run(run())
        must(not first.failed, first.output)
        handle = str(first.meta.get("handle") or "")
        must(handle.startswith("artifact#") and first.meta.get("reused") is False, str(first.meta))
        saved = Path(first.meta.get("path") or "")
        must(saved.is_file() and saved.read_text(encoding="utf-8") == "pocket output", "Pocket 副本不可读")
        must("artifacts" in saved.parts and "pocket" in saved.parts, f"应发布到 Pocket 持久目录：{saved}")
        entry = ledger.get(handle)
        must(entry.meta.get("kind") == "analysis_result" and entry.meta.get("label") == "probe", str(entry.meta))
        must(source.read_text(encoding="utf-8") == "pocket output", "Pocket 登记不改原件")

        second = asyncio.run(run())
        must(not second.failed and second.meta.get("reused") is True, f"二次应复用：{second}")
        must(str(second.meta.get("handle")) == handle, str(second.meta))
        must(len([e for e in ledger.entries() if e.handle.kind == "artifact"]) == 1,
             "Pocket 复用不能重复登记")


@check("T-18 来源父项必须存在、可见、有效且不冒用其他任务")
def test_parent_validation() -> None:
    with isolated() as root:
        session, ledger, workspace = make_env(root)
        raw = add_raw_receptor(ledger)
        pocket = add_pocket(ledger, raw.handle)
        bucket = workspace.work / "file.txt"
        bucket.write_text("payload", encoding="utf-8")
        service = RegistrationService(store_root=root / "store")
        args = {
            "path": bucket.name, "kind": "artifact", "summary": "needs valid parent",
            "purpose": "file", "parents": ["artifact#99"],
        }
        missing = service.register(args, session=session, ledger=ledger, root=root)
        must(not missing.ok and missing.error_code == "validation_failed", f"不存在的父项应拒绝：{missing}")
        must(any("artifact#99" in item for item in missing.missing), str(missing.missing))

        ledger.invalidate(pocket.handle, "no longer valid", cascade=False)
        bad = service.register({**args, "parents": [str(pocket.handle)]}, session=session,
                               ledger=ledger, root=root)
        must(not bad.ok and bad.error_code == "validation_failed", f"失效父项应拒绝：{bad}")

        other_ledger = SessionLedger(session_id="ses_other", snapshot_path=root / "other.json")
        foreign = other_ledger.add(
            "receptor", path=None, summary="foreign parent", fingerprint="foreign-parent",
            meta={"kind": "receptor", "stage": "raw"}, link_current_receptor=False,
            published_by="other_task",
        )
        foreign_bad = service.register({**args, "parents": [str(foreign.handle)]},
                                       session=session, ledger=other_ledger, root=root)
        must(not foreign_bad.ok and foreign_bad.error_code == "validation_failed",
             f"其他任务父项应拒绝：{foreign_bad}")
        must(any("其他任务" in item or "归属" in item for item in foreign_bad.missing),
             str(foreign_bad.missing))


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
