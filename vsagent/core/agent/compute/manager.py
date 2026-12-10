from __future__ import annotations

import asyncio
import json
import sys
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from ..state.ledger import fingerprint_parts
from ..tools import release_pipes, terminate_tree
from ...paths import project_root
from . import protocol

POLL_SECONDS = 0.5
MAX_STALLS = 3


class ComputeError(RuntimeError):
    """计算层自身无法继续；工具层把它翻译成 `ToolResult(failed=True)`。"""


@dataclass(frozen=True, slots=True)
class JobOutcome:
    work_dir: Path
    records: tuple[dict[str, Any], ...]
    counts: dict[str, int]
    effective_seed: int


def worker_command(job_path: Path) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--compute-worker", str(job_path)]
    return [sys.executable, "-m", "vsagent.core.agent.compute.worker", str(job_path)]


# 同一进程内同一工作目录只允许一个任务在跑；两个应用实例共用状态目录时仍要靠
# 上层串行。锁按事件循环分开：测试会反复 asyncio.run，跨循环复用同一个 Lock
# 会报「绑定到另一个事件循环」。
_WORK_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()


def _lock_for(work: Path) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _WORK_LOCKS.get(loop)
    if locks is None:
        locks = {}
        _WORK_LOCKS[loop] = locks
    key = str(work.resolve())
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


