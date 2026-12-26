"""RT5-02：科学 Python 运行时、最小挂载与任务授权联调。

所有进程、会话、输入与账本都用临时目录里的合成数据；不读取历史用户记录。
本文件既记录单次批准与任务授权的差异，也验证隔离环境中的解释器、库导入、
只读输入、可写目录、命名空间与进程回收。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-02-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
os.environ.pop("VSA_RUNTIME_MANIFEST", None)
sys.path.insert(0, str(ROOT))

from vsagent.app import VSAgentApp  # noqa: E402
from vsagent.core.agent.execution import sandbox as sandbox_module  # noqa: E402
from vsagent.core.agent.execution import scientific_runtime as runtime_module  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.sandbox import SandboxCapabilities  # noqa: E402
from vsagent.core.agent.execution.workspace import workspace_for  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy, Verdict  # noqa: E402
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.roles.prompt import (  # noqa: E402
    TASK_GRANT_ACTIVE_PROMPT,
    TASK_GRANT_UNAVAILABLE_PROMPT,
)
from vsagent.core.agent.tools import BashTool, ReadTool, ToolRegistry, WriteTool  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402
from vsagent.screens.permission import PermissionAnswer, PermissionDialog  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def task_session(sid: str, *, attempt: int = 1, files: tuple[Path, ...] = ()) -> Session:
    item = Session(
        id=sid,
        depth=1,
        parent_id=f"parent-{sid}",
        task_id=f"task-{sid}",
        task_attempt=attempt,
        agent_role="pocket",
        workspace_mode="task",
    )
    item.task_state.goal = "验证隔离运行环境与任务授权"
    if files:
        message = item.add_message(Message(role="user", session_id=sid))
        for path in files:
            message.add_part(Part(type=PartType.FILE, file_path=str(path)))
    return item


def build_loop(bus: EventBus) -> AgentLoop:
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    tools = ToolRegistry()
    tools.register(WriteTool(cwd=ROOT))
    tools.register(BashTool(cwd=ROOT, timeout=20))
    return AgentLoop(
        bus,
        OpenAICompatProvider(config),
        tools,
        config,
        workspace_root=ROOT,
        policy=PermissionPolicy(workspace_root=ROOT),
    )


def new_part(session: Session, tool: str, arguments: dict[str, Any]) -> tuple[Message, Part]:
    message = session.add_message(Message(role="assistant", session_id=session.id))
    part = Part(type=PartType.TOOL, tool_name=tool, tool_input=dict(arguments))
    message.add_part(part)
    return message, part


async def wait_status(part: Part, wanted: ToolStatus, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if part.tool_status is wanted:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"等待 {wanted.value} 超时：{part.tool_status.value} / {part.tool_output[:200]}"
    )


async def execute(
    loop: AgentLoop,
    session: Session,
    tool: str,
    arguments: dict[str, Any],
    *,
    choice: str = "auto",
) -> Part:
    message, part = new_part(session, tool, arguments)
    running = asyncio.create_task(loop._execute_tool_once(session, message, part))
    if choice != "auto":
        await wait_status(part, ToolStatus.AWAITING)
        if choice == "task":
            assert loop.resolve_permission(part.id, Verdict.ALLOW, task=True)
        elif choice == "once":
            assert loop.resolve_permission(part.id, Verdict.ALLOW)
        elif choice == "deny":
            assert loop.resolve_permission(part.id, Verdict.DENY)
        else:
            raise AssertionError(choice)
    await asyncio.wait_for(running, timeout=30)
    return part


def write_manifest(base: dict[str, Any], folder: Path, **changes: Any) -> Path:
    manifest = json.loads(json.dumps(base))
    manifest.update(changes)
    path = folder / "runtime-manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def with_manifest(path: Path):
    class _Manifest:
        def __enter__(self) -> Path:
            self.before = os.environ.get(runtime_module.MANIFEST_ENV)
            os.environ[runtime_module.MANIFEST_ENV] = str(path)
            runtime_module.clear_cache()
            return path

        def __exit__(self, *_error: object) -> None:
            if self.before is None:
                os.environ.pop(runtime_module.MANIFEST_ENV, None)
            else:
                os.environ[runtime_module.MANIFEST_ENV] = self.before
            runtime_module.clear_cache()

    return _Manifest()


def default_manifest() -> dict[str, Any]:
    path = ROOT / "runtime" / "python" / "runtime-manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def parse_rt5_blocks() -> list[str]:
    source = (ROOT / "docs/autonomy/RT5-02.md").read_text(encoding="utf-8")
    return [item.strip() for item in re.findall(r"```text\n(.*?)```", source, re.S)]


async def check_v03_isolated_runtime() -> None:
    """V03：隔离 HOME，在固定沙箱路径启动极小程序，读取输入并产出可核对结果。"""
    source = WORK / "v03-input.csv"
    source.write_text("name,value\nalpha,2\nbeta,5\n", encoding="utf-8")
    source_hash = digest(source)
    session = task_session("ses_rt5_v03", files=(source,))
    scope = workspace_for(session)
    assert scope is not None
    state = runtime_module.runtime_state(scope)
    check(state.code == runtime_module.OK, f"V03 运行时自检通过：{state.code} / {state.reason}")
    check(state.interpreter == runtime_module.SANDBOX_PYTHON,
          f"V03 解释器是固定沙箱路径：{state.interpreter}")
    check(
        state.manifest is not None and state.manifest.build_id and state.manifest.manifest_sha256,
        "V03 运行时身份来自部署清单摘要",
    )
    check("numpy" in state.verified_packages and "pandas" in state.verified_packages,
          f"V03 核心库在同一沙箱导入成功：{sorted(state.verified_packages)}")

    script = scope.work / "summarize.py"
    script.write_text(
        "import csv, json, os, sys\n"
        "import numpy as np, pandas as pd\n"
        "src, dst = sys.argv[1], sys.argv[2]\n"
        "rows = list(csv.DictReader(open(src, newline='', encoding='utf-8')))\n"
        "total = int(np.sum([int(row['value']) for row in rows]))\n"
        "frame = pd.DataFrame(rows)\n"
        "payload = {'count': len(rows), 'total': total, 'prefix': sys.prefix,\n"
        "           'executable': sys.executable, 'home': os.environ.get('HOME'),\n"
        "           'cwd': os.getcwd(), 'columns': list(frame.columns)}\n"
        "open(dst, 'w', encoding='utf-8').write(json.dumps(payload, ensure_ascii=False))\n",
        encoding="utf-8",
    )
    output = scope.outputs / "summary.json"
    copied = scope.input_paths()[0]
    command = (
        f"{runtime_module.SANDBOX_PYTHON} {script.name} {copied} {output}"
    )
    result = await BashTool(cwd=ROOT, timeout=30).execute(
        {"command": command}, session=session
    )
    check(not result.failed and result.meta.get("exit_code") == 0,
          f"V03 沙箱脚本正常退出：{result.output[:300]}")
    check(
        result.meta.get("isolated") is True
        and result.meta.get("runtime", {}).get("code") == runtime_module.OK,
        f"V03 BashTool 使用已验证隔离后端：{result.meta}",
    )
    check(output.is_file(), "V03 输出在交付目录持久化")
    payload = json.loads(output.read_text(encoding="utf-8"))
    check(payload["count"] == 2 and payload["total"] == 7, f"V03 合成输入读取并计算：{payload}")
    valid_code, valid_reason = runtime_module.validate_output(
        output, expected_sha256=digest(output), expected_size=output.stat().st_size
    )
    check(valid_code == runtime_module.OK, f"V03 输出摘要核验通过：{valid_reason}")
    bad_code, bad_reason = runtime_module.validate_output(
        output, expected_sha256="0" * 64
    )
    check(bad_code == runtime_module.OUTPUT_INVALID and "摘要" in bad_reason,
          "V03 输出摘要不符返回 output_invalid")

    check(payload["prefix"] == runtime_module.SANDBOX_RUNTIME_ROOT,
          f"V03 sys.prefix 指向沙箱内运行时：{payload['prefix']}")
    check(payload["executable"] == runtime_module.SANDBOX_PYTHON,
          f"V03 sys.executable 指向固定解释器：{payload['executable']}")
    check(payload["home"] == runtime_module.SANDBOX_HOME,
          f"V03 HOME 被隔离：{payload['home']}")
    check(digest(source) == source_hash, "V03 原始输入未被改动")
    readback = await ReadTool(cwd=ROOT).execute({"path": str(output)}, session=session)
    check(not readback.failed and "total" in readback.output,
          "V03 已验证输出可在下一轮通过受控读取入口读回")
    check(
        str(ROOT / "README.md") not in payload["executable"]
        and str(ROOT) not in payload["prefix"],
        "V03 运行时身份不泄露宿主源码路径",
    )

    denied_read = await BashTool(cwd=ROOT, timeout=20).execute(
        {"command": f"cat {ROOT / 'README.md'}"}, session=session
    )
    check(denied_read.failed, "V03 任务内不能读取应用源码")

    other = task_session("ses_rt5_v03_other")
    other_scope = workspace_for(other)
    assert other_scope is not None
    (other_scope.work / "secret.txt").write_text("OTHER-TASK-SECRET\n", encoding="utf-8")
    probe = await BashTool(cwd=ROOT, timeout=20).execute(
        {
            "command": (
                "test ! -e /etc/passwd && echo no-etc; "
                f"test ! -e {ROOT / 'README.md'} && echo no-project; "
                f"test ! -e {other_scope.work / 'secret.txt'} && echo no-other; "
                f"test -x {runtime_module.SANDBOX_PYTHON} && echo python-ok; "
                "test ! -e /usr/bin/python3 && echo no-system-python; "
                "test ! -e /home/ubuntu && echo no-host-home; "
                f"test ! -e {scope.references / 'write-probe.txt'} && echo no-write-probe"
            )
        },
        session=session,
    )
    check(
        all(
            token in probe.output
            for token in (
                "no-etc", "no-project", "no-other", "python-ok",
                "no-system-python", "no-host-home", "no-write-probe",
            )
        ),
        f"V03 最小挂载与解释器路径生效：{probe.output}",
    )


def check_manifest_boundary_and_frozen() -> None:
    """部署清单只来自受信位置；冻结副本不能把主程序当解释器。"""
    session = task_session("ses_rt5_manifest")
    scope = workspace_for(session)
    assert scope is not None
    runtime_module.clear_cache()
    good = runtime_module.runtime_state(scope)
    check(good.code == runtime_module.OK, "V03 默认部署清单验证通过")
    planted = scope.root / "runtime" / "python" / "runtime-manifest.json"
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_text(json.dumps({"schema_version": 1, "python": "bin/evil"}), encoding="utf-8")
    try:
        runtime_module.clear_cache()
        still = runtime_module.runtime_state(scope)
        check(still.code == runtime_module.OK,
              "V03 任务工作区里的同名清单不能充当部署清单")
    finally:
        planted.unlink(missing_ok=True)

    frozen_dir = Path(tempfile.mkdtemp(prefix="rt5-frozen-"))
    old_frozen = getattr(sys, "frozen", False)
    old_executable = sys.executable
    try:
        fake_exe = frozen_dir / "VSAgent"
        fake_exe.write_bytes(b"#!/bin/sh\nexit 0\n")
        fake_exe.chmod(0o755)
        manifest_path = frozen_dir / "runtime" / "python" / "runtime-manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "runtime" / "python" / "runtime-manifest.json", manifest_path)
        sys.frozen = True
        sys.executable = str(fake_exe)
        runtime_module.clear_cache()
        frozen = runtime_module.runtime_state(scope)
        check(frozen.code == runtime_module.OK and frozen.interpreter == runtime_module.SANDBOX_PYTHON,
              f"V03 临时冻结副本使用外部解释器：{frozen.code} / {frozen.reason}")
        self_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self_manifest["environment_root"] = str(frozen_dir)
        self_manifest["python"] = "VSAgent"
        self_manifest["base_prefix"] = str(Path(old_executable).resolve().parent.parent)
        manifest_path.write_text(json.dumps(self_manifest, ensure_ascii=False), encoding="utf-8")
        runtime_module.clear_cache()
        self_state = runtime_module.runtime_state(scope)
        check(self_state.code == runtime_module.RUNTIME_MISSING,
              f"V03 冻结程序拒绝把自身当解释器：{self_state.code} / {self_state.reason}")
    finally:
        sys.frozen = old_frozen
        sys.executable = old_executable
        runtime_module.clear_cache()
        shutil.rmtree(frozen_dir, ignore_errors=True)


async def check_v04_and_t15_faults() -> None:
    """V04/T15：缺解释器、缺库、缺输入、沙箱不可用分别返回不同错误码。"""
    base = default_manifest()
    good_source = WORK / "v04-input.txt"
    good_source.write_text("SYNTHETIC-INPUT\n", encoding="utf-8")
    session = task_session("ses_rt5_v04", files=(good_source,))
    scope = workspace_for(session)
    assert scope is not None

    normal = runtime_module.runtime_state(scope)
    check(normal.code == runtime_module.OK and normal.environment_ok,
          f"V04 正常组环境验收通过：{normal.code}")
    check(normal.verification_status == "PASS", "V04 正常组环境验收状态为 PASS")

    missing_python = write_manifest(base, WORK / "v04-missing-python", python="bin/not-python")
    with with_manifest(missing_python):
        state = runtime_module.runtime_state(scope)
        check(state.code == runtime_module.RUNTIME_MISSING,
              f"V04 移除解释器返回 runtime_missing：{state.code} / {state.reason}")
        check(not state.interpreter_ready and not state.environment_ok,
              "V04 缺解释器时没有宣称可用")
        check(state.verified_packages == {}, "V04 缺解释器时不遗留已验证库")
        missing_run = await BashTool(cwd=ROOT, timeout=20).execute(
            {"command": f"{runtime_module.SANDBOX_PYTHON} -c 'print(1)'"},
            session=session,
        )
        check(
            missing_run.failed and missing_run.meta.get("exit_code") == 127,
            "V04 缺解释器在启动阶段失败，不回落宿主机解释器",
        )
        check(missing_run.meta.get("runtime", {}).get("code") == runtime_module.RUNTIME_MISSING,
              "V04 缺解释器的 Bash 结果保留 runtime_missing")

    missing_lib = write_manifest(
        base,
        WORK / "v04-missing-lib",
        packages=[
            {"name": "numpy", "module": "numpy", "version": base["packages"][0]["version"]},
            {
                "name": "definitely_missing_rt5",
                "module": "definitely_missing_rt5",
                "version": "9.9.9",
            },
        ],
    )
    with with_manifest(missing_lib):
        state = runtime_module.runtime_state(scope)
        check(state.code == runtime_module.LIBRARY_UNAVAILABLE,
              f"V04 缺可选库返回 library_unavailable：{state.code} / {state.reason}")
        check(
            "numpy" in state.verified_packages
            and "definitely_missing_rt5" in state.unavailable_packages,
            "V04 缺库只禁用对应库，其他库仍验证可用",
        )
        check(state.verification_status == "FAIL",
              "V04 声明库导入失败时环境验收为 FAIL")
        check(state.interpreter_ready, "V04 库失败不伪装成解释器缺失")

    version_bad = write_manifest(
        base,
        WORK / "v04-version-mismatch",
        packages=[{"name": "numpy", "module": "numpy", "version": "0.0.0"}],
    )
    with with_manifest(version_bad):
        state = runtime_module.runtime_state(scope)
        check(state.code == runtime_module.LIBRARY_UNAVAILABLE,
              f"V04 安装元数据版本不符返回 library_unavailable：{state.code}")
        check(state.unavailable_packages.get("numpy") == "version_mismatch",
              "V04 版本不符只标记受影响库")

    missing_exec = write_manifest(
        base,
        WORK / "v04-missing-exec",
        approved_executables=[
            *base["approved_executables"],
            "definitely_missing_tool_rt5",
        ],
    )
    with with_manifest(missing_exec):
        state = runtime_module.runtime_state(scope)
        check("definitely_missing_tool_rt5" in state.unavailable_executables,
              "T15 指定软件缺失明确列出")
        check("bash" in state.verified_executables, "T15 其他已批准程序仍可用")
        check(state.code in {runtime_module.RUNTIME_MISSING, runtime_module.LIBRARY_UNAVAILABLE},
              f"T15 缺失软件返回可定位错误：{state.code}")

    unreadable = WORK / "v04-unreadable.txt"
    unreadable.write_text("UNREADABLE\n", encoding="utf-8")
    bad_session = task_session("ses_rt5_v04_bad", files=(unreadable,))
    bad_scope = workspace_for(bad_session)
    assert bad_scope is not None
    copied = bad_scope.input_paths()[0]
    copied.unlink()
    runtime_module.clear_cache()
    try:
        state = runtime_module.runtime_state(bad_scope)
        check(state.code == runtime_module.INPUT_UNREADABLE,
              f"V04 移除读取授权返回 input_unreadable：{state.code} / {state.reason}")
    finally:
        runtime_module.clear_cache()

    original_probe = sandbox_module.probe
    sandbox_module.probe = lambda: SandboxCapabilities(reason="测试：沙箱后端不可用")
    runtime_module.clear_cache()
    try:
        state = runtime_module.runtime_state(scope)
        check(state.code == runtime_module.SANDBOX_UNAVAILABLE,
              f"V04 沙箱不可用返回 sandbox_unavailable：{state.code} / {state.reason}")
        check(not state.interpreter_ready and not state.environment_ok,
              "V04 无隔离后端时不宣称环境可用")
        from vsagent.core.agent.execution.task_grant import request_for

        request = request_for(session, "bash", {"command": "echo no"})
        check(request is None, "V04 无隔离后端无法获得任务级 Bash 授权")
    finally:
        sandbox_module.probe = original_probe
        runtime_module.clear_cache()


async def check_r07_task_vs_once() -> None:
    """R07：同范围三次请求，task 展示 1 次，once 展示 3 次。"""
    bus = EventBus()
    asks: list[dict[str, Any]] = []
    bus.subscribe("permission.ask", lambda data: asks.append(data))

    def show(data: dict[str, Any]) -> None:
        bus.publish("permission.displayed", data)

    bus.subscribe("permission.ask", show)
    loop = build_loop(bus)
    task_item = task_session("ses_rt5_r07_task")
    task_scope = workspace_for(task_item)
    assert task_scope is not None
    first = await execute(
        loop, task_item, "bash", {"command": "echo t1 >> trace.txt"}, choice="task"
    )
    check(first.tool_status is ToolStatus.COMPLETED, "R07 task 首次操作完成")
    for index in (2, 3):
        part = await execute(
            loop, task_item, "bash", {"command": f"echo t{index} >> trace.txt"}
        )
        check(part.tool_status is ToolStatus.COMPLETED, f"R07 task 第 {index} 次复用完成")
    check(len(asks) == 1, f"R07 task 三次请求只展示 1 次：{len(asks)}")
    check(loop.permission_metrics["displayed"] == 1, "R07 task 实际显示计数为 1")
    check(loop.permission_metrics["grant_created"] == 1, "R07 task 创建 1 次授权")
    check(loop.permission_metrics["grant_reused"] == 2, "R07 task 后续复用 2 次")
    check(loop.permission_metrics["executed"] == 3, "R07 task 实际执行 3 次")
    choices = [event for event in loop.permission_audit if event.get("kind") == "choice"]
    check([item["choice"] for item in choices] == ["task"], f"R07 task 用户选择记录：{choices}")
    created = [event for event in loop.permission_audit if event.get("kind") == "grant_created"]
    used = [event for event in loop.permission_audit if event.get("kind") == "grant_used"]
    check(len(created) == 1 and len(used) == 2, "R07 task 创建与复用事件可关联")
    check(
        created and created[0].get("grant_id")
        and all(item.get("grant_id") == created[0].get("grant_id") for item in used),
        "R07 task 复用事件串起同一 grant_id",
    )
    check(all(event.get("request_id") for event in loop.permission_audit),
          "R07 task 审批事件带 request_id")
    check(all(event.get("wait_ms", 0) >= 0 for event in loop.permission_audit),
          "R07 task 审批等待使用单调时钟毫秒")

    once_bus = EventBus()
    once_asks: list[dict[str, Any]] = []
    once_bus.subscribe("permission.ask", lambda data: once_asks.append(data))
    once_bus.subscribe(
        "permission.ask", lambda data: once_bus.publish("permission.displayed", data)
    )
    once_loop = build_loop(once_bus)
    once_item = task_session("ses_rt5_r07_once")
    for index in range(1, 4):
        part = await execute(
            once_loop,
            once_item,
            "bash",
            {"command": f"echo o{index} >> once.txt"},
            choice="once",
        )
        check(part.tool_status is ToolStatus.COMPLETED, f"R07 once 第 {index} 次完成")
    check(len(once_asks) == 3, f"R07 once 三次请求展示 3 次：{len(once_asks)}")
    check(once_loop.permission_metrics["displayed"] == 3, "R07 once 实际显示计数为 3")
    check(once_loop.permission_metrics["grant_created"] == 0, "R07 once 不创建任务授权")
    check(once_loop.permission_metrics["grant_reused"] == 0, "R07 once 不复用授权")
    check(once_loop.permission_metrics["executed"] == 3, "R07 once 实际执行 3 次")
    once_choices = [
        item["choice"] for item in once_loop.permission_audit if item.get("kind") == "choice"
    ]
    check(once_choices == ["once", "once", "once"],
          f"R07 once 每次记录 once：{once_choices}")



async def check_running_revoke() -> None:
    """执行中撤权：任务授权撤销后取消在途命令并回收进程树。"""
    bus = EventBus()
    bus.subscribe(
        "permission.ask", lambda data: bus.publish("permission.displayed", data)
    )
    loop = build_loop(bus)
    item = task_session("ses_rt5_running_revoke")
    scope = workspace_for(item)
    assert scope is not None
    message, part = new_part(
        item,
        "bash",
        {"command": "sleep 0.6; echo late > running-revoke-late.txt"},
    )
    running = asyncio.create_task(loop._execute_tool_once(item, message, part))
    await wait_status(part, ToolStatus.AWAITING)
    check(loop.resolve_permission(part.id, Verdict.ALLOW, task=True),
          "V04 执行中撤权前建立任务授权")
    await wait_status(part, ToolStatus.RUNNING, timeout=5.0)
    await asyncio.sleep(0.08)
    loop.revoke_task_grants("revoked")
    await asyncio.wait_for(running, timeout=5.0)
    check(part.tool_status is ToolStatus.FAILED and "撤销" in (part.tool_output or ""),
          f"V04 执行中撤权立即终止在途工具：{part.tool_status} / {part.tool_output}")
    await asyncio.sleep(0.7)
    check(not (scope.work / "running-revoke-late.txt").exists(),
          "V04 执行中撤权后子进程没有迟到写入")
    check(not loop._task_grants, "V04 执行中撤权后授权已清空")
    revoked = [
        event for event in loop.permission_audit if event.get("kind") == "grant_revoked"
    ]
    check(revoked and revoked[-1].get("grant_revoked_reason") == "revoked",
          "V04 撤权事件记录撤销原因")


async def wait_dialog(app: VSAgentApp, pilot: Any, timeout: float = 10.0) -> PermissionDialog:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        screen = app.screen
        if isinstance(screen, PermissionDialog) and screen.is_mounted:
            return screen
        await pilot.pause(0.05)
    raise AssertionError(f"等待权限弹窗超时，当前 {type(app.screen).__name__}")


async def run_app_task_sequence(
    *, use_click: bool, key: str = "t", expect_lines: list[str]
) -> tuple[AgentLoop, list[str]]:
    state_path = WORK / f"state-rt5-{time.time_ns()}.toml"
    app = VSAgentApp(root=ROOT, state_path=state_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        session = app.session_manager.new_session("RT5 授权联调", workspace_mode="task")
        session.depth = 1
        session.agent_role = "pocket"
        session.task_id = "task-rt5-ui"
        session.task_attempt = 1
        session.task_state.goal = "核对真实界面中的任务授权"
        loop = app.host.loop_for(session.id)
        scope = workspace_for(session)
        assert scope is not None
        for index in range(1, 4):
            message, part = new_part(
                session, "bash", {"command": f"echo ui{index} >> ui.txt"}
            )
            running = asyncio.create_task(loop._execute_tool_once(session, message, part))
            if index == 1:
                await wait_dialog(app, pilot)
                dialog = app.screen
                check(isinstance(dialog, PermissionDialog), "V08 真实 VSAgentApp 挂载权限弹窗")
                rendered = " ".join(
                    str(node.render())
                    for selector in (
                        "#permission-label",
                        "#permission-argument-text",
                    )
                    for node in dialog.query(selector)
                )
                check(
                    "命令" in rendered and "echo ui1 >> ui.txt" in rendered,
                    f"V08 任务弹窗只展示要执行的命令：{rendered}",
                )
                check(
                    not bool(dialog.query("#permission-task-scope"))
                    and not bool(dialog.query("#permission-reason")),
                    "V08 任务弹窗不展示范围与原因等额外内容",
                )
                check(bool(dialog.query("#permission-allow-task")),
                      "V08 任务弹窗展示允许当前任务")
                check(
                    bool(dialog.query("#permission-allow-once"))
                    and bool(dialog.query("#permission-deny")),
                    "V08 任务弹窗展示仅本次与拒绝",
                )
                check(bool(dialog.query("#permission-all")),
                      "V08 任务弹窗提供本会话全部免批")
                if use_click:
                    clicked = await pilot.click("#permission-allow-task")
                    check(bool(clicked), "V08 点击允许当前任务按钮被真实组件接收")
                else:
                    await pilot.press(key)
            else:
                await pilot.pause(0.05)
                check(not isinstance(app.screen, PermissionDialog),
                      "V08 任务授权复用后不再弹窗")
            await running
            await wait_status(part, ToolStatus.COMPLETED)
            check(part.tool_status is ToolStatus.COMPLETED, "V08 弹窗答复后工具确实执行")
        lines = (scope.work / "ui.txt").read_text(encoding="utf-8").splitlines()
        check(lines == expect_lines, f"V08 真实界面连续执行三次：{lines}")
        return loop, lines



async def check_v08_real_frontend_and_text() -> None:
    """V08：真实应用端到端弹窗、按钮/键盘 task 字段、两类提示词原文。"""
    blocks = parse_rt5_blocks()
    check(TASK_GRANT_ACTIVE_PROMPT.strip() in blocks,
          "V08 已授权动态提示与 RT5-02 原文一致")
    check(TASK_GRANT_UNAVAILABLE_PROMPT.strip() in blocks,
          "V08 未授权动态提示与 RT5-02 原文一致")
    check(TASK_GRANT_ACTIVE_PROMPT != TASK_GRANT_UNAVAILABLE_PROMPT,
          "V08 两种授权提示互斥")
    check("你是 VSAgent" not in TASK_GRANT_ACTIVE_PROMPT + TASK_GRANT_UNAVAILABLE_PROMPT,
          "V08 对话框开发指令没有进入产品提示")

    loop_click, lines_click = await run_app_task_sequence(
        use_click=True, expect_lines=["ui1", "ui2", "ui3"]
    )
    check(lines_click == ["ui1", "ui2", "ui3"], f"V08 按钮任务授权连续执行三次：{lines_click}")
    check(loop_click.permission_metrics["displayed"] == 1,
          "V08 真实界面三次操作只展示一次")
    check(loop_click.permission_metrics["grant_created"] == 1,
          "V08 点击任务按钮创建任务授权")
    check(loop_click.permission_metrics["grant_reused"] == 2,
          "V08 后两次命中任务授权")
    click_choices = [
        item["choice"] for item in loop_click.permission_audit if item.get("kind") == "choice"
    ]
    check(click_choices == ["task"], f"V08 按钮把 task=True 传到后端：{click_choices}")

    loop_key, lines_key = await run_app_task_sequence(
        use_click=False, key="t", expect_lines=["ui1", "ui2", "ui3"]
    )
    check(lines_key == ["ui1", "ui2", "ui3"], f"V08 键盘任务授权连续执行三次：{lines_key}")
    key_choices = [
        item["choice"] for item in loop_key.permission_audit if item.get("kind") == "choice"
    ]
    check(key_choices == ["task"], f"V08 T 键把 task=True 传到后端：{key_choices}")

    state_path = WORK / f"state-rt5-once-{time.time_ns()}.toml"
    app = VSAgentApp(root=ROOT, state_path=state_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        session = app.session_manager.new_session("RT5 单次批准", workspace_mode="task")
        session.depth = 1
        session.agent_role = "pocket"
        session.task_id = "task-rt5-once"
        session.task_attempt = 1
        session.task_state.goal = "核对单次批准不变成任务授权"
        loop = app.host.loop_for(session.id)
        scope = workspace_for(session)
        assert scope is not None
        for index in range(3):
            message, part = new_part(
                session, "bash", {"command": f"echo once{index} >> once-ui.txt"}
            )
            running = asyncio.create_task(loop._execute_tool_once(session, message, part))
            await wait_dialog(app, pilot)
            if index == 0:
                await pilot.click("#permission-allow-once")
            else:
                await pilot.press("y")
            await running
            await wait_status(part, ToolStatus.COMPLETED)
        check(loop.permission_metrics["displayed"] == 3,
              "V08 单次批准三次请求真实展示 3 次")
        check(loop.permission_metrics["grant_created"] == 0,
              "V08 单次批准不创建任务授权")
        check(loop.permission_metrics["grant_reused"] == 0,
              "V08 单次批准没有复用")
        check(loop.permission_metrics["executed"] == 3, "V08 单次批准执行三次")
        once_choices = [
            item["choice"] for item in loop.permission_audit if item.get("kind") == "choice"
        ]
        check(once_choices == ["once", "once", "once"],
              f"V08 本次按钮/默认回车与 y 都记录 once：{once_choices}")


    from textual.app import App

    class SingleDemo(App[None]):
        def __init__(self) -> None:
            super().__init__()
            self.answer: PermissionAnswer | None = None

        def on_mount(self) -> None:
            self.push_screen(
                PermissionDialog(
                    "bash",
                    "echo hi",
                    "pocket",
                    "该命令需要改变工作区之外的状态",
                    task_mode=True,
                    task_scope=None,
                    role="pocket",
                    operation="运行命令",
                    target="echo hi",
                    impact="只会影响本次任务的授权目录",
                ),
                self._answered,
            )

        def _answered(self, result: PermissionAnswer) -> None:
            self.answer = result

    demo = SingleDemo()
    async with demo.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        dialog = demo.screen
        check(isinstance(dialog, PermissionDialog), "V08 单次决策弹窗已挂载")
        shown = " ".join(
            str(node.render())
            for selector in ("#permission-label", "#permission-argument-text")
            for node in dialog.query(selector)
        )
        check("命令" in shown and "echo hi" in shown,
              f"V08 单次决策只展示执行命令：{shown}")
        check("涉及对象" not in shown and "需要确认的原因" not in shown
              and "可能影响" not in shown,
              "V08 单次决策不展示原因与影响")
        check(not bool(dialog.query("#permission-allow-task")),
              "V08 单次决策不展示允许当前任务")
        check(
            bool(dialog.query("#permission-allow-once"))
            and bool(dialog.query("#permission-deny"))
            and bool(dialog.query("#permission-all")),
            "V08 单次决策展示本次、全部免批与拒绝",
        )
        await pilot.press("enter")
        await pilot.pause()
        check(
            demo.answer is not None
            and demo.answer.verdict is Verdict.ALLOW
            and demo.answer.task is False,
            "V08 单次决策返回 task=False",
        )

    item = task_session("ses_rt5_prompt")
    scope = workspace_for(item)
    assert scope is not None
    state = runtime_module.runtime_state(scope)
    lines = runtime_module.dynamic_environment_lines(
        state, "当前无可复用任务授权，仅本次批准覆盖当前请求"
    )
    check("本次可用 Python　" in lines and "已验证可导入的库　" in lines,
          "V08 动态环境段使用产品原文标签")
    check("{" not in lines and "}" not in lines, "V08 动态环境段不发送占位符")
    check("/data2/" not in lines and "/home/ubuntu/" not in lines,
          "V08 动态环境段不泄露宿主路径")
    check("只使用本次确认可用的运行环境" in lines,
          "V08 动态环境段保留只使用已验证环境的限制")
    assembled = build_loop(EventBus())._assemble(item, "前缀")
    final_text = "\n".join(str(part.get("content") or "") for part in assembled.messages)
    check("本次可用 Python　/opt/vsagent/runtime/bin/python" in final_text,
          "V08 最终装配消息包含同沙箱已验证的 Python 路径")
    check("已验证可导入的库　" in final_text and "已获准的命令行程序　" in final_text,
          "V08 最终装配消息包含实测库与批准程序")
    check(final_text.count("工作目录　") == 1,
          "V08 动态环境段只追加运行能力，不重复目录与输入")
    check("{" not in final_text and "}" not in final_text,
          "V08 最终装配消息不发送占位符")



async def check_process_cleanup_and_home() -> None:
    """最小挂载、HOME 隔离、超时/取消时整棵进程树回收。"""
    session = task_session("ses_rt5_process")
    scope = workspace_for(session)
    assert scope is not None
    state = runtime_module.runtime_state(scope)
    check(state.capabilities.get("directory") is True, "最小挂载目录隔离实测为 true")
    check(state.capabilities.get("network") is True, "网络命名空间实测为 true")
    check(state.capabilities.get("process") is True, "进程命名空间实测为 true")
    check(state.capabilities.get("resources") is False, "资源限制明确为 false")
    check(state.limits.get("cpu") == "unknown", "未验证 CPU 限制记为 unknown")
    check(
        str(ROOT / "vsagent") not in json.dumps(state.public_dict(), ensure_ascii=False),
        "对外能力快照不含宿主源码路径",
    )

    home_probe = await BashTool(cwd=ROOT, timeout=20).execute(
        {
            "command": "echo $HOME; echo homedata > $HOME/probe.txt; cat $HOME/probe.txt; echo $PATH"
        },
        session=session,
    )
    check(not home_probe.failed, f"HOME 在沙箱内可写：{home_probe.output[:200]}")
    check(
        runtime_module.SANDBOX_HOME in home_probe.output and "homedata" in home_probe.output,
        "HOME 指向隔离临时目录",
    )
    check("/opt/vsagent/runtime/bin" in home_probe.output,
          "PATH 优先指向已批准的运行时解释器")

    pid_file = scope.work / "child.pid"
    late_file = scope.work / "late.txt"
    tool = BashTool(cwd=ROOT, timeout=0.3)
    try:
        await tool.execute(
            {
                "command": (
                    f"sleep 5 & echo $! > {pid_file.name}; "
                    f"sleep 0.5; echo late > {late_file.name}; wait"
                )
            },
            session=session,
        )
    except Exception:
        pass
    await asyncio.sleep(0.6)
    check(not late_file.exists(), "超时后整棵进程树被回收，没有迟到输出")

    pid_file.unlink(missing_ok=True)
    running = asyncio.create_task(
        BashTool(cwd=ROOT, timeout=30).execute(
            {
                "command": (
                    f"sleep 5 & echo $! > {pid_file.name}; "
                    f"sleep 0.4; echo late > {late_file.name}; wait"
                )
            },
            session=session,
        )
    )
    for _ in range(100):
        if pid_file.is_file():
            break
        await asyncio.sleep(0.02)
    running.cancel()
    try:
        await running
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.5)
    check(not late_file.exists(), "取消后整棵进程树被回收，没有迟到写入")


async def main() -> None:
    try:
        await check_v03_isolated_runtime()
        check_manifest_boundary_and_frozen()
        await check_v04_and_t15_faults()
        await check_r07_task_vs_once()
        await check_running_revoke()
        await check_v08_real_frontend_and_text()
        await check_process_cleanup_and_home()
    finally:
        runtime_module.clear_cache()
        shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
