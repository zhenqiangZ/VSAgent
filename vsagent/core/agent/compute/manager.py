from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import sys
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from ..budget import PROCESS_BUDGET, BudgetExceeded
from ..state.ledger import fingerprint_parts
from ..tools import decode_output, release_pipes, terminate_tree
from ...paths import project_root
from . import protocol
from .limits import cpu_budget

POLL_SECONDS = 0.5
MAX_STALLS = 3
PARALLEL_WORKER_ENV = {
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
    "VECLIB_MAXIMUM_THREADS": "1",
}


class ComputeError(RuntimeError):
    """计算层自身无法继续；工具层把它翻译成 `ToolResult(failed=True)`。"""


@dataclass(frozen=True, slots=True)
class JobOutcome:
    work_dir: Path
    records: tuple[dict[str, Any], ...]
    counts: dict[str, int]
    effective_seed: int


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    argv: tuple[str, ...]
    returncode: int
    output: str
    timed_out: bool
    log_path: Path


def external_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """给外部解释器构造干净环境，去掉 PyInstaller 注入的库搜索路径。"""
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        roots: list[str] = []
        meipass = str(getattr(sys, "_MEIPASS", "") or "")
        if meipass:
            roots.append(str(Path(meipass).resolve()))
        exe_dir = Path(sys.executable).resolve().parent
        for candidate in (exe_dir / "_internal", exe_dir):
            resolved = str(candidate)
            if resolved not in roots:
                roots.append(resolved)

        def blocked(entry: str) -> bool:
            resolved = str(Path(entry).resolve())
            return any(resolved == root or resolved.startswith(root + os.sep) for root in roots)

        for key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            raw = env.get(key, "")
            if raw:
                kept = [item for item in raw.split(os.pathsep) if item and not blocked(item)]
                if kept:
                    env[key] = os.pathsep.join(kept)
                else:
                    env.pop(key, None)
        for key in ("PYTHONHOME", "PYTHONPATH"):
            raw = env.get(key, "")
            if raw and any(root in raw for root in roots):
                env.pop(key, None)
        for key in ("_MEIPASS", "_MEIPASS2"):
            env.pop(key, None)
    if extra:
        env.update(extra)
    return env