async def run(
    kind: str,
    work_dir: Path,
    params: dict[str, Any],
    items: Sequence[dict[str, Any]],
    *,
    policy: dict[str, Any] | None = None,
    seed: int = 42,
    job_id: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> JobOutcome:
    work = Path(work_dir)
    async with _lock_for(work):
        return await _run_locked(
            kind,
            work,
            params,
            items,
            policy=policy,
            seed=seed,
            job_id=job_id,
            on_event=on_event,
        )


async def _run_locked(
    kind: str,
    work: Path,
    params: dict[str, Any],
    items: Sequence[dict[str, Any]],
    *,
    policy: dict[str, Any] | None = None,
    seed: int = 42,
    job_id: str = "",
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> JobOutcome:
    work.mkdir(parents=True, exist_ok=True)
    policy_value = protocol.normalize_policy(policy)
    normalized = [{**dict(item), "index": index} for index, item in enumerate(items)]
    fingerprint = fingerprint_parts(params, length=16)
    job = {
        "schema": protocol.SCHEMA_VERSION,
        "job_id": job_id or f"{kind}-{fingerprint}",
        "kind": kind,
        "params": params,
        "params_fingerprint": fingerprint,
        "policy": policy_value,
        "seed": int(seed),
        "items": normalized,
    }
    protocol.write_json(work / protocol.JOB_FILE, job)

    log_handle = (work / "worker.log").open("ab")
    process: asyncio.subprocess.Process | None = None
    wait_task: asyncio.Task[int] | None = None
    pump_task: asyncio.Task[None] | None = None
    stalls = 0
    last_done = -1

    async def spawn() -> tuple[asyncio.subprocess.Process, asyncio.Task[int], asyncio.Task[None]]:
        extra = {} if sys.platform == "win32" else {"start_new_session": True}
        current = await asyncio.create_subprocess_exec(
            *worker_command(work / protocol.JOB_FILE),
            cwd=str(project_root()),
            stdout=asyncio.subprocess.PIPE,
            stderr=log_handle,
            **extra,
        )
        waiting = asyncio.create_task(current.wait())
        pumping = asyncio.create_task(_pump(current.stdout, on_event))
        return current, waiting, pumping

    try:
        process, wait_task, pump_task = await spawn()
        while True:
            if wait_task.done():
                await pump_task
                records = protocol.read_records(work)
                if protocol.all_terminal(job, records):
                    break
                progress = protocol.read_progress(work)
                done = int((progress.get("counts") or {}).get("done") or 0)
                if done > last_done:
                    last_done = done
                    stalls = 0
                else:
                    stalls += 1
                if stalls >= MAX_STALLS:
                    raise ComputeError(
                        f"计算进程连续 {stalls} 次没有进展，最后退出码 {wait_task.result()}。"
                        f"日志在 {work / 'worker.log'}"
                    )
                process, wait_task, pump_task = await spawn()
                continue

            try:
                await asyncio.wait_for(asyncio.shield(wait_task), timeout=POLL_SECONDS)
            except asyncio.TimeoutError:
                pass

            progress = protocol.read_progress(work)
            current = progress.get("current") or None
            if current:
                timeout = float(current.get("timeout") or 60.0)
                started = float(current.get("started_at") or 0.0)
                if started and time.monotonic() - started > timeout:
                    terminate_tree(process)
                    await wait_task
                    await pump_task
                    _append_timeout(work, job, current, timeout)
                    records = protocol.read_records(work)
                    if protocol.all_terminal(job, records):
                        break
                    _write_counts(work, job, records)
                    process, wait_task, pump_task = await spawn()
                    last_done = -1
                    stalls = 0
    except asyncio.CancelledError:
        if process is not None and process.returncode is None:
            terminate_tree(process)
            if wait_task is not None:
                await wait_task
        raise
    finally:
        if process is not None and process.returncode is None:
            terminate_tree(process)
            if wait_task is not None:
                await wait_task
        if pump_task is not None:
            pump_task.cancel()
            try:
                await pump_task
            except asyncio.CancelledError:
                pass
        if process is not None:
            release_pipes(process)
        log_handle.close()

    records = protocol.read_records(work)
    records.sort(key=lambda item: int(item.get("index") or 0))
    counts = protocol.counts_from_records(records, len(normalized))
    progress = protocol.read_progress(work)
    effective_seed = int(progress.get("effective_seed") or job["seed"])
    result = {
        "counts": counts,
        "effective_seed": effective_seed,
        "records": records,
    }
    protocol.write_json(work / protocol.RESULT_FILE, result)
    return JobOutcome(
        work_dir=work,
        records=tuple(records),
        counts=counts,
        effective_seed=effective_seed,
    )


async def _pump(
    stream: asyncio.StreamReader | None,
    on_event: Callable[[dict[str, Any]], None] | None,
) -> None:
    if stream is None:
        return
    while True:
        line = await stream.readline()
        if not line:
            return
        text = line.decode("utf-8", errors="replace").strip()
        if not text or on_event is None:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            on_event(payload)


def _append_timeout(
    work: Path, job: dict[str, Any], current: dict[str, Any], timeout: float
) -> None:
    records = protocol.read_records(work)
    key = (int(current.get("index") or 0), str(current.get("id") or ""))
    if any(protocol.record_key(record) == key for record in records):
        return
    item = (job.get("items") or [])[key[0]] if key[0] < len(job.get("items") or []) else {}
    record = {
        "id": key[1],
        "index": key[0],
        "name": str(item.get("name") or ""),
        "smiles": str(item.get("smiles") or ""),
        "heavy_atoms": int(item.get("heavy_atoms") or 0),
        "source_index": int(item.get("source_index") or 0),
        "status": protocol.TERMINAL_TIMEOUT,
        "route": "",
        "conversion_status": "failed",
        "pdbqt_usable": False,
        "pose_pdb_exportable": "unknown",
        "quality_status": "failed",
        "error_kind": "timeout",
        "error": f"超过 {timeout:g} 秒没有完成",
        "pdbqt": "",
        "sdf": "",
        "forcefield": "",
        "setups": 0,
        "warnings": [],
        "elapsed_ms": int(timeout * 1000),
    }
    protocol.append_record(work, record)
    _write_counts(work, job, protocol.read_records(work))


def _write_counts(
    work: Path, job: dict[str, Any], records: Sequence[dict[str, Any]]
) -> None:
    progress = protocol.read_progress(work)
    protocol.write_progress(
        work,
        job,
        records,
        current=None,
        effective_seed=int(progress.get("effective_seed") or job.get("seed") or 42),
    )
