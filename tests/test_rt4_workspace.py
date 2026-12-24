"""RT4-03：科研任务工作空间、文件访问隔离与命令沙箱。

W01–W06：目录先建好、并发任务互不影响；输入只读、工作区可写、交付可登记；
越界/链接/其他任务拒绝；默认搜索不出任务目录；修改后读到新内容；沙箱能力
逐项实测，后端不可用时保留审批并明确未隔离。全部使用临时目录与合成数据。
"""

from __future__ import annotations

import asyncio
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
WORK = Path(tempfile.mkdtemp(prefix="rt4-03-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.domain.script_artifact import RegisterArtifactTool, artifact_root
from vsagent.core.agent.execution import sandbox as sandbox_module
from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.execution.read_cache import ReadCache
from vsagent.core.agent.execution.sandbox import SandboxCapabilities, probe
from vsagent.core.agent.execution.workspace import TaskWorkspace, workspace_for, workspaces_home
from vsagent.core.agent.roles.prompt import FILE_ACCESS_DISCIPLINE, stable_prefix
from vsagent.core.agent.state.ledger import SessionLedger
from vsagent.core.agent.tools import BashTool, GrepTool, PatchTool, ReadTool, WriteTool
from vsagent.core.agent.research.workspace import Workspace
from vsagent.core.models import Message, Part, PartType, Session

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def child(sid: str, *, task: str = "task", attempt: int = 1, files: tuple[Path, ...] = ()) -> Session:
    session = Session(
        id=sid,
        depth=1,
        parent_id="ses_parent_rt4_03",
        task_id=task,
        task_attempt=attempt,
        workspace_mode="task",
    )
    message = Message(role="user", session_id=sid)
    for path in files:
        message.add_part(Part(type=PartType.FILE, file_path=str(path)))
    session.add_message(message)
    return session


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


async def _write(session: Session, name: str, text: str) -> Any:
    return await WriteTool().execute({"path": name, "content": text}, session=session)


async def _read(session: Session, name: str, **extra: Any) -> Any:
    return await ReadTool().execute({"path": name, **extra}, session=session)


async def check_w01_layout_and_concurrency() -> None:
    """W01 初次运行前目录已创建；两个任务并发不共享工作目录。"""
    before_cwd = Path.cwd()
    one = child("ses_ws_one", task="task-a")
    two = child("ses_ws_two", task="task-b")
    ws_one = workspace_for(one)
    ws_two = workspace_for(two)
    check(ws_one is not None and ws_two is not None, "两个任务都分配了工作空间")
    for ws in (ws_one, ws_two):
        check(
            all(path.is_dir() for path in (ws.inputs, ws.work, ws.outputs, ws.tmp, ws.references)),
            f"目录在首次工具调用前已建好：{ws.root}",
        )
        check((ws.root / "owner.json").is_file(), "工作空间有所有权标记")
        check(ws.root.is_relative_to(workspaces_home()), "工作空间不在项目目录里")
    check(ws_one.root != ws_two.root, "不同任务目录不同")
    check(ws_one.work != ws_two.work, "不同任务工作目录不同")

    a = await _write(one, "same.txt", "任务 A")
    b = await _write(two, "same.txt", "任务 B")
    check(not a.failed and not b.failed, "两个任务都能写同名文件")
    check((ws_one.work / "same.txt").read_text(encoding="utf-8") == "任务 A", "任务 A 内容独立")
    check((ws_two.work / "same.txt").read_text(encoding="utf-8") == "任务 B", "任务 B 内容独立")
    check(Path.cwd() == before_cwd, "工具调用不修改进程全局 cwd")

    retry = child("ses_ws_one", task="task-a", attempt=2)
    ws_retry = workspace_for(retry)
    check(ws_retry.root != ws_one.root and ws_retry.work != ws_one.work, "同一任务不同尝试目录不同")
    check((ws_one.work / "same.txt").read_text(encoding="utf-8") == "任务 A", "重试不覆盖上一尝试的工作文件")


async def check_w02_inputs_and_delivery() -> None:
    """W02 已授权输入只读，工作文件可写，交付文件可登记。"""
    source = write_text(WORK / "source.csv", "name,value\naspirin,1\n")
    session = child("ses_ws_input", task="input", files=(source,))
    ws = workspace_for(session)
    scope = scope_for(session, ROOT)
    check(len(scope.inputs) == 1, f"附件被复制为本次输入：{scope.inputs}")
    copied = scope.inputs[0]
    check(copied.read_bytes() == source.read_bytes(), "输入副本内容与原件一致")
    # 本机 /data2 是 fuseblk，chmod 不生效；只读由工具范围与沙箱只读绑定保证。
    check(scope.permitted("read", {"path": str(copied)})[0], "输入副本可读")
    check(not scope.permitted("write", {"path": str(copied)})[0], "输入副本不可写")
    check(not scope.permitted("read", {"path": str(source)})[0], "未授权的原件路径不能直接读")

    work = await _write(session, "program.py", "print('ok')\n")
    check(not work.failed and (ws.work / "program.py").is_file(), "工作文件可写")
    check(not scope.permitted("write", {"path": "references/pocket_geometry.md"})[0], "参考资料不可写")

    output = ws.outputs / "result.txt"
    output.write_text("交付结果 812 Å³\n", encoding="utf-8")
    ledger = SessionLedger(session_id="", snapshot_path=WORK / "ledger-input.json")
    original_root = artifact_root() if False else None
    from vsagent.core.agent.domain import script_artifact

    original = script_artifact.artifact_root
    script_artifact.artifact_root = lambda: WORK / "published"
    try:
        registered = await RegisterArtifactTool().execute(
            {"path": str(output), "summary": "最终结果"},
            context=ledger, session=session, root=ROOT,
        )
        check(not registered.failed, f"交付目录文件可登记：{registered.output}")
        entry = ledger.get(registered.meta["handle"])
        check(entry.path.is_file() and entry.path.read_bytes() == output.read_bytes(), "登记后的正式文件可读")
    finally:
        script_artifact.artifact_root = original


async def check_w03_boundaries_and_links() -> None:
    """W03 越界、链接、其他任务数据被拒绝；拒绝不泄露内容。"""
    session = child("ses_ws_guard", task="guard")
    ws = workspace_for(session)
    scope = scope_for(session, ROOT)
    outside = write_text(WORK / "outside-secret.txt", "OUTSIDE-SECRET-812\n")
    other = child("ses_ws_other", task="other")
    other_ws = workspace_for(other)
    (other_ws.work / "other.txt").write_text("OTHER-TASK-SECRET\n", encoding="utf-8")

    for raw in (
        str(outside),
        str(ROOT / "README.md"),
        str(other_ws.work / "other.txt"),
        "../outside-secret.txt",
    ):
        allowed, reason = scope.permitted("read", {"path": raw})
        check(not allowed, f"越界读取被拒：{raw}（{reason}）")
        result = await _read(session, raw)
        check(result.failed, f"ReadTool 拒绝越界：{raw}")
        check("OUTSIDE-SECRET" not in result.output and "OTHER-TASK-SECRET" not in result.output, "拒绝不泄露内容")

    inside_link = ws.work / "link.txt"
    inside_link.symlink_to(outside)
    denied, reason = scope.permitted("read", {"path": str(inside_link)})
    check(not denied and "符号链接" in reason, f"符号链接读取被拒：{reason}")
    check((await _read(session, str(inside_link))).failed, "ReadTool 拒绝符号链接")
    forbidden = await WriteTool().execute(
        {"path": str(inside_link), "content": "覆盖"}, session=session
    )
    check(forbidden.failed, "写符号链接被拒")
    check(outside.read_text(encoding="utf-8") == "OUTSIDE-SECRET-812\n", "链接目标未被改动")

    directory_link = ws.work / "dir-link"
    directory_link.symlink_to(other_ws.work, target_is_directory=True)
    check(not scope.permitted("grep", {"path": str(directory_link), "pattern": "SECRET"})[0], "目录链接被拒")


async def check_w04_grep_scope() -> None:
    """W04 默认搜索不命中应用、其他会话或密钥目录；授权大文件可完整分页。"""
    session = child("ses_ws_grep", task="grep")
    ws = workspace_for(session)
    (ws.work / "visible.py").write_text("TARGET-LINE\n" * 3, encoding="utf-8")
    other = child("ses_ws_grep_other", task="other")
    other_ws = workspace_for(other)
    (other_ws.work / "other.py").write_text("TARGET-OTHER-TASK\n", encoding="utf-8")
    project_probe = write_text(ROOT / ".probe" / "rt4-03" / "grep-project-secret.txt", "TARGET-PROJECT-SECRET\n")
    try:
        result = await GrepTool().execute({"pattern": "TARGET"}, session=session)
        check(not result.failed, f"默认检索成功：{result.output}")
        check("TARGET-LINE" in result.output, "命中本任务工作文件")
        check("TARGET-OTHER-TASK" not in result.output, "不命中其他任务")
        check("TARGET-PROJECT-SECRET" not in result.output, "不命中项目目录")
        denied = await GrepTool().execute(
            {"pattern": "TARGET", "path": str(other_ws.work)}, session=session
        )
        check(denied.failed, "显式指定其他任务目录被拒")
        check("TARGET-OTHER-TASK" not in denied.output, "拒绝结果不泄露其他任务内容")
    finally:
        project_probe.unlink(missing_ok=True)

    # 科研模式主控：根会话由产品入口显式设为 task，默认检索也只看本会话工作区。
    principal = Session(id="ses_ws_principal", depth=0, workspace_mode="task")
    principal_ws = workspace_for(principal)
    (principal_ws.work / "principal.py").write_text("TARGET-PRINCIPAL\n", encoding="utf-8")
    project_probe = write_text(ROOT / ".probe" / "rt4-03" / "grep-project-secret.txt", "TARGET-PROJECT-PRINCIPAL-SECRET\n")
    try:
        principal_result = await GrepTool().execute({"pattern": "TARGET"}, session=principal)
        check(not principal_result.failed, f"主控默认检索成功：{principal_result.output}")
        check("TARGET-PRINCIPAL" in principal_result.output, "主控命中本会话工作文件")
        check("TARGET-PROJECT-PRINCIPAL-SECRET" not in principal_result.output, "主控不默认搜索应用根目录")
    finally:
        project_probe.unlink(missing_ok=True)

    large = ws.work / "large.py"
    large.write_text("\n".join(f"TARGET {index:03d}" for index in range(300)), encoding="utf-8")
    grep = GrepTool(limit=50)
    seen: list[str] = []
    offset = 0
    for _ in range(10):
        page = await grep.execute({"pattern": "TARGET", "path": "large.py", "offset": offset}, session=session)
        check(not page.failed, f"分页读取成功：{page.output[:80]}")
        lines = [line for line in page.output.splitlines() if ":TARGET" in line or "TARGET " in line]
        lines = [line for line in lines if line.startswith(str(large))]
        seen.extend(lines)
        next_offset = int(page.meta.get("next_offset") or 0)
        if not next_offset:
            break
        offset = next_offset
    check(len(seen) == 300, f"分页能完整拿到 300 条命中：{len(seen)}")
    check(len(set(seen)) == len(seen), "分页不重复")
    check("TARGET 299" in "\n".join(seen), "可翻到最后一条")


async def check_w05_read_cache_and_delivery() -> None:
    """W05 同一文件修改后读新内容；任务结束后正式交付仍可用。"""
    session = child("ses_ws_cache", task="cache")
    ws = workspace_for(session)
    await _write(session, "data.txt", "one\n")
    cache = ReadCache()
    first = await ReadTool().execute(
        {"path": "data.txt"}, session=session, cache=cache, invocation="ses/m/prt_1"
    )
    check(first.meta.get("cache") == "miss" and "one" in first.output, "首次读取走底层")
    cache.set_visible({"prt_1"})
    second = await ReadTool().execute(
        {"path": "data.txt"}, session=session, cache=cache, invocation="ses/m/prt_2"
    )
    check(second.meta.get("replay") == "locator" and "one" not in second.output, "重复读取只给定位")
    check(cache.stats()["loads"] == 1, "未变化时不重复读底层")

    await WriteTool().execute({"path": "data.txt", "content": "two\n"}, session=session, cache=cache)
    third = await ReadTool().execute(
        {"path": "data.txt"}, session=session, cache=cache, invocation="ses/m/prt_3"
    )
    check("two" in third.output and third.meta.get("cache") == "miss", "写入后读取新内容")

    # 原位改写：同路径、同大小，mtime/ctime 变。
    time.sleep(0.002)
    (ws.work / "data.txt").write_text("thr\n", encoding="utf-8")
    fourth = await ReadTool().execute(
        {"path": "data.txt"}, session=session, cache=cache, invocation="ses/m/prt_4"
    )
    check("thr" in fourth.output, "外部原位改写后读到新内容")

    # 同路径替换：inode 变化。
    replacement = ws.work / "replacement.tmp"
    replacement.write_text("four\n", encoding="utf-8")
    os.replace(replacement, ws.work / "data.txt")
    fifth = await ReadTool().execute(
        {"path": "data.txt"}, session=session, cache=cache, invocation="ses/m/prt_5"
    )
    check("four" in fifth.output, "同路径替换后读到新内容")

    refreshed = await ReadTool().execute(
        {"path": "data.txt", "refresh": True}, session=session, cache=cache, invocation="ses/m/prt_6"
    )
    check(refreshed.meta.get("cache") == "miss" and "four" in refreshed.output, "显式刷新重新取数")

    # 命令失败但部分改写：缓存仍失效，下一次读到新内容。
    await BashTool().execute(
        {"command": "echo partial > data.txt; exit 7"}, session=session, cache=cache
    )
    sixth = await ReadTool().execute(
        {"path": "data.txt"}, session=session, cache=cache, invocation="ses/m/prt_7"
    )
    check("partial" in sixth.output, "失败命令的部分改写后读到新内容")

    # 任务结束后正式交付仍可读：登记的是持久副本。
    output = ws.outputs / "final.txt"
    output.write_text("FINAL-DELIVERY\n", encoding="utf-8")
    ledger = SessionLedger(session_id="", snapshot_path=WORK / "ledger-cache.json")
    from vsagent.core.agent.domain import script_artifact

    original = script_artifact.artifact_root
    script_artifact.artifact_root = lambda: WORK / "published-cache"
    try:
        result = await RegisterArtifactTool().execute(
            {"path": str(output), "summary": "最终交付"}, context=ledger, session=session, root=ROOT
        )
        check(not result.failed, f"交付文件完成登记：{result.output}")
        entry = ledger.get(result.meta["handle"])
        check(entry.path.is_file() and entry.path.read_text(encoding="utf-8") == "FINAL-DELIVERY\n", "登记副本在任务结束后仍可读")
    finally:
        script_artifact.artifact_root = original


async def check_w06_sandbox() -> None:
    """W06 目录、网络、进程生命周期逐项实测；后端缺失时保留审批并声明未隔离。"""
    caps = probe()
    session = child("ses_ws_sandbox", task="sandbox")
    ws = workspace_for(session)
    (ws.work / "inside.txt").write_text("INSIDE\n", encoding="utf-8")
    other = child("ses_ws_sandbox_other", task="other")
    other_ws = workspace_for(other)
    (other_ws.work / "other.txt").write_text("OTHER-SANDBOX-SECRET\n", encoding="utf-8")

    if caps.directory:
        command = (
            "pwd; cat inside.txt; "
            f"cat {ROOT / 'README.md'} 2>&1 | head -1; "
            f"cat {other_ws.work / 'other.txt'} 2>&1 | head -1; "
            "cat /proc/net/dev"
        )
        result = await BashTool().execute({"command": command}, session=session)
        check(not result.failed, f"沙箱命令执行成功：{result.output[:200]}")
        check(result.meta.get("isolated") is True, "沙箱后端实际启用")
        check(str(ws.work) in result.output, "cwd 是任务工作目录")
        check("INSIDE" in result.output, "任务内文件可读")
        check("OTHER-SANDBOX-SECRET" not in result.output, "其他任务文件不可读")
        check("README" not in result.output or "No such file" in result.output, "应用源码不可读")
        if caps.network:
            check("eth0" not in result.output and "enp" not in result.output, "网络命名空间已隔离")

    # 超时：整棵进程树（含后台 sleep）被收掉，延迟写入标记不会出现。
    timeout_tool = BashTool(timeout=0.3)
    pid_file = ws.work / "child-pid.txt"
    late_timeout = ws.work / "timeout-late.txt"
    try:
        await timeout_tool.execute(
            {
                "command": (
                    f"sleep 30 & echo $! > {pid_file}; "
                    f"sleep 0.5; echo late > {late_timeout}; wait"
                )
            },
            session=session,
        )
    except Exception:
        pass
    await asyncio.sleep(0.6)
    check(not late_timeout.exists(), "超时后整棵进程树被回收，没有迟到输出")

    # 取消：取消等待协程后，关联进程退出。
    pid_file2 = ws.work / "cancel-pid.txt"
    late_cancel = ws.work / "cancel-late.txt"
    task = asyncio.create_task(
        BashTool(timeout=30).execute(
            {
                "command": (
                    f"sleep 30 & echo $! > {pid_file2}; "
                    f"sleep 0.4; echo late > {late_cancel}; wait"
                )
            },
            session=session,
        )
    )
    for _ in range(50):
        if pid_file2.is_file():
            break
        await asyncio.sleep(0.02)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.5)
    check(not late_cancel.exists(), "取消后整棵进程树被回收，没有迟到输出")

    # 后端不可用：明确未隔离，审批规则仍在。
    original = sandbox_module.probe
    sandbox_module.probe = lambda: SandboxCapabilities(reason="测试：后端不可用")
    try:
        command = f"pwd; test -r {ROOT / 'README.md'} && echo ROOT-READABLE"
        fallback = await BashTool().execute({"command": command}, session=session)
        check(fallback.meta.get("isolated") is False and "测试：后端不可用" in json.dumps(fallback.meta, ensure_ascii=False), "后端不可用时明确未隔离")
        check(str(ws.work) in fallback.output, "未隔离时 cwd 仍是任务工作目录")
        check("ROOT-READABLE" in fallback.output, "未隔离的命令仍能读应用根目录（cwd 不等于隔离）")
        from vsagent.core.agent.permission import DEFAULT_ASK

        check("bash" in DEFAULT_ASK, "未隔离命令保留审批")
    finally:
        sandbox_module.probe = original


def check_prompt_and_env() -> None:
    """FILE_ACCESS_DISCIPLINE 原文/追加一次；任务环境模板只列真实授权位置。"""
    raw = (ROOT / "docs/autonomy/RT4-03.md").read_text(encoding="utf-8")
    blocks = [item.strip() for item in re.findall(r"```text\n(.*?)```", raw, re.S)]
    check(len(blocks) >= 2, f"任务书有运行时原文：{len(blocks)}")
    block = blocks[0]
    append_part = raw.split("将以下两段接在 FILE_ACCESS_DISCIPLINE 后", 1)[1].split("## 执行约定", 1)[0]
    lines = [line.strip()[1:].strip() for line in append_part.splitlines() if line.strip().startswith(">")]
    while lines and not lines[-1]:
        lines.pop()
    append = "\n".join(lines).strip()
    check(FILE_ACCESS_DISCIPLINE.strip() == f"{block}\n\n{append}".strip(), "文件访问纪律与原文及追加段一致")

    task_session = child("ses_ws_prompt", task="prompt")
    root_session = Session(id="ses_ws_root")
    principal_task = Session(id="ses_ws_principal_prompt", depth=0, workspace_mode="task")
    check(FILE_ACCESS_DISCIPLINE in stable_prefix(Workspace(task_session.id, root=ROOT), task_session), "任务会话注入一次")
    check(FILE_ACCESS_DISCIPLINE in stable_prefix(Workspace(principal_task.id, root=ROOT), principal_task), "科研主控任务会话注入一次")
    check(FILE_ACCESS_DISCIPLINE not in stable_prefix(Workspace(root_session.id, root=ROOT), root_session), "维护根会话不注入")
    check(stable_prefix(Workspace(task_session.id, root=ROOT), task_session).count(FILE_ACCESS_DISCIPLINE) == 1, "只注入一次")

    source = write_text(WORK / "template-input.txt", "TEMPLATE\n")
    with_input = child("ses_ws_template", task="template", files=(source,))
    ws = workspace_for(with_input)
    text = ws.env_text()
    check(str(ws.work) in text and str(ws.outputs) in text, "模板写真实工作与交付目录")
    manifest_row = next(row for row in ws.manifest()["inputs"] if row["state"] == "ready")
    check(manifest_row["path"] in text, "模板写真实输入清单路径")
    check(str(source) not in text, "模板不泄露宿主源路径")
    for label in ("本次输入清单版本", "可直接使用的文件", "仅可参考的登记信息", "缺少或受限的资源及影响"):
        check(label in text, f"资源视图保留产品原文标签：{label}")
    empty = workspace_for(child("ses_ws_empty", task="empty"))
    empty_text = empty.env_text()
    check("可直接使用的文件　无" in empty_text, "无输入时明确说明为空")
    check(str(ROOT / "vsagent") not in empty_text and str(ROOT / "README.md") not in empty_text, "模板不注入项目目录树")


async def main() -> None:
    await check_w01_layout_and_concurrency()
    await check_w02_inputs_and_delivery()
    await check_w03_boundaries_and_links()
    await check_w04_grep_scope()
    await check_w05_read_cache_and_delivery()
    await check_w06_sandbox()
    check_prompt_and_env()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"- {label}")
