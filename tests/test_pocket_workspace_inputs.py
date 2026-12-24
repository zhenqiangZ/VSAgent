"""RT5-01：输入校验、文件交付、动态更新与阻塞反馈。

全部使用临时目录、合成文件与临时账本；覆盖 V01、V02、V12、R01–R05、T14
以及 I1–I7 的实际调用链（dispatch_campaign → dispatcher → workspace →
受控 Bash 进程）。不读取真实会话或业务名称作为产品分支。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-01-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.domain import structure as structure_module  # noqa: E402
from vsagent.core.agent.execution import reports as reports_module  # noqa: E402
from vsagent.core.agent.execution.host import AgentHost  # noqa: E402
from vsagent.core.agent.execution.pocket_scope import scope_for  # noqa: E402
from vsagent.core.agent.execution.spawn import DispatchCampaignTool  # noqa: E402
from vsagent.core.agent.execution.workspace import (  # noqa: E402
    TaskWorkspace,
    materialize_inputs,
    workspace_for,
)
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.tools import BashTool, ReadTool, ToolError  # noqa: E402
from vsagent.core.agent.validators import inputs as input_checks  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartRole, PartType, Session  # noqa: E402
from vsagent.core.session_manager import SessionManager  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


class _Loop:
    context_window = 128_000
    last_exit_reason = None

    def __init__(self, ledger: Any, executions: list[str], answer: str = "已完成") -> None:
        self.ledger = ledger
        self.executions = executions
        self.answer = answer
        self.cancelled = False

    def tool_specs(self, session: Session) -> list[Any]:
        return []

    async def stream_reply(self, session: Session, prompt: str) -> None:
        self.executions.append(session.id)
        message = Message(role="assistant", session_id=session.id)
        message.add_part(
            Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text=self.answer)
        )
        session.add_message(message)

    def cancel(self) -> None:
        self.cancelled = True


def _file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _session(name: str, *, task: str = "task", attempt: int = 1, files: tuple[Path, ...] = ()) -> Session:
    session = Session(
        id=name, depth=1, task_id=task, task_attempt=attempt,
        agent_role="pocket", workspace_mode="task",
    )
    message = Message(role="user", session_id=session.id)
    for path in files:
        message.add_part(Part(type=PartType.FILE, file_path=str(path), text=path.name))
    session.add_message(message)
    return session


def _ledger(name: str, entries: list[tuple[str, Path | None, str]]) -> SessionLedger:
    folder = WORK / name
    folder.mkdir(parents=True, exist_ok=True)
    ledger = SessionLedger(session_id="", snapshot_path=folder / "ledger.json")
    for kind, path, summary in entries:
        ledger.add(kind, path=path, summary=summary, link_current_receptor=False)
    return ledger


def _add_at_handles(ledger: SessionLedger, specs: dict[str, Path]) -> None:
    """按指定 handle 序号填充占位项，让目标对象落在指定编号。"""
    wanted: dict[str, list[tuple[int, Path]]] = {}
    for handle, path in specs.items():
        kind, seq = handle.split("#")
        wanted.setdefault(kind, []).append((int(seq), path))
    for kind, rows in wanted.items():
        top = max(seq for seq, _ in rows)
        mapping = {seq: path for seq, path in rows}
        for seq in range(1, top + 1):
            path = mapping.get(seq)
            if path is None:
                ledger.add(kind, summary=f"占位 {kind}#{seq}", fingerprint=f"ph-{kind}-{seq}",
                           link_current_receptor=False)
            else:
                ledger.add(kind, path=path, summary=f"合成 {kind}#{seq}",
                           fingerprint=f"fp-{kind}-{seq}", link_current_receptor=False)


async def _dispatch(
    host: AgentHost,
    root: Session,
    ledger: SessionLedger,
    invocation: str,
    inputs: Any,
    *,
    task: str = "使用给定输入完成核对",
    agent: str = "pocket",
):
    return await DispatchCampaignTool().execute(
        {"agent": agent, "task": task, "inputs": inputs},
        session=root, spawner=host, context=ledger, invocation=invocation,
    )


async def _close(host: AgentHost) -> None:
    tasks = list(host._tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await host._live_writer.flush()
    host.shutdown()


def _make_host(work: Path, ledger: SessionLedger, executions: list[str], answer: str = "已完成") -> tuple[AgentHost, Session]:
    work.mkdir(parents=True, exist_ok=True)
    manager = SessionManager(work / "state.toml")
    host = AgentHost(manager, lambda session, _ledger: _Loop(ledger, executions, answer), EventBus(), work)
    root = manager.new_session("主控", workspace_mode="task")
    host._ledgers[root.family_id] = ledger
    return host, root


async def check_v01_v02_r02_and_workspace_mixed() -> None:
    """V01/R02/I1–I4：纯句柄、非法带说明字段与有效附件同时存在。"""
    files = WORK / "v01"
    good = _file(files / "good.csv", "k,v\nx,1\n")
    other = _file(files / "other.txt", "OTHER-BYTES\n")
    attach = _file(files / "attach.txt", "ATTACH-BYTES\n")
    ledger = _ledger("v01-ledger", [
        ("artifact", good, "合成表"),
        ("receptor", other, "合成受体"),
    ])
    session = _session("ses_v01", task="v01", files=(attach,))
    session.input_refs = {
        "table": "artifact#1",
        "broken": "receptor#2（合成说明）",
    }
    session.input_specs = {
        "table": {"description": "用户指定的合成表", "assets": ["source"], "required": True},
        "broken": {"description": "带说明的非法机器字段", "assets": ["source"], "required": True},
    }
    ws = workspace_for(session, ledger=ledger)
    rows = {row["slot"]: row for row in ws.manifest()["inputs"]}
    check(rows["table"]["state"] == "ready", "V01 纯句柄保留并准备为可读文件")
    check(rows["attachment_1"]["state"] == "ready", "V01 有效附件与登记引用并存")
    check(rows["broken"]["state"] == "invalid_ref", "V01 非法机器字段不被静默跳过")
    check(rows["broken"]["path"] is None and not rows["broken"]["ref"], "V01 非法项占位且不回显宿主路径")
    manifest_text = json.dumps(ws.manifest(), ensure_ascii=False)
    check(str(good) not in manifest_text and str(attach) not in manifest_text, "清单不写宿主绝对路径")
    check(ws.input_paths()[0].is_file() and any(p.name.endswith("attach.txt") for p in ws.input_paths()),
          "V01 有效输入与附件都实际落盘")
    env = ws.env_text()
    check("broken" in env and "invalid_ref" in env, "V01 资源视图列出非法槽位与原因")
    check(str(good) not in env and str(attach) not in env, "V01 资源视图不泄露宿主路径")

    declared = input_checks.parse_declared_inputs([
        {"slot": "table", "ref": "artifact#1", "assets": ["source"]},
        {"slot": "broken", "ref": "receptor#2（合成说明）", "assets": ["source"]},
    ])
    check(declared.declared == 2 and len(declared.specs) == 1, "V01 解析保留有效项并统计声明数")
    check(declared.issues and declared.issues[0].slot == "broken"
          and declared.issues[0].code == "invalid_ref", "V01 非法项定位到槽位")

    executions: list[str] = []
    host, root = _make_host(files / "host", ledger, executions)
    try:
        try:
            await _dispatch(host, root, ledger, "root/v01/prt1", [
                {"slot": "table", "ref": "artifact#1", "assets": ["source"]},
                {"slot": "broken", "ref": "receptor#2（合成说明）", "assets": ["source"]},
            ])
        except ToolError as error:
            text = str(error)
        else:
            raise AssertionError("非法机器字段应当被拒绝")
        check("invalid_ref" in text and "broken" in text, f"R02 非法值定位到槽位：{text}")
        check(not host.children_of(root.id) and not executions, "R02 非法输入不创建子会话也不启动模型")
        root_attach = _file(files / "root-attach.txt", "ROOT-ATTACH\n")
        user_message = Message(role="user", session_id=root.id)
        user_message.add_part(Part(
            type=PartType.FILE, file_path=str(root_attach), text="root-attach.txt"
        ))
        root.add_message(user_message)
        ok = await _dispatch(host, root, ledger, "root/v01/prt2", [
            {"slot": "table", "ref": "artifact#1", "description": "纯句柄", "assets": ["source"]},
        ])
        check(not ok.failed and len(host.children_of(root.id)) == 1, "R02 纯句柄走登记解析并成功派发")
        child = host.children_of(root.id)[0]
        child_ws = workspace_for(child, ledger=ledger)
        child_rows = {row["slot"]: row for row in child_ws.manifest()["inputs"]}
        check(child_rows.get("table", {}).get("state") == "ready"
              and child_rows.get("attachment_1", {}).get("state") == "ready",
              "V01 真实派发同时交付纯句柄与父会话有效附件")
        attach_row = child_rows.get("attachment_1") or {}
        check(bool(attach_row.get("path"))
              and (child_ws.work / attach_row["path"]).read_text(encoding="utf-8") == "ROOT-ATTACH\n",
              "V01 继承的普通附件成为脚本可读文件")
    finally:
        await _close(host)


async def check_r01_success_chain_and_readable() -> None:
    """R01：真实派发入口交付三个槽位，受控进程逐字节读到输入且写入被拒。"""
    files = WORK / "r01"
    p6 = _file(files / "alpha.txt", "ALPHA-0006\n")
    p4 = _file(files / "beta.csv", "key,value\nnoop,4\n")
    p3 = _file(files / "gamma.txt", "GAMMA-0003\n")
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    _add_at_handles(ledger, {
        "receptor#3": p3, "receptor#6": p6, "artifact#4": p4,
    })
    executions: list[str] = []
    host, root = _make_host(files / "host", ledger, executions, answer="三份输入读取完成")
    try:
        result = await _dispatch(host, root, ledger, "root/r01/prt1", [
            {"slot": "receptor_prepared", "ref": "receptor#6", "description": "合成受体", "assets": ["source"], "required": True},
            {"slot": "pocket", "ref": "artifact#4", "description": "合成表", "assets": ["source"], "required": True},
            {"slot": "other_structure", "ref": "receptor#3", "description": "另一合成结构", "assets": ["source"], "required": True},
        ])
        check(not result.failed and result.meta.get("status") == "completed", f"R01 派发与执行完成：{result.output[:200]}")
        children = host.children_of(root.id)
        check(len(children) == 1 and len(executions) == 1, "R01 只启动一个子会话/一次模型")
        child = children[0]
        ws = workspace_for(child, ledger=ledger)
        manifest = ws.manifest()
        rows = manifest["inputs"]
        check(len(rows) == 3 and all(row["state"] == "ready" for row in rows),
              f"R01 声明数/成功数一致：{[r['state'] for r in rows]}")
        check(all(row["path"] and not Path(row["path"]).is_absolute() for row in rows),
              "R01 清单路径为相对任务工作目录的只读路径")
        paths = [row["path"] for row in rows]
        command = " && ".join(f"printf '%s' '{tag}'; cat {path}; echo" for tag, path in zip(
            ("P6:", "P4:", "P3:"), paths
        ))
        run = await BashTool(timeout=10).execute({"command": command}, session=child)
        check(not run.failed and run.meta.get("isolated") is True, f"R01 受控进程成功：{run.output[:200]}")
        check("P6:ALPHA-0006" in run.output and "P4:key,value" in run.output and "P3:GAMMA-0003" in run.output,
              "R01 三个槽位被脚本逐字节读到")
        denied = await BashTool(timeout=10).execute(
            {"command": f"echo x >> {paths[0]}; echo rc=$?"}, session=child
        )
        check("rc=1" in denied.output or "Read-only" in denied.output, "R01 原始输入在受控进程内只读")
        read = await ReadTool(cwd=ROOT).execute({"path": paths[0]}, session=child)
        check(not read.failed and "ALPHA-0006" in read.output, "R01 文件工具也能读同一输入")
        check(str(p6) not in ws.env_text() and str(p6) not in json.dumps(manifest, ensure_ascii=False),
              "R01 清单与环境视图不泄露宿主路径")
    finally:
        await _close(host)


async def check_v12_r03_missing_stops_before_model() -> None:
    """V12/R03：对象只有登记元数据或文件缺失时，启动前按确定性模板阻塞。"""
    files = WORK / "v12"
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    ledger.add("artifact", summary="只有元数据", fingerprint="meta-only",
               link_current_receptor=False)
    gone = _file(files / "gone.csv", "temporary\n")
    ledger.add("artifact", path=gone, summary="文件后来缺失", fingerprint="gone-fp",
               link_current_receptor=False)
    gone.unlink()
    executions: list[str] = []
    host, root = _make_host(files / "host", ledger, executions)
    try:
        first = await _dispatch(host, root, ledger, "root/v12/prt1", [
            {"slot": "source_b", "ref": "artifact#1", "assets": ["source"], "required": True},
        ])
        check(first.failed and first.meta.get("status") == "blocked", "V12 无文件时返回 blocked")
        check("当前无法完成" in first.output and "缺少的输入为source_b" in first.output,
              f"V12 使用确定性阻塞模板：{first.output}")
        check("原因为missing_asset" in first.output and "已完成的部分为无" in first.output,
              "V12 阻塞原因与空成果渲染明确")
        check(not host.children_of(root.id) and not executions, "V12 必要输入缺失时不启动子模型")
        again = await _dispatch(host, root, ledger, "root/v12/prt2", [
            {"slot": "source_b", "ref": "artifact#1", "assets": ["source"], "required": True},
        ])
        check(again.failed and again.meta.get("status") == "blocked"
              and not host.children_of(root.id) and not executions,
              "V12 条件未变不重复派发")
        check(first.meta.get("unresolved", [{}])[0].get("slot") == "source_b"
              and first.meta["unresolved"][0].get("reason") == "missing_asset",
              "V12 回传缺失槽位与原因")

        missing_file = await _dispatch(host, root, ledger, "root/v12/prt3", [
            {"slot": "source_c", "ref": "artifact#2", "assets": ["source"], "required": True},
        ])
        check(missing_file.failed and missing_file.meta.get("status") == "blocked"
              and "missing_asset" in missing_file.output,
              f"R03 登记对象存在但文件缺失：{missing_file.output}")
        check("unknown_ref" not in missing_file.output, "R03 不把对象存在文件缺失误报为对象不存在")
        check(len(ledger.entries(include_inactive=True)) >= 2, "V12 保留原登记条目")
        check(not host.children_of(root.id) and not executions,
              "R03 清单为空且核心文件必需时零次模型/探索调用")
    finally:
        await _close(host)


async def check_r04_partial_and_optional() -> None:
    """R04：元数据可回答一项、文件依赖项缺失时 partial；仅缺可选项不阻塞。"""
    from vsagent.core.agent.execution.reports import build as build_report
    from vsagent.core.agent.roles.profiles import profile

    files = WORK / "r04"
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    ledger.add("artifact", summary="可读元数据", fingerprint="meta", link_current_receptor=False)
    ledger.add("artifact", summary="缺少文件的对象", fingerprint="missing-file",
               link_current_receptor=False)
    good = _file(files / "good.txt", "GOOD\n")
    ledger.add("artifact", path=good, summary="可用文件", fingerprint="good",
               link_current_receptor=False)
    executions: list[str] = []
    host, root = _make_host(files / "host", ledger, executions,
                            answer="已根据登记元数据给出可用结论。")
    try:
        result = await _dispatch(host, root, ledger, "root/r04/prt1", [
            {"slot": "metadata", "ref": "artifact#1", "description": "元数据", "required": True},
            {"slot": "data", "ref": "artifact#2", "assets": ["source"], "required": True},
        ])
        check(result.meta.get("status") == "partial",
              f"R04 部分有效结果返回 partial：{result.meta.get('status')}")
        check("已根据登记元数据给出可用结论" in result.output, "R04 正文保留有效成果")
        check("data" in result.output, "R04 缺失槽位单列在返回与摘要中")
        child = host.children_of(root.id)[0]
        built = build_report(child, profile("pocket"), ledger=ledger)
        check(built.report.task_status == "partial", "R04 报告状态为 partial")
        check("已根据登记元数据" in built.report.answer, "R04 报告保留正式回答")
        check(any("data" in item for item in built.report.unresolved_questions), "R04 未完成项单列")
        check(any("data" in item for item in built.report.limitations), "R04 限制写明缺失槽位")
        check("当前无法完成" not in built.report.blocked_reason, "R04 部分完成不使用阻塞模板")

        optional = await _dispatch(host, root, ledger, "root/r04/prt2", [
            {"slot": "required_file", "ref": "artifact#3", "assets": ["source"], "required": True},
            {"slot": "optional_b", "ref": "artifact#2", "assets": ["source"], "required": False},
        ])
        check(not optional.failed and optional.meta.get("status") == "completed",
              f"可选输入缺失不阻塞目标：{optional.meta.get('status')}")
        check("当前无法完成" not in optional.output, "仅缺可选项时不使用阻塞模板")
        opt_child = host.children_of(root.id)[-1]
        opt_built = build_report(opt_child, profile("pocket"), ledger=ledger)
        check(opt_built.report.task_status == "completed", "可选缺失仍可完成")
        check(any("可选输入" in item for item in opt_built.report.limitations),
              "可选缺失只在限制中说明")
    finally:
        await _close(host)


async def check_r05_recovery_and_condition_change() -> None:
    """R05：缺失文件补齐后才重新执行；恢复前后不误复用阻塞结论。"""
    files = WORK / "r05"
    source = _file(files / "table.csv", "a,b\n1,2\n")
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    entry = ledger.add("artifact", path=source, summary="可恢复输入",
                       fingerprint="r05-fp", link_current_receptor=False)
    source.unlink()
    executions: list[str] = []
    host, root = _make_host(files / "host", ledger, executions)
    try:
        blocked = await _dispatch(host, root, ledger, "root/r05/prt1", [
            {"slot": "table", "ref": str(entry.handle), "assets": ["source"], "required": True},
        ])
        check(blocked.failed and blocked.meta.get("status") == "blocked"
              and len(host.children_of(root.id)) == 0 and not executions,
              "R05 文件缺失时阻塞且不启动模型")
        _file(source, "a,b\n1,2\n")
        fixed = await _dispatch(host, root, ledger, "root/r05/prt2", [
            {"slot": "table", "ref": str(entry.handle), "assets": ["source"], "required": True},
        ])
        check(not fixed.failed and len(host.children_of(root.id)) == 1 and len(executions) == 1,
              "R05 文件补齐后条件改变才重新执行")
        child = host.children_of(root.id)[0]
        ws = workspace_for(child, ledger=ledger)
        row = next(row for row in ws.manifest()["inputs"] if row["slot"] == "table")
        check(row["state"] == "ready" and row["path"], "R05 补齐后发布可读路径")
        run = await BashTool(timeout=10).execute({"command": f"cat {row['path']}"}, session=child)
        check(not run.failed and "1,2" in run.output, "R05 后续命令读到补齐后的文件")
        # 权限变化：登记失效后再次准备不应继续暴露旧文件。
        ledger.invalidate(entry.handle, "权限撤回")
        ws_after = workspace_for(child, ledger=ledger)
        rows_after = {row["slot"]: row for row in ws_after.manifest()["inputs"]}
        check(rows_after["table"]["state"] == "stale_version" and rows_after["table"]["path"] is None,
              "R05 撤权后移除后续可见性")
        check(not ws_after.input_paths(), "R05 撤权后清单不再提供可读路径")
        denied_read = await ReadTool(cwd=ROOT).execute({"path": row["path"]}, session=child)
        check(denied_read.failed, "R05 撤权后旧路径读取被拒")
        check(not allowed_write(ws_after, row["path"]), "R05 输入路径始终只读")
    finally:
        await _close(host)


def allowed_write(ws: TaskWorkspace, path: str) -> bool:
    from vsagent.core.agent.execution.pocket_scope import PocketScope

    scope = PocketScope(
        workspace=ws.root, writable=ws.work, references=ws.references,
        inputs=ws.input_paths(), outputs=ws.outputs, tmp=ws.tmp,
    )
    return scope.permitted("write", {"path": path})[0]


def _concurrent_setup(files: Path) -> tuple[SessionLedger, Session, Path]:
    a = _file(files / "a.csv", "A\n")
    b = _file(files / "b.csv", "B\n")
    c = _file(files / "c.csv", "C\n")
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    ledger.add("artifact", path=a, summary="A", link_current_receptor=False)
    ledger.add("artifact", path=b, summary="B", link_current_receptor=False)
    ledger.add("artifact", path=c, summary="C", link_current_receptor=False)
    session = _session("ses_v02", task="v02")
    session.input_refs = {"a": "artifact#1"}
    session.input_specs = {"a": {"description": "A", "assets": ["source"], "required": True}}
    return ledger, session, files


def check_v02_revision_and_late_publish() -> None:
    """V02/I7：修订只在有效变化时递增；迟到旧版本不能覆盖新清单。"""
    files = WORK / "v02"
    files.mkdir(parents=True, exist_ok=True)
    ledger, session, folder = _concurrent_setup(files)
    ws = workspace_for(session, ledger=ledger)
    first = ws.manifest()
    check(first["revision"] == 1 and len(first["inputs"]) == 1, "V02 首次准备发布修订 1")
    again = materialize_inputs(session, ledger=ledger)
    check(again["revision"] == 1 and not again["changed"], "V02 重复准备不制造虚假修订")
    session.input_refs = {"a": "artifact#1", "b": "artifact#2"}
    session.input_specs["b"] = {"description": "B", "assets": ["source"], "required": True}
    second = materialize_inputs(session, ledger=ledger)
    check(second["revision"] == 2 and second["changed"], "V02 新增有效资源后修订递增")

    # 模拟并发中的迟到旧版本：旧请求基于修订 2 准备，新请求先发布修订 3。
    import vsagent.core.agent.execution.workspace as workspace_module

    session.input_refs = {"a": "artifact#1", "b": "artifact#2", "c": "artifact#3"}
    session.input_specs["c"] = {"description": "C", "assets": ["source"], "required": True}
    original_stage = workspace_module._stage_resource
    started = threading.Event()
    release = threading.Event()
    calls = {"count": 0}

    def delayed(plan: Any, stage_dir: Path):
        if plan.slot == "c" and calls["count"] == 0:
            calls["count"] += 1
            started.set()
            release.wait(timeout=5)
        return original_stage(plan, stage_dir)

    workspace_module._stage_resource = delayed
    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []

    def old_worker() -> None:
        try:
            results.append(materialize_inputs(session, ledger=ledger))
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    try:
        worker = threading.Thread(target=old_worker)
        worker.start()
        check(started.wait(timeout=5), "V02 旧版本准备阶段已启动并在复制处暂停")
        # 主线程先发布包含 A/B/C 的新修订。
        newer = materialize_inputs(session, ledger=ledger)
        check(newer["revision"] == 3, "V02 竞态中的新准备发布修订 3")
        release.set()
        worker.join(timeout=10)
        check(not errors and not worker.is_alive(), "V02 迟到的旧请求正常结束")
    finally:
        workspace_module._stage_resource = original_stage
    final = ws.manifest()
    check(final["revision"] == 3, "V02 迟到旧请求没有覆盖或抬高新修订")
    check({row["slot"] for row in final["inputs"]} == {"a", "b", "c"},
          "V02 最终清单包含全部有效资源")
    check(not list(ws.tmp.iterdir()), "V02 迟到请求的临时目录已清理")


async def check_t14_dynamic_load_and_registry_no_mount() -> None:
    """T14/I7：任务中通过 load_structure 获取的对象立即进入清单，下次命令可读。"""
    from vsagent.core.agent.domain.listing import RegistryTool
    from vsagent.core.agent.domain.structure import LoadStructureTool

    files = WORK / "t14"
    files.mkdir(parents=True, exist_ok=True)
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    extra = _file(files / "not_mounted.txt", "SHOULD-NOT-MOUNT\n")
    ledger.add("artifact", path=extra, summary="不应自动挂载",
               link_current_receptor=False)
    session = _session("ses_t14", task="t14")
    ws = workspace_for(session, ledger=ledger)
    check(ws.manifest_revision() == 0 and not ws.manifest()["inputs"],
          "T14 初始无输入时清单为空且修订为 0")
    queried = await RegistryTool().execute({}, context=ledger)
    check(not queried.failed, "T14 登记表查询正常完成")
    reread = workspace_for(session, ledger=ledger)
    check(reread.manifest_revision() == 0 and not reread.manifest()["inputs"],
          "T14 Registry 查询不触发批量挂载")

    pdb = _file(
        files / "synthetic.pdb",
        "HEADER    SYNTHETIC\n"
        "ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00  0.00           C\n"
        "END\n",
    )
    store = files / "structures"
    original_dir = structure_module.structure_dir
    structure_module.structure_dir = lambda: store
    try:
        result = await LoadStructureTool().execute(
            {"source": "file", "path": str(pdb)}, context=ledger, session=session
        )
        check(not result.failed, f"T14 合成结构导入成功：{result.output[:120]}")
        check(result.meta.get("input_state") == "ready" and result.meta.get("prepared") is True,
              "T14 登记成功后返回文件准备状态")
        check(bool(result.meta.get("ref")) and bool(result.meta.get("script_path")),
              "T14 返回 ref 与脚本可读路径")
        handle = str(result.meta.get("ref"))
        ws2 = workspace_for(session, ledger=ledger)
        manifest = ws2.manifest()
        check(manifest["revision"] == 1, "T14 load_structure 后清单修订增加")
        row = next(row for row in manifest["inputs"] if row["ref"] == handle)
        check(row["state"] == "ready" and row["path"] == result.meta.get("script_path"),
              "T14 清单与返回路径一致")
        check(str(pdb) not in json.dumps(manifest, ensure_ascii=False),
              "T14 新清单仍不暴露宿主路径")
        run = await BashTool(timeout=10).execute(
            {"command": f"cat {result.meta['script_path']}"}, session=session
        )
        check(not run.failed and "SYNTHETIC" in run.output and "ATOM" in run.output,
              "T14 下一次受控执行读到新获取文件")
        entries_before = len(ledger.entries())
        repeated = await LoadStructureTool().execute(
            {"source": "file", "path": str(pdb)}, context=ledger, session=session
        )
        check(not repeated.failed and repeated.meta.get("ref") == handle,
              "T14 重复提交复用同一登记引用")
        check(len(ledger.entries()) == entries_before, "T14 不重复创建正式对象")
        ws3 = workspace_for(session, ledger=ledger)
        check(ws3.manifest_revision() == 1, "T14 重复提交不制造虚假修订")
    finally:
        structure_module.structure_dir = original_dir


def check_mixed_same_name_and_inplace_update() -> None:
    """混合附件、同名不同来源不覆盖；附件原址替换更新修订；登记源改写作废。"""
    files = WORK / "mix"
    src1 = _file(files / "d1" / "same.txt", "SOURCE-ONE\n")
    src2 = _file(files / "d2" / "same.txt", "SOURCE-TWO\n")
    att1 = _file(files / "a1" / "report.txt", "ATTACH-ONE\n")
    att2 = _file(files / "a2" / "report.txt", "ATTACH-TWO\n")
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    ledger.add("artifact", path=src1, summary="同名一", link_current_receptor=False)
    ledger.add("artifact", path=src2, summary="同名二", link_current_receptor=False)
    session = _session("ses_mix", task="mix", files=(att1, att2))
    session.input_refs = {"one": "artifact#1", "two": "artifact#2"}
    session.input_specs = {
        "one": {"description": "一", "assets": ["source"], "required": True},
        "two": {"description": "二", "assets": ["source"], "required": True},
    }
    ws = workspace_for(session, ledger=ledger)
    inputs = ws.manifest()["inputs"]
    check(len(inputs) == 4 and all(row["state"] == "ready" for row in inputs),
          f"混合附件与登记引用全部准备：{[(r['slot'], r['state']) for r in inputs]}")
    paths = [row["path"] for row in inputs]
    check(len(set(paths)) == 4, "同名不同来源各有独立路径")
    contents = {row["slot"]: (ws.work / row["path"]).read_text(encoding="utf-8") for row in inputs}
    check(contents["one"] == "SOURCE-ONE\n" and contents["two"] == "SOURCE-TWO\n",
          "同名登记对象内容互不覆盖")
    check(contents["attachment_1"] == "ATTACH-ONE\n"
          and contents["attachment_2"] == "ATTACH-TWO\n",
          "同名附件内容互不覆盖")
    revision = ws.manifest_revision()
    _file(att1, "ATTACH-ONE-NEW\n")
    ws2 = workspace_for(session, ledger=ledger)
    check(ws2.manifest_revision() == revision + 1, "附件原址替换后修订递增")
    changed = {row["slot"]: row for row in ws2.manifest()["inputs"]}
    check((ws2.work / changed["attachment_1"]["path"]).read_text(encoding="utf-8") == "ATTACH-ONE-NEW\n",
          "原址替换后脚本看到新内容")
    _file(src1, "SOURCE-ONE-CHANGED\n")
    ws3 = workspace_for(session, ledger=ledger)
    rows3 = {row["slot"]: row for row in ws3.manifest()["inputs"]}
    check(rows3["one"]["state"] == "stale_version" and rows3["one"]["path"] is None,
          "登记源被改写后按 stale_version 处理，不复制未登记内容")
    check(rows3["two"]["state"] == "ready", "单项失效保留其他成功项")


def check_oversize_partial_failure() -> None:
    """I4：单项超限失败保留其他成功项并清理本次半成品。"""
    import vsagent.core.agent.execution.workspace as workspace_module

    files = WORK / "limits"
    small = _file(files / "small.txt", "12345\n")
    big = _file(files / "big.txt", "X" * 200)
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    ledger.add("artifact", path=small, summary="小文件", link_current_receptor=False)
    ledger.add("artifact", path=big, summary="大文件", link_current_receptor=False)
    session = _session("ses_limits", task="limits")
    session.input_refs = {"small": "artifact#1", "big": "artifact#2"}
    session.input_specs = {
        "small": {"assets": ["source"], "required": True},
        "big": {"assets": ["source"], "required": True},
    }
    original = workspace_module.INPUT_LIMIT_BYTES
    workspace_module.INPUT_LIMIT_BYTES = 20
    try:
        ws = workspace_for(session, ledger=ledger)
        rows = {row["slot"]: row for row in ws.manifest()["inputs"]}
        check(rows["small"]["state"] == "ready", "超限时小文件仍成功交付")
        check(rows["big"]["state"] == "oversize" and rows["big"]["path"] is None,
              "超限文件明确标 oversize 且不发布路径")
        check(rows["big"]["reason"] and str(big) not in json.dumps(ws.manifest(), ensure_ascii=False),
              "超限原因不泄露宿主路径")
        check(not list(ws.tmp.iterdir()), "单项失败后临时半成品已清理")
    finally:
        workspace_module.INPUT_LIMIT_BYTES = original


async def check_revocation_invalidates_cache_and_grant() -> None:
    """撤权时刷新 scope、失效读取缓存与旧任务授权。"""
    from vsagent.core.agent.execution.loop import AgentLoop
    from vsagent.core.agent.permission import PermissionPolicy
    from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig
    from vsagent.core.agent.tools import ToolRegistry

    files = WORK / "revoke"
    source = _file(files / "input.txt", "REVOKE-ME\n")
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    entry = ledger.add("artifact", path=source, summary="撤回对象", link_current_receptor=False)
    session = _session("ses_revoke", task="revoke")
    session.input_refs = {"item": str(entry.handle)}
    session.input_specs = {"item": {"assets": ["source"], "required": True}}
    ws = workspace_for(session, ledger=ledger)
    check(ws.manifest_revision() == 1 and ws.input_paths(), "撤权前清单可用")
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    loop = AgentLoop(
        EventBus(), OpenAICompatProvider(config), ToolRegistry(), config,
        workspace_root=ROOT, policy=PermissionPolicy(workspace_root=ROOT),
        ledger=ledger,
    )
    loop._sync_task_inputs(session)
    loop._input_watch[session.id] = {
        **loop._input_watch[session.id],
    }
    # 预热一个缓存条目并放入一个占位授权。
    loop.read_cache._store(
        "k",
        __import__("vsagent.core.agent.execution.read_cache", fromlist=["CacheEntry"]).CacheEntry(
            version="v", output="REVOKE-ME\n", where="read", summary="input"
        ),
    )
    from vsagent.core.agent.execution import task_grant

    request = task_grant.request_for(session, "write", {"path": "work-note.txt", "content": "x"})
    if request is not None:
        loop._task_grants[task_grant.key(session, "write")] = task_grant.create(request)
    ledger.invalidate(entry.handle, "用户撤回")
    ws_after = workspace_for(session, ledger=ledger)
    check(ws_after.manifest_revision() == 2 and not ws_after.input_paths(),
          "撤权后清单修订更新且不再可见")
    loop._sync_task_inputs(session)
    check(loop.read_cache.stats()["invalidations"] >= 1, "撤权后读取缓存失效")
    check(not loop._task_grants, "撤权后旧任务授权清除")
    scope = scope_for(session, ROOT, ledger=ledger)
    check(not scope.inputs, "撤权后 scope 不再包含输入路径")
    check(str(source) not in ws_after.env_text(), "撤权后的资源视图不泄露源路径")


def check_prompt_sources_and_templates() -> None:
    """提示词来源核对：产品原文 A/B/C 已落地且无占位符或测试材料写入。"""
    import re

    raw = (ROOT / "docs/autonomy/RT5-01.md").read_text(encoding="utf-8")
    blocks = [item.strip() for item in re.findall(r"```text\n(.*?)```", raw, re.S)]
    check(len(blocks) >= 4, f"任务书包含四段运行时原文：{len(blocks)}")
    dialog, product_a, product_b, product_c = blocks[:4]
    principal = (ROOT / "dist/rules/agents/principal.md").read_text(encoding="utf-8")
    check(principal.count(product_a) == 1, "主控规则只注入一次输入委派原文 A")
    check(dialog.splitlines()[0] not in principal, "对话框提示词不进入产品规则")
    labels = [line.split("　", 1)[0] for line in product_b.splitlines() if "　" in line]
    check(labels == [
        "本次输入清单版本", "可直接使用的文件", "仅可参考的登记信息",
        "缺少或受限的资源及影响", "工作目录", "交付目录",
    ], f"资源视图标签与原文 B 一致：{labels}")
    final_line = product_b.splitlines()[-1]
    # 真实资源视图不含占位符，最后一行与原文一致。
    files = WORK / "prompt"
    files.mkdir(parents=True, exist_ok=True)
    empty = workspace_for(_session("ses_prompt_view", task="prompt"), ledger=None)
    text = empty.env_text()
    for line in text.splitlines():
        check("{" not in line and "}" not in line, f"资源视图无残留占位符：{line[:30]}")
    check(text.splitlines()[-1] == final_line, "资源视图结尾与产品原文 B 一致")
    check(product_c.startswith("当前无法完成") and product_c.endswith("。"),
          "阻塞模板采自任务书原文 C")
    # 阻塞模板只渲染已核实的变量，不留占位符。
    rendered = input_checks.blocked_message(
        affected_goal="读取合成表",
        issues=[input_checks.InputIssue("table", "artifact#1", "missing_asset", "", True)],
        completed_scope=(),
    )
    check("{affected_goal}" not in rendered and "{" not in rendered, "阻塞消息无占位符")
    check(rendered.startswith("当前无法完成读取合成表。缺少的输入为table，原因为missing_asset。"),
          f"阻塞消息按原文 C 填充：{rendered}")
    check("已完成的部分为无。" in rendered, "空成果按原文渲染为无")

    # 最终组装消息与主控规则都只注入一份，不出现宿主路径或占位符。
    from vsagent.core.agent.execution.loop import AgentLoop
    from vsagent.core.agent.permission import PermissionPolicy
    from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig
    from vsagent.core.agent.research.workspace import Workspace
    from vsagent.core.agent.roles.prompt import stable_prefix
    from vsagent.core.agent.tools import ToolRegistry

    principal = Session(id="ses_prompt_principal", agent_role="principal")
    prefix = stable_prefix(Workspace(principal.id, root=ROOT), principal)
    check(product_a in prefix and prefix.count(product_a) == 1,
          "主控稳定前缀只注入一次输入委派原文 A")
    ledger = SessionLedger(session_id="", snapshot_path=files / "prompt_ledger.json")
    source = _file(files / "prompt-input.csv", "p,1\n")
    entry = ledger.add("artifact", path=source, summary="提示词合成输入", link_current_receptor=False)
    session = _session("ses_final_message", task="final-message")
    session.input_refs = {"table": str(entry.handle)}
    session.input_specs = {"table": {"description": "合成表", "assets": ["source"], "required": True}}
    ws = workspace_for(session, ledger=ledger)
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    loop = AgentLoop(
        EventBus(), OpenAICompatProvider(config), ToolRegistry(), config,
        workspace_root=ROOT, policy=PermissionPolicy(workspace_root=ROOT),
        ledger=ledger,
    )
    bundle = loop._assemble(session, "前缀", with_tools=False)
    joined = "\n".join(str(item.get("content") or "") for item in bundle.messages)
    row = ws.manifest()["inputs"][0]
    check("本次输入清单版本" in joined and row["path"] in joined,
          "最终模型消息携带任务资源视图与新清单路径")
    check(str(source) not in joined, "最终模型消息不泄露宿主源路径")
    check("{" not in joined.split("登记信息与可读文件分开列出")[0].split("本次输入清单版本")[-1],
          "最终模型消息的资源视图无占位符")


async def check_blocked_reuse_requires_condition_change() -> None:
    """条件未变化时复用已有阻塞证据，不重复派发；输入版本变化后才重派。"""
    files = WORK / "blocked-reuse"
    source = _file(files / "data.csv", "x,1\n")
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    entry = ledger.add("artifact", path=source, summary="输入", link_current_receptor=False)
    executions: list[str] = []
    host, root = _make_host(files / "host", ledger, executions)
    try:
        inputs = [{
            "slot": "data", "ref": str(entry.handle),
            "assets": ["source"], "required": True,
        }]
        first = await _dispatch(host, root, ledger, "root/br/prt1", inputs)
        check(not first.failed and len(host.children_of(root.id)) == 1,
              "阻塞复用测试先建立一次执行")
        child = host.children_of(root.id)[0]
        child.task_status = "blocked"
        child.finish_declaration = {
            "status": "blocked", "blocked_reason": "模拟缺少后续条件",
            "gaps": ["data"], "completed": [], "next_action": "",
            "invocation_id": child.invocation_id, "attempt": child.task_attempt,
        }
        second = await _dispatch(host, root, ledger, "root/br/prt2", inputs)
        check(second.failed and second.meta.get("status") == "blocked"
              and second.meta.get("reused") is True,
              f"同条件阻塞不重复派发并复用证据：{second.meta.get('status')}/{second.meta.get('reused')}")
        check(len(host.children_of(root.id)) == 1 and len(executions) == 1,
              "同条件阻塞没有新建子会话或再跑模型")
        from dataclasses import replace

        ledger._entries[str(entry.handle)] = replace(ledger.get(entry.handle), fingerprint="new-version")
        third = await _dispatch(host, root, ledger, "root/br/prt3", inputs)
        check(not third.failed and len(host.children_of(root.id)) == 2,
              "输入版本变化后允许重新执行相关分支")
    finally:
        await _close(host)


def check_report_block_template_and_legacy_manifest() -> None:
    """产品原文 C 经报告字段传达；旧清单保持原件并明确不可读。"""
    from vsagent.core.agent.execution.reports import build as build_report
    from vsagent.core.agent.roles.profiles import profile

    files = WORK / "report"
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    ledger.add("artifact", summary="只有元数据", link_current_receptor=False)
    session = _session("ses_report_block", task="report")
    session.input_refs = {"source_b": "artifact#1"}
    session.input_specs = {"source_b": {"assets": ["source"], "required": True}}
    workspace_for(session, ledger=ledger)
    built = build_report(session, profile("pocket"), ledger=ledger)
    check(built.report.task_status == "blocked", "报告在必要输入缺失时判 blocked")
    check(built.report.blocked_reason.startswith("当前无法完成")
          and "缺少的输入为source_b" in built.report.blocked_reason
          and "原因为missing_asset" in built.report.blocked_reason
          and "已完成的部分为无" in built.report.blocked_reason,
          f"报告阻塞原因采用原文 C 模板：{built.report.blocked_reason}")
    check("source_b" in " ".join(built.report.unresolved_questions),
          "报告未完成项包含缺失槽位")
    check(bool(built.report.next_action), "报告给出继续工作所需条件")

    # 旧清单列表格式：不读取、不覆盖，明确报错。
    legacy = _session("ses_legacy_manifest", task="legacy")
    from vsagent.core.agent.execution.workspace import workspace_path_for

    root = workspace_path_for(legacy)
    assert root is not None
    root.mkdir(parents=True, exist_ok=True)
    legacy_file = root / "inputs.json"
    original = json.dumps(["/old/host/source.csv"], ensure_ascii=False)
    legacy_file.write_text(original, encoding="utf-8")
    ledger.add("artifact", path=_file(files / "legacy.csv", "L\n"), summary="Legacy",
               link_current_receptor=False)
    legacy.input_refs = {"item": "artifact#2"}
    legacy.input_specs = {"item": {"assets": ["source"], "required": True}}
    try:
        materialize_inputs(legacy, ledger=ledger)
    except ToolError as error:
        text = str(error)
    else:
        raise AssertionError("旧版清单应当明确报错")
    check("旧版 inputs.json" in text and "保持未动" in text, f"旧清单不可读有明确说明：{text}")
    check(legacy_file.read_text(encoding="utf-8") == original, "旧清单原件保持未动")
    ws = workspace_for(legacy)
    check("旧输入清单不可读" in ws.env_text(), "旧清单会话的资源视图明确说明不可读")
    check(str(root / "inputs") not in ws.env_text(), "旧记录说明不暴露宿主路径")

    # 当前格式序列化：槽位纯句柄与结构化元数据分开往返。
    source = _file(files / "round.csv", "R\n")
    ledger.add("artifact", path=source, summary="Round", link_current_receptor=False)
    current = _session("ses_roundtrip", task="roundtrip")
    current.input_refs = {"table": "artifact#3"}
    current.input_specs = {"table": {
        "description": "合成表", "assets": ["source"], "required": True, "source": "delegation",
    }}
    restored = Session.from_dict(current.to_dict())
    check(restored.input_refs == {"table": "artifact#3"}, "当前输入引用往返保持纯句柄映射")
    check(restored.input_specs == current.input_specs, "当前结构化输入元数据往返一致")
    from vsagent.core.agent.roles.contracts import AgentTask

    task = AgentTask(task_id="t-round", role="pocket", objective="核对", input_refs=current.input_refs,
                     input_specs=current.input_specs)
    check(AgentTask.from_dict(task.to_dict()).input_specs == current.input_specs,
          "任务契约往返保留结构化输入元数据")


async def check_multi_asset_and_load_copy_failure() -> None:
    """一个引用多个受控资源；登记成功但复制失败同时报告两个状态。"""
    from vsagent.core.agent.domain.structure import LoadStructureTool
    import vsagent.core.agent.execution.workspace as workspace_module

    files = WORK / "multi"
    folder = files / "prepared"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "receptor.pdb").write_text("PDB-BYTES\n", encoding="utf-8")
    (folder / "params.json").write_text('{"box": 1}\n', encoding="utf-8")
    ledger = SessionLedger(session_id="", snapshot_path=files / "ledger.json")
    entry = ledger.add(
        "receptor", path=folder, summary="多资源目录",
        meta={"assets": {"pdb": "receptor.pdb", "params": "params.json"}},
        link_current_receptor=False,
    )
    session = _session("ses_multi", task="multi")
    session.input_refs = {"prepared": str(entry.handle)}
    session.input_specs = {"prepared": {
        "description": "准备后的受体目录", "assets": ["pdb", "params"], "required": True,
    }}
    ws = workspace_for(session, ledger=ledger)
    rows = [row for row in ws.manifest()["inputs"] if row["slot"] == "prepared"]
    check(len(rows) == 2 and {(row["asset"], row["state"]) for row in rows}
          == {("pdb", "ready"), ("params", "ready")},
          "一个引用按资源名映射多个可读文件")
    check(len({row["path"] for row in rows}) == 2, "多个资源使用不同稳定路径")
    check(any((ws.work / row["path"]).read_text(encoding="utf-8") == "PDB-BYTES\n" for row in rows),
          "多资源路径之一读到指定字节")

    pdb = _file(
        files / "copyfail.pdb",
        "HEADER    SYNTHETIC\n"
        "ATOM      1  CA  ALA A   1       0.000   0.000   0.000  1.00  0.00           C\n"
        "END\n",
    )
    store = files / "structures"
    original_dir = structure_module.structure_dir
    original_limit = workspace_module.INPUT_LIMIT_BYTES
    structure_module.structure_dir = lambda: store
    workspace_module.INPUT_LIMIT_BYTES = 1
    try:
        result = await LoadStructureTool().execute(
            {"source": "file", "path": str(pdb)}, context=ledger, session=session
        )
        check(not result.failed and result.meta.get("registered") is True
              and result.meta.get("prepared") is False,
              "登记成功但复制失败时同时报告注册与准备两个状态")
        check(result.meta.get("input_state") == "oversize"
              and "已登记" in result.output and "输入文件未准备" in result.output,
              "复制失败原因与登记状态都写回结果")
        check(len([item for item in ledger.entries() if item.handle.kind == "receptor"]) == 2,
              "登记成功不因复制失败重复创建对象")
        before = len(ledger.entries())
        again = await LoadStructureTool().execute(
            {"source": "file", "path": str(pdb)}, context=ledger, session=session
        )
        check(again.meta.get("ref") == result.meta.get("ref")
              and len(ledger.entries()) == before,
              "重复提交不重复创建对象")
    finally:
        structure_module.structure_dir = original_dir
        workspace_module.INPUT_LIMIT_BYTES = original_limit


async def main() -> None:
    await check_v01_v02_r02_and_workspace_mixed()
    await check_r01_success_chain_and_readable()
    await check_v12_r03_missing_stops_before_model()
    await check_r04_partial_and_optional()
    await check_r05_recovery_and_condition_change()
    check_v02_revision_and_late_publish()
    await check_t14_dynamic_load_and_registry_no_mount()
    check_mixed_same_name_and_inplace_update()
    check_oversize_partial_failure()
    await check_revocation_invalidates_cache_and_grant()
    check_report_block_template_and_legacy_manifest()
    await check_blocked_reuse_requires_condition_change()
    await check_multi_asset_and_load_copy_failure()
    check_prompt_sources_and_templates()


if __name__ == "__main__":
    reports_module.report_root = lambda: WORK / "reports"
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"- {label}")

