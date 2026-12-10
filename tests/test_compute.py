from __future__ import annotations

import asyncio
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.compute import manager, protocol  # noqa: E402

PROBE = ROOT / ".probe" / "compute"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def fresh(name: str) -> Path:
    path = PROBE / name
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


async def check_offloop() -> None:
    work = fresh("offloop")
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    ticking = asyncio.create_task(ticker())
    started = time.monotonic()
    outcome = await manager.run(
        "probe",
        work,
        {"seed": 1},
        [{"id": f"m{index}", "sleep": 0.2} for index in range(5)],
        policy={"normal_timeout_s": 5.0},
    )
    elapsed = time.monotonic() - started
    ticking.cancel()
    try:
        await ticking
    except asyncio.CancelledError:
        pass
    check(outcome.counts["prepared"] == 5, f"五个单元都完成：{outcome.counts}")
    check(ticks >= 3, f"等待期间事件循环仍在跑：{ticks} 次心跳")
    check(elapsed >= 0.8, f"任务确实花了一段时间：{elapsed:.2f}s")


async def check_timeout() -> None:
    work = fresh("timeout")
    outcome = await manager.run(
        "probe",
        work,
        {"seed": 1},
        [
            {"id": "fast-1", "sleep": 0.0},
            {"id": "hang", "sleep": 30.0},
            {"id": "fast-2", "sleep": 0.0},
        ],
        policy={"normal_timeout_s": 0.5},
    )
    statuses = {row["id"]: row["status"] for row in outcome.records}
    check(statuses.get("hang") == "timeout", f"挂起单元被标成超时：{statuses}")
    check(statuses.get("fast-1") == "ok", "超时前完成的单元保留")
    check(statuses.get("fast-2") == "ok", "超时后继续处理后面的单元")
    check(outcome.counts["prepared"] == 2, f"只算两个成功：{outcome.counts}")
    timeout_row = next(row for row in outcome.records if row["id"] == "hang")
    check(
        timeout_row.get("pdbqt_usable") is False
        and timeout_row.get("conversion_status") == "failed"
        and timeout_row.get("route") == "",
        f"超时记录与正常记录同形状：{timeout_row}",
    )


async def check_isolation() -> None:
    work = fresh("isolation")
    outcome = await manager.run(
        "probe",
        work,
        {"seed": 1},
        [
            {"id": "ok-1", "sleep": 0.0},
            {"id": "bad", "sleep": 0.0, "fail": True},
            {"id": "ok-2", "sleep": 0.0},
        ],
        policy={"normal_timeout_s": 5.0},
    )
    statuses = {row["id"]: row["status"] for row in outcome.records}
    check(statuses.get("bad") == "failed", f"单条失败被记录：{statuses}")
    check(statuses.get("ok-1") == "ok" and statuses.get("ok-2") == "ok", "其余单元继续")
    check(outcome.counts["failed"] == 1, f"失败计数只算一条：{outcome.counts}")


async def check_concurrent() -> None:
    work = fresh("concurrent")
    items = [{"id": f"m{index}", "sleep": 0.05} for index in range(4)]
    first, second = await asyncio.gather(
        manager.run(
            "probe",
            work,
            {"seed": 1},
            items,
            policy={"normal_timeout_s": 5.0},
        ),
        manager.run(
            "probe",
            work,
            {"seed": 1},
            items,
            policy={"normal_timeout_s": 5.0},
        ),
    )
    check(
        first.counts["prepared"] == 4 and second.counts["prepared"] == 4,
        f"两次同目录任务都拿到完整结果：{first.counts} / {second.counts}",
    )
    records = protocol.read_records(work)
    keys = [protocol.record_key(row) for row in records]
    check(
        len(keys) == 4 and len(set(keys)) == 4,
        f"同目录并发不重复写记录：{keys}",
    )


async def check_cancel_and_resume() -> None:
    work = fresh("cancel")
    items = [{"id": f"m{index}", "sleep": 0.2} for index in range(6)]
    task = asyncio.create_task(
        manager.run(
            "probe",
            work,
            {"seed": 1},
            items,
            policy={"normal_timeout_s": 5.0},
        )
    )
    await asyncio.sleep(0.7)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    records = protocol.read_records(work)
    done_before = len(protocol.terminal_map(records))
    check(done_before >= 1, f"取消前至少留下一个记录：{done_before}")

    outcome = await manager.run(
        "probe",
        work,
        {"seed": 1},
        items,
        policy={"normal_timeout_s": 5.0},
    )
    check(outcome.counts["prepared"] == 6, f"续跑补齐全部单元：{outcome.counts}")
    keys = [protocol.record_key(row) for row in outcome.records]
    check(len(keys) == len(set(keys)), f"续跑没有重复记录：{keys}")


async def main() -> None:
    PROBE.mkdir(parents=True, exist_ok=True)
    await check_offloop()
    await check_timeout()
    await check_isolation()
    await check_concurrent()
    await check_cancel_and_resume()
    print(f"通过 {len(CHECKS)} 项检查：")
    for item in CHECKS:
        print(f"  - {item}")


if __name__ == "__main__":
    asyncio.run(main())
