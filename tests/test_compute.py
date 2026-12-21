from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from unittest.mock import patch  # noqa: E402

from vsagent.core.agent.compute import device, lease, manager, protocol  # noqa: E402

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
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        records = protocol.read_records(work)
        terminal = protocol.terminal_map(records)
        if 1 <= len(terminal) < len(items):
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("取消前没有出现已有结果且仍有待执行项的状态")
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


async def check_parallel() -> None:
    work = fresh("parallel")
    events: list[tuple[float, dict]] = []

    def on_event(payload: dict) -> None:
        events.append((time.monotonic(), payload))

    items = [{"id": f"m{index}", "sleep": 0.5} for index in range(6)]
    serial_started = time.monotonic()
    await manager.run(
        "probe",
        fresh("parallel-serial"),
        {"seed": 1},
        items,
        policy={"normal_timeout_s": 5.0},
    )
    serial_elapsed = time.monotonic() - serial_started
    started = time.monotonic()
    outcome = await manager.run(
        "probe",
        work,
        {"seed": 1},
        items,
        policy={"normal_timeout_s": 5.0},
        jobs=2,
        on_event=on_event,
    )
    elapsed = time.monotonic() - started
    check(outcome.counts["prepared"] == 6, f"并行分片全部完成：{outcome.counts}")
    indices = sorted(int(row["index"]) for row in outcome.records)
    check(indices == list(range(6)), f"分片结果映射回全局序号：{indices}")
    check(
        len({protocol.record_key(row) for row in outcome.records}) == 6,
        "并行结果没有重复记录",
    )
    job_files = list((work / "shards").glob("*/*/job.json"))
    check(len(job_files) == 2, f"生成了两个分片任务：{job_files}")
    starts = [moment for moment, payload in events if payload.get("event") == "started"]
    check(len(starts) >= 2, f"两个分片都有启动事件：{len(starts)}")
    check(
        max(starts) - min(starts) < 0.4,
        f"两个分片确实同时启动：相差 {max(starts) - min(starts):.2f}s",
    )
    check(
        elapsed < serial_elapsed * 0.8,
        f"并行比串行快：{elapsed:.2f}s / {serial_elapsed:.2f}s",
    )
    root_records = protocol.read_records(work)
    check(len(root_records) == 6, f"根目录汇总了全部分片记录：{len(root_records)}")


