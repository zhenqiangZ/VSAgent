"""RT5-S01 独立契约测试：C1 混合输入、分层运行状态与任务级 Bash 授权。

仅使用临时目录、合成数据与隔离测试替身；不读取真实会话、不自动批准真实请求、
不发起付费调用。所有隔离验证均经过真实子进程挂载探测。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-s01-test-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
os.environ.pop("VSA_RUNTIME_MANIFEST", None)
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import input_contract  # noqa: E402
from vsagent.core.agent.execution import scientific_runtime as rt  # noqa: E402
from vsagent.core.agent.execution import task_grant  # noqa: E402
from vsagent.core.agent.execution import sandbox as sandbox_module  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.pocket_scope import scope_for  # noqa: E402
from vsagent.core.agent.execution.sandbox import SandboxCapabilities  # noqa: E402
from vsagent.core.agent.execution.workspace import (  # noqa: E402
    TaskWorkspace, workspace_for, workspace_path_for,
)
from vsagent.core.agent.permission import PermissionPolicy, Verdict  # noqa: E402
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.tools import BashTool, ToolRegistry  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402

CHECKS: list[str] = []
MANIFEST_SCHEMA = "rt5-synthetic-report-dir/1"


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def _file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _report_dir(base: Path, name: str = "report_dir", *, entry: bool = True,
                unlisted: bool = True) -> Path:
    folder = base / name
    folder.mkdir(parents=True, exist_ok=True)
    _file(folder / "appendix.csv", "k,v\nx,1\n")
    if entry:
        _file(folder / "report.md", "# 合成报告\n入口正文\n")
    if unlisted:
        _file(folder / "unlisted_notes.txt", "UNLISTED-MEMBER-SECRET\n")
    _file(folder / "report_manifest.json", json.dumps({
        "schema": MANIFEST_SCHEMA,
        "entrypoint": "report.md",
        "members": ["appendix.csv", "report.md"],
        "purpose": "prior_review",
        "access": "read_only",
        "version": "synthetic-v1",
        "readonly": True,
        "synthetic": True,
    }, ensure_ascii=False))
    return folder


def _session(name: str, specs: dict[str, tuple[str, bool]]) -> Session:
    session = Session(
        id=name, depth=1, task_id=f"task-{name}", task_attempt=1,
        agent_role="pocket", workspace_mode="task",
    )
    session.task_state.goal = "验证合成混合输入与任务授权"
    session.input_refs = {slot: handle for slot, (handle, _required) in specs.items()}
    session.input_specs = {
        slot: {"description": slot, "assets": ["source"], "required": required}
        for slot, (_handle, required) in specs.items()
    }
    return session


def _mixed_case(name: str = "mixed") -> tuple[Session, SessionLedger, dict[str, Path], TaskWorkspace]:
    base = WORK / name
    plain = _file(base / "plain_input.txt", "PLAIN-INPUT-0001\n")
    report = _report_dir(base, "report_dir")
    _file(base / "unlisted_sibling.txt", "UNLISTED-SIBLING-SECRET\n")
    control = _file(base / "single_file_control.txt", "SINGLE-FILE-CONTROL\n")
    ledger = SessionLedger(session_id="", snapshot_path=base / "ledger.json")
    e1 = ledger.add("artifact", path=plain, summary="普通文件", link_current_receptor=False)
    e2 = ledger.add("artifact", path=report, summary="报告目录", link_current_receptor=False)
    session = _session(name, {
        "plain": (str(e1.handle), True),
        "report": (str(e2.handle), True),
    })
    ws = workspace_for(session, ledger=ledger)
    assert ws is not None
    return session, ledger, {"plain": plain, "report": report, "control": control}, ws


def check_c1_contract_values() -> None:
    """C1 字段、排序、越界、符号链接与异常类型。"""
    declared = {
        "ref": "artifact#2", "kind": "report_dir", "purpose": "prior_review",
        "access": "read_only", "members": ["report.md", "appendix.csv"],
        "entrypoint": "report.md", "version": "v1", "readonly": True,
        "state": "ready", "reason": "", "impact": "",
    }
    obj = input_contract.InputObject.from_dict(declared)
    check(obj.members == ("appendix.csv", "report.md"), "C1 members 按字典序规范化")
    check(set(obj.as_dict()) == set(input_contract.INPUT_FIELDS), "C1 对象字段集合精确")
    rejected = 0
    for raw in ("../escape", "/absolute", "a//b", "a/./b", "a\\b", "bad\nname", "a/"):
        try:
            input_contract.normalize_member(raw)
        except ValueError:
            rejected += 1
    check(rejected == 7, "C1 拒绝越界、绝对、空段、反斜杠和控制字符路径")

    base = WORK / "faults"
    link_source = _file(base / "target.txt", "TARGET\n")
    link = base / "link.txt"
    link.symlink_to(link_source)
    inspected = input_contract.inspect_source(link, limit_bytes=1024 * 1024)
    check(inspected.state == input_contract.STATE_DENIED
          and inspected.reason in {"symlink_or_escape", "symlink_rejected"},
          f"C1 拒绝符号链接：{inspected.state}/{inspected.reason}")
    fifo = base / "pipe"
    if not fifo.exists():
        os.mkfifo(fifo)
    special = input_contract.inspect_source(fifo, limit_bytes=1024 * 1024)
    check(special.state == input_contract.STATE_UNSUPPORTED
          and special.reason == "special_file", "C1 拒绝特殊文件")
    bad_report = base / "bad_report"
    bad_report.mkdir(parents=True, exist_ok=True)
    _file(bad_report / "report.md", "R\n")
    _file(bad_report / "report_manifest.json", json.dumps({
        "schema": MANIFEST_SCHEMA, "entrypoint": "../evil.md",
        "members": ["report.md"], "access": "read_only",
    }))
    bad = input_contract.inspect_source(bad_report, limit_bytes=1024 * 1024)
    check(bad.state == input_contract.STATE_DENIED
          and bad.reason == "entrypoint_out_of_bounds",
          f"C1 报告入口越界拒绝：{bad.state}/{bad.reason}")


async def check_mixed_input_mount_and_grant() -> None:
    """RT5-S01-1：普通文件 + 报告目录混合输入真实挂载与任务授权恢复。"""
    session, ledger, sources, ws = _mixed_case("mixed")
    rows = {row["slot"]: row for row in ws.manifest()["inputs"]}
    check(set(rows) == {"plain", "report"}, "混合输入清单包含两个槽位")
    report_row = rows["report"]
    report_obj = input_contract.InputObject.from_dict(report_row["object"])
    check(report_obj.kind == input_contract.KIND_REPORT_DIR, "报告目录被分类为 report_dir")
    check(report_obj.members == ("appendix.csv", "report.md"),
          "报告目录只登记获准成员且排序")
    check(report_obj.entrypoint == "report.md", "报告入口来自声明清单")
    check("unlisted_notes.txt" not in report_obj.members,
          "未授权目录内成员不进入 C1 members")
    check(report_obj.state == input_contract.STATE_READY and report_obj.readonly,
          "C1 报告对象在准备后标记 ready/readonly")
    check(len(report_obj.version) == 64, "目录版本为规范成员内容版本摘要")

    copied_report = ws.work / report_row["path"]
    check(copied_report.is_dir(), "报告目录副本真实落盘为目录")
    check(not (copied_report / "unlisted_notes.txt").exists(),
          "未授权目录内同级文件不随目录复制")
    plain_copied = ws.work / rows["plain"]["path"]
    check(plain_copied.read_text(encoding="utf-8") == "PLAIN-INPUT-0001\n",
          "普通文件副本逐字节正确")
    check(str(sources["plain"]) not in json.dumps(ws.manifest(), ensure_ascii=False),
          "清单不写宿主源路径")

    original_read_bytes = Path.read_bytes
    dir_reads: list[str] = []

    def traced(self: Path) -> bytes:
        if self.is_dir():
            dir_reads.append(str(self))
        return original_read_bytes(self)

    Path.read_bytes = traced
    try:
        signature, bindings = rt._input_signature(ws)
        state = rt.runtime_state(ws)
    finally:
        Path.read_bytes = original_read_bytes
    check(not dir_reads, "运行签名与隔离验证从不对目录调用 Path.read_bytes")
    check(len(bindings) == 2 and len(signature) == 2,
          "C1 签名由工作区唯一输入绑定产生")
    check(state.code == rt.OK, f"混合输入运行状态正常：{state.code}/{state.reason}")
    check(state.interpreter_ready and state.environment_ok,
          "混合输入下解释器与环境仍可用")
    layers = state.layers()
    check(set(layers) == {
        "interpreter_state", "dependency_state", "sandbox_state",
        "input_states", "workspace_state", "execution_capabilities",
    }, "运行状态分层字段完整")
    check(layers["interpreter_state"].get("ready") is True,
          "解释器层独立为 ready")
    check(layers["sandbox_state"].get("mount_verified") is True
          and layers["sandbox_state"].get("inputs_readable") is True
          and layers["sandbox_state"].get("inputs_readonly") is True,
          "隔离层经真实挂载探测验证可读只读")
    check(layers["workspace_state"].get("ready") is True,
          "工作区层独立为 ready")
    check(layers["execution_capabilities"]["bash_task_grant"]["supported"] is True,
          "分层能力推导 Bash 任务授权支持")
    check(all(row.get("state") == "ready" for row in layers["input_states"].values()),
          "全部输入对象状态为 ready")
    check(str(ROOT / "vsagent") not in json.dumps(state.public_dict(), ensure_ascii=False)
          and str(WORK) not in rt.dynamic_environment_lines(state, "无"),
          "对外运行快照与动态环境段不泄露宿主源码/工作路径")

    request = task_grant.request_for(session, "bash", {"command": "echo probe"})
    check(task_grant._supported(session, "bash") and request is not None,
          "混合输入恢复任务级 Bash 授权请求")
    check(request is not None and request["verified_capabilities"].get("runtime_verified") is True,
          "授权请求携带实测运行能力")

    command = (
        f"cat {rows['plain']['path']} && "
        f"cat {report_row['path']}/report.md && "
        f"cat {report_row['path']}/appendix.csv && "
        f"test ! -e {report_row['path']}/unlisted_notes.txt && echo NO_UNLISTED && "
        f"test ! -e ../unlisted_sibling.txt && echo NO_SIBLING; "
        f"printf x >> {report_row['path']}/report.md; echo write_rc=$?"
    )
    run = await BashTool(cwd=ROOT, timeout=15).execute({"command": command}, session=session)
    check(not run.failed and run.meta.get("isolated") is True,
          f"混合挂载在真实隔离子进程中可执行：{run.output[:200]}")
    check("PLAIN-INPUT-0001" in run.output and "# 合成报告" in run.output
          and "k,v" in run.output, "隔离子进程读取普通文件与报告目录获准成员")
    check("NO_UNLISTED" in run.output and "NO_SIBLING" in run.output,
          "隔离子进程看不到未授权成员和同级文件")
    check("write_rc=0" not in run.output, "隔离子进程无法写入只读输入")

    scope = scope_for(session, ROOT, ledger=ledger)
    check(not (copied_report / "unlisted_notes.txt").exists()
          and str(sources["report"].parent / "unlisted_sibling.txt") not in json.dumps(
              ws.manifest(), ensure_ascii=False),
          "未授权成员不被复制也不进入清单")
    check(scope.permitted("read", {"path": str(copied_report / "report.md")})[0],
          "获准入口成员在读取范围")

    control_ledger = SessionLedger(session_id="", snapshot_path=WORK / "control-ledger.json")
    entry = control_ledger.add(
        "artifact", path=sources["control"], summary="单文件对照",
        link_current_receptor=False,
    )
    control = Session(id="control", depth=1, task_id="task-control", task_attempt=1,
                      agent_role="pocket", workspace_mode="task")
    control.task_state.goal = "单文件对照"
    control.input_refs = {"only": str(entry.handle)}
    control.input_specs = {"only": {"description": "only", "assets": ["source"], "required": True}}
    control_ws = workspace_for(control, ledger=control_ledger)
    control_state = rt.runtime_state(control_ws)
    check(control_state.code == rt.OK
          and task_grant._supported(control, "bash") is True,
          "单文件对照组同样通过并可有 Bash 任务授权")


def check_fault_classification_and_optional_removal() -> None:
    """RT5-S01-2：缺入口、成员变更、越界对象和可选输入移除。"""
    base = WORK / "report-faults"
    missing_entry = _report_dir(base, "missing_entry", entry=False, unlisted=False)
    good = _file(base / "good.txt", "GOOD-REMAINS\n")
    ledger = SessionLedger(session_id="", snapshot_path=base / "ledger.json")
    e_missing = ledger.add("artifact", path=missing_entry, summary="缺入口", link_current_receptor=False)
    e_good = ledger.add("artifact", path=good, summary="其他输入", link_current_receptor=False)
    session = _session("fault-required", {
        "report": (str(e_missing.handle), True),
        "good": (str(e_good.handle), True),
    })
    ws = workspace_for(session, ledger=ledger)
    row = next(r for r in ws.manifest()["inputs"] if r["slot"] == "report")
    good_row = next(r for r in ws.manifest()["inputs"] if r["slot"] == "good")
    report_ref = row["ref"]
    good_ref = good_row["ref"]
    obj = input_contract.InputObject.from_dict(row["object"])
    check(row["state"] == "missing_asset" and row["path"] is None,
          "缺报告入口不发布可读路径")
    check(obj.state == input_contract.STATE_MISSING
          and obj.reason == "report_entrypoint_missing",
          f"缺入口给出对象级原因：{obj.state}/{obj.reason}")
    state = rt.runtime_state(ws)
    check(state.code == rt.INPUT_UNREADABLE, "必需输入缺失使运行状态标 input_unreadable")
    check(state.interpreter_ready is True and state.interpreter_state.get("ready") is True,
          "输入失效不把解释器层置为不可用")
    check(state.input_states.get(report_ref, {}).get("state") != "ready"
          and state.input_states.get(good_ref, {}).get("state") == "ready",
          "输入状态逐对象表达，其他输入仍 ready")
    check(not task_grant._supported(session, "bash"),
          "必需输入缺失时不提供 Bash 任务授权")
    check("Python 不可用" not in rt.capability_text(state),
          "输入异常不被概括为 Python 不可用")

    optional = _session("fault-optional", {
        "report": (str(e_missing.handle), False),
        "good": (str(e_good.handle), True),
    })
    optional_ws = workspace_for(optional, ledger=ledger)
    optional_rows = {r["slot"]: r for r in optional_ws.manifest()["inputs"]}
    check(optional_rows["report"]["path"] is None and optional_rows["good"]["state"] == "ready",
          "可选报告缺失时仅移除该对象并保留 good 输入")
    optional_state = rt.runtime_state(optional_ws)
    check(optional_state.code == rt.OK
          and optional_state.execution_capabilities["bash_task_grant"]["supported"] is True,
          "仅可选输入缺失时剩余输入隔离验证通过并保留 Bash 授权")
    optional_report_ref = optional_rows["report"]["ref"]
    optional_good_ref = optional_rows["good"]["ref"]
    check(optional_state.input_states[optional_report_ref]["state"] == "missing"
          and optional_state.input_states[optional_good_ref]["state"] == "ready",
          "可选失效对象在 input_states 中明确标记 missing")
    check(task_grant._supported(optional, "bash") is True,
          "可选输入失效不阻塞剩余范围的任务授权")

    mixed_session, _ledger2, _sources2, mixed_ws = _mixed_case("member-change")
    report_row = next(r for r in mixed_ws.manifest()["inputs"] if r["slot"] == "report")
    copied = mixed_ws.work / report_row["path"]
    _file(copied / "report.md", "TAMPERED-REPORT\n")
    changed_state = rt.runtime_state(mixed_ws)
    check(changed_state.code == rt.INPUT_UNREADABLE,
          f"报告成员内容变更后运行状态拒绝：{changed_state.code}")
    changed_input = changed_state.input_states[report_row["ref"]]
    check(changed_input["state"] == "changed"
          and "version" in str(changed_input.get("reason") or ""),
          f"成员变更给出对象级版本原因：{changed_input}")
    check(not copied.exists(), "失效报告副本被移出有效挂载")
    check(not task_grant._supported(mixed_session, "bash"),
          "必需报告变更后不提供 Bash 任务授权")

    extra_session, _ledger3, _sources3, extra_ws = _mixed_case("extra-member")
    extra_row = next(r for r in extra_ws.manifest()["inputs"] if r["slot"] == "report")
    extra_copied = extra_ws.work / extra_row["path"]
    _file(extra_copied / "extra.txt", "EXTRA\n")
    extra_state = rt.runtime_state(extra_ws)
    check(extra_state.code == rt.INPUT_UNREADABLE
          and extra_state.input_states[extra_row["ref"]]["reason"] == "member_mismatch",
          "新增未登记成员被拒绝为 member_mismatch")
    check(not extra_copied.exists() and not task_grant._supported(extra_session, "bash"),
          "成员集合变化后移除副本且无任务授权")

    mismatch = _report_dir(base, "mismatch", unlisted=False)
    bad_inspect = input_contract.inspect_source(
        mismatch,
        declaration={"entrypoint": "report.md", "members": ["report.md"]},
        limit_bytes=1024 * 1024,
    )
    check(bad_inspect.state == input_contract.STATE_DENIED
          and bad_inspect.reason == "report_declaration_mismatch",
          "登记声明与目录清单冲突时拒绝")


def check_layers_and_backend_failures() -> None:
    """RT5-S01-2/4：后端不可用、只读破坏与分层状态表。"""
    session, _ledger, _sources, ws = _mixed_case("backend")
    original_probe = sandbox_module.probe
    sandbox_module.probe = lambda: SandboxCapabilities(reason="测试：沙箱后端不可用")
    rt.clear_cache()
    try:
        state = rt.runtime_state(ws)
        check(state.code == rt.SANDBOX_UNAVAILABLE,
              f"后端不可用返回 sandbox_unavailable：{state.code}")
        check(state.sandbox_state.get("ready") is False,
              "后端不可用时 sandbox_state 明确不可用")
        check("隔离后端不可用" in state.interpreter_state.get("reason", ""),
              "解释器层原因说明是后端不可用而非解释器损坏")
        check(state.execution_capabilities["bash_task_grant"]["supported"] is False,
              "后端不可用时 Bash 任务授权不受支持")
        check(len(state.input_states) == 2,
              "后端不可用时仍保留各输入对象分层状态")
        check(task_grant.request_for(session, "bash", {"command": "echo no"}) is None,
              "后端不可用时 request_for 不提供任务授权")
    finally:
        sandbox_module.probe = original_probe
        rt.clear_cache()

    mixed_session, _ledger2, _sources2, mixed_ws = _mixed_case("readonly")
    original_run = rt._run_mount_probe

    def broken_probe(workspace: Any, manifest: Any, caps: Any, mount_items: list[dict[str, Any]]):
        parsed, parse_error, stderr = original_run(workspace, manifest, caps, mount_items)
        if parsed:
            for row in (parsed.get("inputs") or {}).values():
                if isinstance(row, dict):
                    row.update(readonly=False, state="denied", error="readonly_broken", ok=False)
        return parsed, parse_error, stderr

    rt._run_mount_probe = broken_probe
    rt.clear_cache()
    try:
        broken = rt.runtime_state(mixed_ws)
        check(broken.sandbox_state.get("readonly_check_failed") is True
              and broken.sandbox_state.get("inputs_readonly") is False,
              "隔离只读性破坏被记录且不宣称 inputs_readonly=true")
        check(broken.sandbox_state.get("ready") is False
              and broken.capabilities.get("directory") is False,
              "只读性破坏关闭沙箱就绪与目录隔离能力")
        check(all(row["state"] == "denied" and row["reason"] == "readonly_broken"
                  for row in broken.input_states.values()),
              "只读性破坏对象级状态为 denied/readonly_broken")
        check(task_grant.request_for(mixed_session, "bash", {"command": "echo no"}) is None,
              "只读性破坏时无任务授权")
    finally:
        rt._run_mount_probe = original_run
        rt.clear_cache()


async def _execute_choice(loop: AgentLoop, session: Session, command: str, choice: str) -> Part:
    message = session.add_message(Message(role="assistant", session_id=session.id))
    part = Part(type=PartType.TOOL, tool_name="bash", tool_input={"command": command})
    message.add_part(part)
    running = asyncio.create_task(loop._execute_tool_once(session, message, part))
    if choice != "auto":
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and part.tool_status is not ToolStatus.AWAITING:
            await asyncio.sleep(0.01)
        if part.tool_status is not ToolStatus.AWAITING:
            raise AssertionError(f"未进入待确认：{part.tool_status}/{part.tool_output}")
        if choice == "task":
            assert loop.resolve_permission(part.id, Verdict.ALLOW, task=True)
        elif choice == "once":
            assert loop.resolve_permission(part.id, Verdict.ALLOW)
        elif choice == "deny":
            assert loop.resolve_permission(part.id, Verdict.DENY)
    await asyncio.wait_for(running, timeout=20)
    return part


def _build_loop(bus: EventBus, ledger: SessionLedger) -> AgentLoop:
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    tools = ToolRegistry()
    tools.register(BashTool(cwd=ROOT, timeout=10))
    return AgentLoop(
        bus, OpenAICompatProvider(config), tools, config,
        workspace_root=ROOT, policy=PermissionPolicy(workspace_root=ROOT),
        ledger=ledger,
    )


async def check_permission_choices_and_lifecycle() -> None:
    """RT5-S01-3/4：本次/任务/拒绝、撤权、范围变化、重试、结束清除。"""
    session, ledger, _sources, _ws = _mixed_case("permission")
    bus = EventBus()
    events: list[dict[str, Any]] = []
    bus.subscribe("permission.ask", lambda data: events.append({"event": "ask", **dict(data)}))
    bus.subscribe("permission.ask", lambda data: bus.publish("permission.displayed", data))
    bus.subscribe("permission.displayed", lambda data: events.append({"event": "displayed", **dict(data)}))
    loop = _build_loop(bus, ledger)

    first = await _execute_choice(loop, session, "echo t1 >> grant-trace.txt", "task")
    check(first.tool_status is ToolStatus.COMPLETED, "任务授权首次执行完成")
    for index in (2, 3):
        part = await _execute_choice(loop, session, f"echo t{index} >> grant-trace.txt", "auto")
        check(part.tool_status is ToolStatus.COMPLETED, f"任务授权第 {index} 次复用完成")
    asks = [e for e in events if e["event"] == "ask"]
    displayed = [e for e in events if e["event"] == "displayed"]
    check(len(asks) == 1 and len(displayed) == 1,
          f"任务授权三次执行仅 ask/displayed 各一次：{len(asks)}/{len(displayed)}")
    check(loop.permission_metrics["grant_created"] == 1
          and loop.permission_metrics["grant_reused"] == 2
          and loop.permission_metrics["executed"] == 3,
          f"任务授权计数正确：{loop.permission_metrics}")
    expected_trace = json.loads((
        ROOT / "tests/fixtures/rt5_parallel/05_permission_stubs"
        / "permission_trace_expected.json"
    ).read_text(encoding="utf-8"))["scenarios"]["task_grant_same_scope"]
    check(len(asks) == expected_trace["asks"]
          and len(displayed) == expected_trace["displayed"]
          and loop.permission_metrics["grant_created"] == expected_trace["grants_created"]
          and loop.permission_metrics["grant_created"] + loop.permission_metrics["grant_reused"]
          == expected_trace["grant_hits"],
          "任务授权轨迹与夹具 05 同范围语义一致")
    grant = next(iter(loop._task_grants.values()))
    check(task_grant.allows(grant, session, "bash", {"command": "echo t3 >> grant-trace.txt"})[0],
          "同范围任务授权可复核命中")
    check("grant_id" not in json.dumps(session.to_dict(), ensure_ascii=False)
          and "task_grants" not in json.dumps(session.to_dict(), ensure_ascii=False),
          "任务授权不序列化进会话")

    loop.revoke_task_grants("test-reset")
    def ask_count() -> int:
        return sum(1 for e in events if e["event"] == "ask")

    once_before = ask_count()
    once = await _execute_choice(loop, session, "echo once >> once-trace.txt", "once")
    check(once.tool_status is ToolStatus.COMPLETED, "本次批准执行成功")
    once_grant_count = len(loop._task_grants)
    again = await _execute_choice(loop, session, "echo once2 >> once-trace.txt", "once")
    check(again.tool_status is ToolStatus.COMPLETED
          and ask_count() == once_before + 2
          and len(loop._task_grants) == once_grant_count,
          f"单次批准不覆盖后续请求，下一次再次询问：asks={ask_count()}/{once_before + 2}")
    check(any(e.get("choice") == "once" for e in loop.permission_audit),
          "审批审计记录本次选择")

    deny_before = ask_count()
    grants_before = len(loop._task_grants)
    deny = await _execute_choice(loop, session, "echo deny >> deny-trace.txt", "deny")
    check(deny.tool_status is not ToolStatus.COMPLETED
          and ask_count() == deny_before + 1
          and len(loop._task_grants) == grants_before,
          "拒绝不执行且不创建授权")
    check(any(e.get("choice") == "deny" for e in loop.permission_audit),
          "审批审计记录拒绝选择")

    start_scope = await _execute_choice(loop, session, "echo s1 >> scope-trace.txt", "task")
    check(start_scope.tool_status is ToolStatus.COMPLETED, "建立范围变化前任务授权")
    old_grant = next(iter(loop._task_grants.values()))
    new_source = _file(WORK / "permission" / "new_input.txt", "NEW-INPUT\n")
    entry = ledger.add("artifact", path=new_source, summary="新增输入", link_current_receptor=False)
    session.input_refs["added"] = str(entry.handle)
    session.input_specs["added"] = {"description": "added", "assets": ["source"], "required": True}
    workspace_for(session, ledger=ledger)
    loop._sync_task_inputs(session)
    ok_old, reason_old = task_grant.allows(
        old_grant, session, "bash", {"command": "echo s1 >> scope-trace.txt"}
    )
    check(not ok_old and "范围" in reason_old,
          f"新增输入后旧授权范围失效：{reason_old}")
    changed_part = await _execute_choice(loop, session, "echo s2 >> scope-trace.txt", "task")
    check(changed_part.tool_status is ToolStatus.COMPLETED,
          "新增输入后重新确认可继续执行")
    active = list(loop._task_grants.values())
    check(bool(active), "范围变化后存在新的任务授权")
    loop.revoke_task_grants("test-revoked")
    check(not loop._task_grants, "撤权后任务授权被清空")
    check(not loop._grant_still_current(session, "bash", {"command": "echo s2 >> scope-trace.txt"}),
          "撤权后旧授权不再命中")

    base_key = task_grant.key(session, "bash")
    old_attempt = session.task_attempt
    session.task_attempt = old_attempt + 1
    if active:
        ok_retry, reason_retry = task_grant.allows(
            active[0], session, "bash", {"command": "echo s2 >> scope-trace.txt"}
        )
        check(not ok_retry and "尝试" in reason_retry,
              f"重试后旧授权失效：{reason_retry}")
    check(task_grant.key(session, "bash") != base_key, "重试尝试号进入授权键")
    session.task_attempt = old_attempt

    session2, ledger2, _sources2, _ws2 = _mixed_case("permission-backend")
    request = task_grant.request_for(session2, "bash", {"command": "echo ok"})
    check(request is not None, "后端正常时建立授权请求")
    grant2 = task_grant.create(request or {})
    check(task_grant.allows(grant2, session2, "bash", {"command": "echo ok"})[0],
          "后端正常时授权复核通过")
    original_probe = sandbox_module.probe
    sandbox_module.probe = lambda: SandboxCapabilities(reason="测试：后端失效")
    rt.clear_cache()
    try:
        ok_backend, reason_backend = task_grant.allows(
            grant2, session2, "bash", {"command": "echo ok"}
        )
        check(not ok_backend and ("后端" in reason_backend or "隔离" in reason_backend),
              f"后端失效后授权不复用：{reason_backend}")
        check(task_grant.request_for(session2, "bash", {"command": "echo ok"}) is None,
              "后端失效后不再请求任务授权")
    finally:
        sandbox_module.probe = original_probe
        rt.clear_cache()

    end_request = task_grant.request_for(session, "bash", {"command": "echo end"})
    check(end_request is not None, "结束前仍可建立任务授权请求")
    loop._task_grants[task_grant.key(session, "bash")] = task_grant.create(end_request or {})
    loop.remove_task_grants("task-ended")
    check(not loop._task_grants and loop._task_terminated,
          "任务结束后授权清空并标记终止")
    check(loop._task_grant_request(session, "bash", {"command": "echo end"}) is None,
          "任务结束后不再产生任务授权请求")


def check_p00_fixtures() -> None:
    """消费 P00 冻结夹具：混合输入声明与成员变更故障。"""
    fixtures = ROOT / "tests" / "fixtures" / "rt5_parallel"
    declaration = json.loads(
        (fixtures / "01_mixed_input" / "input_declaration.json").read_text(encoding="utf-8")
    )
    check(declaration["contract_version"] == input_contract.CONTRACT_VERSION,
          "实现使用 P00 冻结契约版本")
    declared_report = next(
        item for item in declaration["inputs"] if item["kind"] == "report_dir"
    )
    ledger = SessionLedger(session_id="", snapshot_path=WORK / "fixture-ledger.json")
    plain = ledger.add(
        "artifact", path=fixtures / "01_mixed_input" / "plain_input.txt",
        summary="夹具普通文件", link_current_receptor=False,
    )
    report = ledger.add(
        "artifact", path=fixtures / "01_mixed_input" / "report_dir",
        summary="夹具报告目录", link_current_receptor=False,
    )
    session = _session("p00-mixed", {
        "plain": (str(plain.handle), True),
        "report": (str(report.handle), True),
    })
    ws = workspace_for(session, ledger=ledger)
    row = next(r for r in ws.manifest()["inputs"] if r["slot"] == "report")
    obj = input_contract.InputObject.from_dict(row["object"])
    check(obj.kind == declared_report["kind"]
          and list(obj.members) == declared_report["members"]
          and obj.entrypoint == declared_report["entrypoint"]
          and obj.purpose == declared_report["purpose"],
          "夹具 01 报告声明与 C1 对象一致")
    copied = ws.work / row["path"]
    check(sorted(p.name for p in copied.iterdir()) == declared_report["members"],
          "夹具 01 未授权成员不进入任务副本")
    check(rt.runtime_state(ws).code == rt.OK,
          "夹具 01 混合输入真实隔离验证通过")

    fault_dir = fixtures / "06_environment_faults"
    fault_ledger = SessionLedger(session_id="", snapshot_path=WORK / "fixture-fault.json")
    e1 = fault_ledger.add(
        "artifact", path=fault_dir / "report_dir_v1", summary="v1",
        link_current_receptor=False,
    )
    e2 = fault_ledger.add(
        "artifact", path=fault_dir / "report_dir_v2", summary="v2",
        link_current_receptor=False,
    )
    v1_session = _session("p00-v1", {"report": (str(e1.handle), True)})
    v1 = workspace_for(v1_session, ledger=fault_ledger)
    v1_row = next(r for r in v1.manifest()["inputs"] if r["slot"] == "report")
    check(v1_row["state"] == "ready" and rt.runtime_state(v1).code == rt.OK,
          "夹具 06 report_dir_v1 正常通过")
    v2_session = _session("p00-v2", {"report": (str(e2.handle), True)})
    v2 = workspace_for(v2_session, ledger=fault_ledger)
    v2_row = next(r for r in v2.manifest()["inputs"] if r["slot"] == "report")
    v2_obj = input_contract.InputObject.from_dict(v2_row["object"])
    check(v2_row["path"] is None and v2_obj.state == input_contract.STATE_MISSING
          and "appendix.csv" in v2_obj.reason,
          f"夹具 06 成员缺失给出对象级原因：{v2_obj.reason}")
    check(rt.runtime_state(v2).code == rt.INPUT_UNREADABLE,
          "夹具 06 成员缺失阻塞必需输入")


def check_legacy_manifest_rejected() -> None:
    """旧版 inputs.json 不猜测、不覆盖，运行状态明确 input_unreadable。"""
    session = Session(
        id="legacy-manifest", depth=1, task_id="legacy-task", task_attempt=1,
        agent_role="pocket", workspace_mode="task",
    )
    root = workspace_path_for(session)
    assert root is not None
    root.mkdir(parents=True, exist_ok=True)
    legacy = root / "inputs.json"
    original = '["/old/host/input.txt"]\n'
    legacy.write_text(original, encoding="utf-8")
    ws = workspace_for(session, prepare=False)
    state = rt.runtime_state(ws)
    check(state.code == rt.INPUT_UNREADABLE and "旧版" in state.reason,
          "旧版清单运行状态明确为 input_unreadable")
    check(not state.execution_capabilities["bash_task_grant"]["supported"]
          and not task_grant._supported(session, "bash"),
          "旧版清单不可读时不提供 Bash 任务授权")
    check("旧输入清单不可读" in ws.env_text() and legacy.read_text(encoding="utf-8") == original,
          "旧版清单原件保持未动且资源视图明确说明")


async def main() -> None:
    check_p00_fixtures()
    check_c1_contract_values()
    check_legacy_manifest_rejected()
    await check_mixed_input_mount_and_grant()
    check_fault_classification_and_optional_removal()
    check_layers_and_backend_failures()
    await check_permission_choices_and_lifecycle()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        rt.clear_cache()
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
