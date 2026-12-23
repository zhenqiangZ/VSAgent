from __future__ import annotations

import asyncio
import csv
import hashlib
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.domain import script_artifact  # noqa: E402
from vsagent.core.agent.execution.pocket_scope import scope_for  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_parts  # noqa: E402
from vsagent.core.agent.tools import BashTool, WriteTool  # noqa: E402
from vsagent.core.models import Session  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


PROGRAM = """\
import csv
import sys

rows = list(csv.DictReader(open(sys.argv[1], newline="", encoding="utf-8-sig")))
missing = [row["molecule"] for row in rows if not row["value"].strip() or row["value"].strip() == "n/a"]
rows.sort(key=lambda row: row["molecule"])
with open(sys.argv[2], "w", newline="", encoding="utf-8") as handle:
    writer = csv.writer(handle)
    writer.writerow(["molecule", "value", "missing_total"])
    for row in rows:
        writer.writerow([row["molecule"], row["value"], len(missing)])
"""


async def main() -> None:
    work = ROOT / ".probe/pk3-05/script"
    work.mkdir(parents=True, exist_ok=True)
    session = Session(id="ses_pk5_script", depth=1, agent_role="pocket", task_id="task_pk5_script")
    scope = scope_for(session, ROOT)
    scope.writable.mkdir(parents=True, exist_ok=True)
    source = ROOT / "tests/fixtures/assay.csv"
    source_digest = digest(source)

    # T04：已有输入 + 自定义列、排序与缺失统计。只用文件工具和 bash，不 import 任何领域计算。
    writer = WriteTool(cwd=ROOT)
    program = scope.writable / "custom_table.py"
    written = await writer.run({"path": str(program), "content": PROGRAM})
    check(not written.failed, f"自定义统计程序写入任务目录：{written.output}")
    bash = BashTool(cwd=ROOT, timeout=30)
    target = scope.writable / "custom_table.csv"
    run = await bash.run({"command": f"{sys.executable} {program} {source} {target}"})
    check(not run.failed and run.meta["exit_code"] == 0, f"程序在任务目录运行成功：{run.output[:120]}")
    with target.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    check([row["molecule"] for row in rows] == ["aspirin", "caffeine", "ibuprofen", "not-a-number"],
          f"按用户要求排序：{[row['molecule'] for row in rows]}")
    check({row["missing_total"] for row in rows} == {"1"}, "缺失统计一致")
    check([row["value"] for row in rows] == [">10000", "120", "35.5", "n/a"], "原值随自定义列保留")
    check(digest(source) == source_digest, "原始输入没有被改写")

    # T08：两个任务同名程序各自独立，越界与只读输入被拒。
    other = Session(id="ses_pk5_other", depth=1, agent_role="pocket", task_id="task_pk5_other")
    other_scope = scope_for(other, ROOT)
    other_scope.writable.mkdir(parents=True, exist_ok=True)
    other_program = other_scope.writable / "custom_table.py"
    other_program.write_text("print('另一个任务')\n", encoding="utf-8")
    check(program.read_text(encoding="utf-8") == PROGRAM, "同名程序互不覆盖")
    check(other_program.read_text(encoding="utf-8") == "print('另一个任务')\n", "另一任务保留自己的版本")
    check(not scope.permitted("read", {"path": str(other_program)})[0], "跨任务同名程序不可读")
    readme_digest = digest(ROOT / "README.md")
    check(not scope.permitted("write", {"path": str(ROOT / "README.md")})[0], "工作区其他文件不可写")
    check(digest(ROOT / "README.md") == readme_digest, "范围检查不改动工作区文件")
    check(not scope.permitted("write", {"path": str(source)})[0], "原始输入只读")

    # T20：相同内容复用，明确改版才产生新条目；持久副本不依赖任务目录。
    original_root = script_artifact.artifact_root
    script_artifact.artifact_root = lambda: work / "published"
    ledger = SessionLedger(session_id="", snapshot_path=work / "ledger.json")
    register = script_artifact.RegisterArtifactTool()
    try:
        artifact = scope.writable / "custom_table_delivery.csv"
        artifact.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
        first = await register.execute({"path": str(artifact), "summary": "自定义统计表"}, context=ledger, session=session, root=ROOT)
        check(not first.failed, f"普通文件登记成功：{first.output}")
        saved = ledger.get(first.meta["handle"]).path
        artifact.unlink()
        check(saved.is_file() and saved.read_text(encoding="utf-8") == target.read_text(encoding="utf-8"),
              "移走任务目录副本后持久引用仍可读取")
        artifact.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
        again = await register.execute({"path": str(artifact), "summary": "自定义统计表"}, context=ledger, session=session, root=ROOT)
        check(again.meta.get("handle") == first.meta["handle"] and again.meta.get("reused") is True,
              "相同输入反复询问复用同一引用")
        artifact.write_text(target.read_text(encoding="utf-8") + "补充一行\n", encoding="utf-8")
        changed = await register.execute({"path": str(artifact), "summary": "补充后的统计表"}, context=ledger, session=session, root=ROOT)
        check(not changed.failed and changed.meta["handle"] != first.meta["handle"] and changed.meta.get("reused") is False,
              "明确改版记录为新条目")
        check(ledger.get(first.meta["handle"]).path.read_text(encoding="utf-8") == target.read_text(encoding="utf-8"),
              "旧版本不被新版本覆盖")
        check(ledger.get(first.meta["handle"]).meta.get("source_status") == "unknown" and "未确认" in first.output,
              "没给来源时如实标 unknown")
        parent_entry = ledger.add("artifact", path=source, summary="另一份来源", link_current_receptor=False)
        sourced = await register.execute({"path": str(artifact), "summary": "带来源的同一份内容",
                                          "parents": [str(parent_entry.handle)]}, context=ledger, session=session, root=ROOT)
        check(not sourced.failed and sourced.meta["handle"] != changed.meta["handle"],
              "相同内容但来源不同不串用同一引用")
        check(ledger.get(sourced.meta["handle"]).meta.get("source_status") == "explicit", "给了来源就标 explicit")

        # T09：取消发生在写盘过程中时，线程里的写入继续完成，但登记表不能收到迟到条目。
        slow_source = scope.writable / "cancelled.csv"
        # 每次跑用不同内容：命中旧副本就不会再走写盘，取消也就无从发生。
        slow_source.write_text(f"取消路径 {time.time_ns()}\n", encoding="utf-8")
        slow_digest = digest(slow_source)
        gate = threading.Event()
        entered = threading.Event()
        finished = threading.Event()
        original_write = script_artifact.atomic.write_bytes

        def slow_write(path: Path, data: bytes) -> None:
            entered.set()
            gate.wait(10)
            try:
                original_write(path, data)
            finally:
                finished.set()

        script_artifact.atomic.write_bytes = slow_write
        try:
            task = asyncio.create_task(
                register.execute({"path": str(slow_source), "summary": "取消路径"}, context=ledger, session=session, root=ROOT)
            )
            began = await asyncio.to_thread(entered.wait, 5)
            check(began, "取消前写盘已经开始")
            task.cancel()
            cancelled = False
            try:
                await task
            except asyncio.CancelledError:
                cancelled = True
            gate.set()
            await asyncio.to_thread(finished.wait, 5)
        finally:
            gate.set()
            script_artifact.atomic.write_bytes = original_write
        check(cancelled, "取消抛出 CancelledError，没有被吞掉")
        fingerprint = fingerprint_parts(slow_digest, (), "cancelled.csv", session.task_id or session.id)
        check(not ledger.find(kind="artifact", fingerprint=fingerprint), "取消后没有迟到的成功条目")
        retried = await register.execute({"path": str(slow_source), "summary": "取消后重试"}, context=ledger, session=session, root=ROOT)
        check(not retried.failed, "取消后可以重新登记")
        entries = [item for item in ledger.find(kind="artifact") if item.meta.get("sha256") == slow_digest]
        check(len(entries) == 1, f"取消加一次重试只留下一条条目：{len(entries)}")
    finally:
        script_artifact.artifact_root = original_root

    print(f"通过 {len(CHECKS)} 项检查：")
    for item in CHECKS:
        print("  - " + item)


if __name__ == "__main__":
    asyncio.run(main())