async def check_parallel_resume() -> None:
    work = fresh("parallel-resume")
    items = [{"id": f"m{index}", "sleep": 0.2} for index in range(8)]
    task = asyncio.create_task(
        manager.run(
            "probe",
            work,
            {"seed": 1},
            items,
            policy={"normal_timeout_s": 5.0},
            jobs=2,
        )
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        shard_records = [
            row
            for path in work.glob("shards/**/records.jsonl")
            for row in protocol.read_records(path.parent)
        ]
        terminal = protocol.terminal_map(shard_records)
        if 1 <= len(terminal) < len(items):
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("并行任务在取消前没有出现已有结果且仍有待执行项的状态")
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    prior = protocol.read_records(work)
    check(len(protocol.terminal_map(prior)) >= 1, f"取消前留下分片记录：{len(prior)}")

    outcome = await manager.run(
        "probe",
        work,
        {"seed": 1},
        items,
        policy={"normal_timeout_s": 5.0},
        jobs=2,
    )
    check(outcome.counts["prepared"] == 8, f"并行续跑补齐全部单元：{outcome.counts}")
    keys = [protocol.record_key(row) for row in outcome.records]
    check(len(keys) == len(set(keys)), f"并行续跑没有重复记录：{keys}")


async def check_parallel_relocate() -> None:
    work = fresh("parallel-relocate")
    shard = work / "shards" / "legacy" / "000"
    (shard / "ligands").mkdir(parents=True, exist_ok=True)
    (shard / "ligands" / "a.pdbqt").write_text("REMARK a\n", encoding="utf-8")
    protocol.write_records(
        shard,
        [
            {
                "id": "a",
                "index": 0,
                "status": protocol.TERMINAL_OK,
                "quality_status": "ok",
                "pdbqt": "ligands/a.pdbqt",
            }
        ],
    )
    outcome = await manager.run(
        "probe",
        work,
        {"seed": 1},
        [{"id": "a", "sleep": 0.0}, {"id": "b", "sleep": 0.0}],
        policy={"normal_timeout_s": 5.0},
        jobs=2,
    )
    row = next(item for item in outcome.records if item["id"] == "a")
    check(
        row["pdbqt"] == "ligands/a.pdbqt"
        and (work / row["pdbqt"]).is_file(),
        f"续跑把旧分片产物搬回根目录：{row.get('pdbqt')}",
    )


async def check_run_command() -> None:
    work = fresh("run-command")
    log = work / "ok.log"
    outcome = await manager.run_command(
        [sys.executable, "-c", "print('hello')"],
        cwd=work,
        timeout=10,
        log_path=log,
    )
    check(
        outcome.returncode == 0
        and "hello" in outcome.output
        and log.is_file(),
        f"命令输出与日志都留下：{outcome.returncode} / {outcome.output!r}",
    )
    timed = await manager.run_command(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        cwd=work,
        timeout=0.2,
        log_path=work / "timeout.log",
    )
    check(timed.timed_out, f"命令超时被终止：{timed.returncode}")


async def check_parallel_budget() -> None:
    work = fresh("parallel-budget")
    previous = os.environ.get("VSA_COMPUTE_CPU_BUDGET")
    os.environ["VSA_COMPUTE_CPU_BUDGET"] = "1"
    try:
        try:
            await manager.run(
                "probe",
                work,
                {"seed": 1},
                [{"id": "m0", "sleep": 0.0}],
                jobs=2,
            )
        except manager.ComputeError as error:
            check("预算" in str(error), f"超过预算被拒绝：{error}")
        else:
            raise AssertionError("jobs 超过 CPU 预算却没有报错")
    finally:
        if previous is None:
            os.environ.pop("VSA_COMPUTE_CPU_BUDGET", None)
        else:
            os.environ["VSA_COMPUTE_CPU_BUDGET"] = previous


async def check_lease() -> None:
    home = fresh("lease-home")
    previous = os.environ.get("VSA_COMPUTE_HOME")
    os.environ["VSA_COMPUTE_HOME"] = str(home)
    try:
        first = await lease.acquire(
            0, purpose="first", timeout=0.1, check_memory=False
        )
        try:
            try:
                await lease.acquire(
                    0, purpose="second", timeout=0.1, check_memory=False
                )
            except lease.LeaseError as error:
                check("占用" in str(error), f"同一张卡只能有一个租约：{error}")
            else:
                raise AssertionError("第二个租约竟然拿到了")
        finally:
            first.release()
        check(not first.path.exists(), "释放后租约目录消失")
        again = await lease.acquire(
            0, purpose="again", timeout=0.1, check_memory=False
        )
        again.release()
        check(True, "释放后可以重新拿到租约")
        stale = lease.claim_path(1)
        stale.mkdir()
        (stale / lease.OWNER_FILE).write_text(
            json.dumps({"pid": 99_999_999, "purpose": "gone"}),
            encoding="utf-8",
        )
        check(stale in lease.stale_claims(), "进程已消失的 claim 能识别为陈旧")
        recovered = await lease.acquire(
            1, purpose="recovered", timeout=0.1, check_memory=False
        )
        recovered.release()
        check(not stale.exists(), "陈旧 claim 被清理后可以重新占用")
    finally:
        if previous is None:
            os.environ.pop("VSA_COMPUTE_HOME", None)
        else:
            os.environ["VSA_COMPUTE_HOME"] = previous


def check_device() -> None:
    check(device.resolve_device("cpu") == "cpu", "显式 cpu 直接返回 cpu")
    with patch.object(device, "list_gpus", return_value=[]):
        check(device.resolve_device("auto") == "cpu", "没有 GPU 时 auto 退回 cpu")
        try:
            device.resolve_device("cuda")
        except device.DeviceError as error:
            check("cuda" in str(error), f"显式 cuda 没有 GPU 时报错：{error}")
        else:
            raise AssertionError("没有 GPU 时显式 cuda 竟然通过了")


async def main() -> None:
    PROBE.mkdir(parents=True, exist_ok=True)
    check_device()
    await check_offloop()
    await check_timeout()
    await check_isolation()
    await check_concurrent()
    await check_cancel_and_resume()
    await check_parallel()
    await check_parallel_resume()
    await check_parallel_relocate()
    await check_run_command()
    await check_parallel_budget()
    await check_lease()
    print(f"通过 {len(CHECKS)} 项检查：")
    for item in CHECKS:
        print(f"  - {item}")


if __name__ == "__main__":
    asyncio.run(main())