async def run_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    log_path: Path,
    env: dict[str, str] | None = None,
) -> CommandOutcome:
    """跑一个外部命令；超时或取消都终止整棵进程树。"""
    extra: dict[str, Any] = {} if sys.platform == "win32" else {"start_new_session": True}
    extra["env"] = external_env(env)
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(cwd),
        **extra,
    )
    collect = asyncio.ensure_future(process.communicate())
    timed_out = False
    try:
        raw, _ = await asyncio.wait_for(asyncio.shield(collect), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        terminate_tree(process)
        raw, _ = await collect
    except asyncio.CancelledError:
        terminate_tree(process)
        await collect
        raise
    finally:
        release_pipes(process)

    output = decode_output(raw or b"")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(_log_tail(output), encoding="utf-8")
    except OSError:
        # 日志写不下不该把已经跑完的命令丢掉；调用方还有输出尾部。
        pass
    code = process.returncode if process.returncode is not None else -1
    return CommandOutcome(
        argv=tuple(argv),
        returncode=code,
        output=output,
        timed_out=timed_out,
        log_path=log_path,
    )


def _log_tail(text: str, limit: int = 400) -> str:
    lines = text.splitlines()
    if len(lines) <= limit:
        return text
    return "\n".join(["…（日志前部已截断）", *lines[-limit:]]) + "\n"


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
    jobs: int = 1,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> JobOutcome:
    if isinstance(jobs, bool) or not isinstance(jobs, int) or jobs < 1:
        raise ComputeError(f"jobs 应当是正整数，收到 {jobs!r}")
    try:
        limit = cpu_budget()
    except ValueError as error:
        raise ComputeError(str(error)) from error
    if jobs > limit:
        raise ComputeError(
            f"jobs={jobs} 超过 CPU 预算 {limit}；调小 jobs 或提高 VSA_COMPUTE_CPU_BUDGET"
        )
    work = Path(work_dir)
    async with _lock_for(work):
        reservation_id = f"compute_cpu:{kind}:{work.resolve()}:{secrets.token_hex(6)}"
        try:
            PROCESS_BUDGET.reserve(
                "compute_cpu",
                jobs,
                reservation_id,
                limit=limit,
                reason=f"{kind} 计算任务",
            )
        except BudgetExceeded as error:
            raise ComputeError(str(error)) from error
        PROCESS_BUDGET.activate(reservation_id)
        outcome = "release"
        try:
            if jobs == 1:
                result = await _run_locked(
                    kind,
                    work,
                    params,
                    items,
                    policy=policy,
                    seed=seed,
                    job_id=job_id,
                    on_event=on_event,
                )
            else:
                result = await _run_parallel_locked(
                    kind,
                    work,
                    params,
                    items,
                    policy=policy,
                    seed=seed,
                    job_id=job_id,
                    jobs=jobs,
                    on_event=on_event,
                )
            outcome = "commit"
            return result
        finally:
            PROCESS_BUDGET.settle(reservation_id, outcome)


async def _run_parallel_locked(
    kind: str,
    work: Path,
    params: dict[str, Any],
    items: Sequence[dict[str, Any]],
    *,
    policy: dict[str, Any] | None,
    seed: int,
    job_id: str,
    jobs: int,
    on_event: Callable[[dict[str, Any]], None] | None,
) -> JobOutcome:
    try:
        budget = cpu_budget()
    except ValueError as error:
        raise ComputeError(str(error)) from error
    if jobs > budget:
        raise ComputeError(
            f"jobs={jobs} 超过 CPU 预算 {budget}；调小 jobs 或提高 VSA_COMPUTE_CPU_BUDGET"
        )

    work.mkdir(parents=True, exist_ok=True)
    policy_value = protocol.normalize_policy(policy)
    normalized = [{**dict(item), "index": index} for index, item in enumerate(items)]
    fingerprint = fingerprint_parts(params, length=16)
    effective_seed = int(seed)
    if effective_seed == 0:
        effective_seed = secrets.randbelow(2_147_483_647) + 1
    job = {
        "schema": protocol.SCHEMA_VERSION,
        "job_id": job_id or f"{kind}-{fingerprint}",
        "kind": kind,
        "params": params,
        "params_fingerprint": fingerprint,
        "policy": policy_value,
        "seed": effective_seed,
        "items": normalized,
        "jobs": jobs,
    }
    protocol.write_json(work / protocol.JOB_FILE, job)

    global_by_id = {str(item.get("id") or ""): int(item["index"]) for item in normalized}
    valid_indices = set(global_by_id.values())
    prior = _map_records(_scan_records(work), global_by_id, valid_indices)
    done_ids = {
        str(record.get("id") or "")
        for record in prior
        if str(record.get("status") or "") in protocol.TERMINAL_STATUSES
    }
    pending = [item for item in normalized if str(item.get("id") or "") not in done_ids]
    chunks = _partition(pending, jobs)
    extra = {"jobs": jobs, "shards": len(chunks)}
    protocol.write_progress(
        work,
        job,
        _merge_records(prior),
        current=None,
        effective_seed=effective_seed,
        extra=extra,
    )
    if not chunks:
        return _finish_parallel(
            work, job, prior, normalized, effective_seed, extra
        )

    run_tag = f"{int(time.time())}-{secrets.token_hex(3)}"
    shard_dirs = [work / "shards" / run_tag / f"{index:03d}" for index in range(len(chunks))]
    merged = list(prior)
    tasks: dict[asyncio.Task[tuple[int, JobOutcome]], int] = {}

    async def run_shard(index: int, chunk: list[dict[str, Any]], shard_dir: Path) -> tuple[int, JobOutcome]:
        shard_items = [
            {**item, "global_index": int(item["index"])} for item in chunk
        ]
        shard_outcome = await _run_locked(
            kind,
            shard_dir,
            params,
            shard_items,
            policy=policy_value,
            seed=effective_seed,
            job_id=f"{job['job_id']}-s{index}",
            on_event=_shard_events(index, shard_items, on_event),
            worker_env=PARALLEL_WORKER_ENV,
        )
        return index, shard_outcome

    try:
        for index, chunk in enumerate(chunks):
            task = asyncio.create_task(run_shard(index, chunk, shard_dirs[index]))
            tasks[task] = index
        pending_tasks = set(tasks)
        while pending_tasks:
            completed, pending_tasks = await asyncio.wait(
                pending_tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in completed:
                index = tasks[task]
                try:
                    _index, shard_outcome = await task
                    records = _map_records(
                        shard_outcome.records, global_by_id, valid_indices
                    )
                    merged.extend(_relocate_outputs(records, shard_dirs[index], work))
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    shard_records = _map_records(
                        protocol.read_records(shard_dirs[index]),
                        global_by_id,
                        valid_indices,
                    )
                    merged.extend(shard_records)
                    done_here = {
                        str(record.get("id") or "")
                        for record in shard_records
                        if str(record.get("status") or "")
                        in protocol.TERMINAL_STATUSES
                    }
                    message = f"分片 {index} 失败：{type(error).__name__}: {error}"
                    for item in chunks[index]:
                        if str(item.get("id") or "") not in done_here:
                            merged.append(_failure_record(item, message))
                protocol.write_progress(
                    work,
                    job,
                    _merge_records(merged),
                    current=_current_from_shards(shard_dirs),
                    effective_seed=effective_seed,
                    extra=extra,
                )
    except asyncio.CancelledError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        interrupted = _map_records(_scan_records(work), global_by_id, valid_indices)
        snapshot = _merge_records([*prior, *interrupted])
        protocol.write_records(work, snapshot)
        protocol.write_progress(
            work,
            job,
            snapshot,
            current=None,
            effective_seed=effective_seed,
            extra=extra,
        )
        raise

    return _finish_parallel(
        work, job, merged, normalized, effective_seed, extra
    )


def _finish_parallel(
    work: Path,
    job: dict[str, Any],
    records: Sequence[dict[str, Any]],
    normalized: Sequence[dict[str, Any]],
    effective_seed: int,
    extra: dict[str, Any],
) -> JobOutcome:
    merged = _merge_records(records)
    protocol.write_records(work, merged)
    counts = protocol.counts_from_records(merged, len(normalized))
    protocol.write_progress(
        work,
        job,
        merged,
        current=None,
        effective_seed=effective_seed,
        extra=extra,
    )
    protocol.write_json(
        work / protocol.RESULT_FILE,
        {"counts": counts, "effective_seed": effective_seed, "records": merged},
    )
    return JobOutcome(
        work_dir=work,
        records=tuple(merged),
        counts=counts,
        effective_seed=effective_seed,
    )


def _scan_records(work: Path) -> list[dict[str, Any]]:
    records = protocol.read_records(work)
    shard_root = work / "shards"
    if shard_root.is_dir():
        for path in sorted(shard_root.glob("**/records.jsonl")):
            shard_dir = path.parent
            # 续跑时产物还留在分片目录里；记录里的相对路径以根目录为准，先把文件
            # 搬回来，否则下游按记录取路径会拿到不存在的文件。
            records.extend(
                _relocate_outputs(protocol.read_records(shard_dir), shard_dir, work)
            )
    return records


def _map_records(
    records: Sequence[dict[str, Any]],
    global_by_id: dict[str, int],
    valid_indices: set[int],
) -> list[dict[str, Any]]:
    mapped: list[dict[str, Any]] = []
    for record in records:
        identifier = str(record.get("id") or "")
        raw_global = record.get("global_index")
        if raw_global is not None:
            index = int(raw_global)
        else:
            index = global_by_id.get(identifier)
        if index is None or index not in valid_indices:
            continue
        row = dict(record)
        row["index"] = index
        row.pop("global_index", None)
        mapped.append(row)
    return mapped


def _merge_records(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[int, str], dict[str, Any]] = {}
    for record in records:
        merged[protocol.record_key(record)] = record
    return [merged[key] for key in sorted(merged)]


def _partition(items: Sequence[dict[str, Any]], jobs: int) -> list[list[dict[str, Any]]]:
    buckets: list[list[dict[str, Any]]] = [[] for _ in range(jobs)]
    loads = [0 for _ in range(jobs)]
    ordered = sorted(
        items,
        key=lambda item: (
            -int(item.get("heavy_atoms") or 1),
            int(item.get("index") or 0),
        ),
    )
    for item in ordered:
        target = min(range(jobs), key=lambda index: (loads[index], index))
        buckets[target].append(item)
        loads[target] += max(1, int(item.get("heavy_atoms") or 1))
    return [
        sorted(bucket, key=lambda item: int(item.get("index") or 0))
        for bucket in buckets
        if bucket
    ]


def _shard_events(
    index: int,
    shard_items: Sequence[dict[str, Any]],
    on_event: Callable[[dict[str, Any]], None] | None,
) -> Callable[[dict[str, Any]], None] | None:
    if on_event is None:
        return None

    def wrapped(payload: dict[str, Any]) -> None:
        mapped = dict(payload)
        mapped["shard"] = index
        local = mapped.get("index")
        if isinstance(local, int) and 0 <= local < len(shard_items):
            mapped["global_index"] = int(shard_items[local]["global_index"])
        on_event(mapped)

    return wrapped


def _current_from_shards(shard_dirs: Sequence[Path]) -> dict[str, Any] | None:
    for index, shard_dir in enumerate(shard_dirs):
        current = protocol.read_progress(shard_dir).get("current")
        if current:
            return {**current, "shard": index}
    return None


def _relocate_outputs(
    records: Sequence[dict[str, Any]], shard_dir: Path, work: Path
) -> list[dict[str, Any]]:
    relocated: list[dict[str, Any]] = []
    for record in records:
        row = dict(record)
        for field in ("pdbqt", "sdf", "pose"):
            raw = str(row.get(field) or "")
            if not raw:
                continue
            relative = Path(raw)
            if relative.is_absolute():
                continue
            source = shard_dir / relative
            if not source.is_file():
                continue
            target = work / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        relocated.append(row)
    return relocated


def _failure_record(item: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        "id": str(item.get("id") or ""),
        "index": int(item.get("index") or 0),
        "name": str(item.get("name") or ""),
        "smiles": str(item.get("smiles") or ""),
        "heavy_atoms": int(item.get("heavy_atoms") or 0),
        "source_index": int(item.get("source_index") or 0),
        "status": protocol.TERMINAL_FAILED,
        "route": "",
        "conversion_status": "failed",
        "pdbqt_usable": False,
        "pose_pdb_exportable": "unknown",
        "quality_status": "failed",
        "error_kind": "worker_failed",
        "error": message,
        "pdbqt": "",
        "sdf": "",
        "forcefield": "",
        "setups": 0,
        "warnings": [],
        "elapsed_ms": 0,
    }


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
    worker_env: dict[str, str] | None = None,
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
        extra: dict[str, Any] = {} if sys.platform == "win32" else {"start_new_session": True}
        if worker_env:
            extra["env"] = {**os.environ, **worker_env}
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
    if item.get("global_index") is not None:
        record["global_index"] = int(item["global_index"])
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
