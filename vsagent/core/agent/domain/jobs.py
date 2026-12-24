"""长任务的轻量作业记录：只服务 `dock` 与 `ingest` 两条批量路径。

作业状态写在本机 JSON 文件里，进程重启后还能读到最后一次进度；正在运行的
任务只在当前进程里有一份 `asyncio.Task`，重启后没有对应任务，读到时按中断
处理，由 `resume` 接着跑剩余部分。

ingest 作业走 `P/batch` 的服务入口（不构造旧 Tool 类），首次、resume、retry
共用同一实现；dock 仍走原 Tool。作业动作保持 status/cancel/retry/resume 四种。
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from ..state.ledger import SessionLedger
from ..tools import Tool, ToolResult, ToolSpec
from . import products

ACTIVE_STATUSES = frozenset({"pending", "running", "cancelling"})
RESUMABLE_STATUSES = frozenset({"paused", "partial", "failed", "cancelled"})
FINAL_STATUSES = frozenset({"done", "partial", "failed", "cancelled"})
# 查询正在跑的作业时默认等一段时间：调用方立刻返回会连着空转，长任务一轮就烧掉很多步。
DEFAULT_STATUS_WAIT = 30.0
MAX_STATUS_WAIT = 600.0

_CURRENT = contextvars.ContextVar("vsagent_job_id", default="")
_TASKS: dict[str, asyncio.Task[Any]] = {}
_CANCEL: dict[str, threading.Event] = {}
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_JOB_LOCK = threading.RLock()


def jobs_dir() -> Path:
    """作业记录的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / "jobs"


def current_job_id() -> str:
    return _CURRENT.get()


def job_path(job_id: str) -> Path:
    if not _SAFE_ID.match(job_id):
        raise ValueError(f"作业编号不合法：{job_id}")
    return jobs_dir() / f"{job_id}.json"


def read_job(job_id: str) -> dict[str, Any]:
    return products.read_json(job_path(job_id))


def write_job(record: dict[str, Any]) -> None:
    with _JOB_LOCK:
        jobs_dir().mkdir(parents=True, exist_ok=True)
        products.write_json_atomic(job_path(str(record["job_id"])), record)


def update_job(job_id: str, **fields: Any) -> dict[str, Any]:
    with _JOB_LOCK:
        record = read_job(job_id)
        record.update(fields)
        record["updated_at"] = time.time()
        write_job(record)
        return record


def list_jobs() -> list[dict[str, Any]]:
    directory = jobs_dir()
    if not directory.is_dir():
        return []
    records = []
    for path in sorted(directory.glob("*.json")):
        try:
            records.append(products.read_json(path))
        except (OSError, ValueError):
            continue
    records.sort(key=lambda item: float(item.get("updated_at") or 0), reverse=True)
    return records


def execution_fingerprint(base: str, params: dict[str, Any]) -> str:
    """同一份输入加同一组参数才算同一次执行；批次范围与调度都进指纹。

    `force` 只表示「跳过复用与去重」，不改变这次执行算出来的东西，所以不进指纹；
    受体与配体的内容已经由 base 覆盖，handle 换了不算另一次执行。
    """
    body = {
        key: value
        for key, value in params.items()
        if key not in ("force", "receptor", "ligands")
    }
    text = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
    return f"{base}|{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"


def active_duplicate(kind: str, fingerprint: str) -> dict[str, Any] | None:
    """正在跑的同指纹作业只留一个；进程重启后遗留的「运行中」先按中断处理。"""
    for record in list_jobs():
        if str(record.get("kind") or "") != kind:
            continue
        if str(record.get("fingerprint") or "") != fingerprint:
            continue
        record = reconcile(record)
        if str(record.get("status") or "") in ACTIVE_STATUSES:
            return record
    return None


def create_job(
    kind: str, fingerprint: str, inputs: dict[str, Any], params: dict[str, Any]
) -> dict[str, Any]:
    token = re.sub(r"[^A-Za-z0-9]", "", fingerprint)[:12] or secrets.token_hex(4)
    now = time.time()
    record = {
        "job_id": f"{kind}-{token}-{secrets.token_hex(3)}",
        "kind": kind,
        "fingerprint": fingerprint,
        "status": "pending",
        "progress": {},
        "inputs": inputs,
        "params": params,
        "result": None,
        "errors": [],
        "created_at": now,
        "updated_at": now,
    }
    write_job(record)
    return record


def register_task(job_id: str, task: asyncio.Task[Any]) -> None:
    _TASKS[job_id] = task

    def forget(_: asyncio.Task[Any]) -> None:
        _TASKS.pop(job_id, None)

    task.add_done_callback(forget)


def cancel_event(job_id: str) -> threading.Event:
    return _CANCEL.setdefault(job_id, threading.Event())


def cancel_requested(job_id: str) -> bool:
    event = _CANCEL.get(job_id)
    return bool(event and event.is_set())


def _result_payload(result: ToolResult) -> dict[str, Any]:
    meta = result.meta if isinstance(result.meta, dict) else {}
    payload: dict[str, Any] = {
        "handle": str(meta.get("handle") or ""),
        "manifest": str(meta.get("manifest") or ""),
    }
    if result.failed:
        payload["failed"] = True
    return payload


def finish_from_result(job_id: str, result: ToolResult) -> None:
    meta = result.meta if isinstance(result.meta, dict) else {}
    if cancel_requested(job_id):
        update_job(
            job_id,
            status="cancelled",
            result=_result_payload(result),
            finished_at=time.time(),
        )
        return
    if result.failed:
        status = "failed"
    elif meta.get("paused") or meta.get("not_attempted"):
        status = "partial"
    else:
        status = "done"
    update_job(
        job_id,
        status=status,
        result=_result_payload(result),
        errors=([result.output[:800]] if result.failed else []),
        finished_at=time.time(),
    )


async def _run_job(job_id: str, runner: Any, arguments: dict[str, Any], context: Any) -> None:
    """后台执行入口：``runner`` 是可调用对象（首次/恢复共用），不限于 Tool。"""
    token = _CURRENT.set(job_id)
    try:
        await asyncio.to_thread(update_job, job_id, status="running", started_at=time.time())
        try:
            if isinstance(runner, Tool):
                result = await runner.execute(arguments, context=context)
            elif asyncio.iscoroutinefunction(runner):
                result = await runner(arguments, context)
            else:
                result = await asyncio.to_thread(runner, arguments, context)
        except asyncio.CancelledError:
            await asyncio.to_thread(
                update_job, job_id, status="cancelled", finished_at=time.time()
            )
            raise
        except Exception as error:  # noqa: BLE001 - 后台任务失败要落在记录里
            await asyncio.to_thread(
                update_job,
                job_id,
                status="failed",
                errors=[f"{type(error).__name__}：{error}"],
                finished_at=time.time(),
            )
            return
        await asyncio.to_thread(finish_from_result, job_id, result)
    finally:
        _CURRENT.reset(token)


def launch(
    job_id: str, runner: Any, arguments: dict[str, Any], context: Any
) -> asyncio.Task[Any]:
    task = asyncio.create_task(_run_job(job_id, runner, arguments, context))
    register_task(job_id, task)
    return task


async def submit(
    tool: Tool,
    arguments: dict[str, Any],
    *,
    kind: str,
    fingerprint: str,
    inputs: dict[str, Any],
) -> ToolResult:
    params = {
        key: value
        for key, value in arguments.items()
        if key not in ("background", "ledger")
    }
    fingerprint = execution_fingerprint(fingerprint, params)
    if not params.get("force"):
        duplicate = await asyncio.to_thread(active_duplicate, kind, fingerprint)
        if duplicate is not None:
            job_id = str(duplicate["job_id"])
            hint = "；确实要再跑一遍时带 force=true" if kind == "dock" else ""
            return ToolResult(
                output=(
                    f"{kind} 作业 {job_id} 已在跑，参数与这次完全相同，不再另起一份。"
                    f"用 job(action=status, job_id={job_id}, wait={int(MAX_STATUS_WAIT)}) "
                    f"等结束或等待到期后再看{hint}。"
                ),
                meta={
                    "job_id": job_id,
                    "status": str(duplicate.get("status") or ""),
                    "kind": kind,
                    "duplicate": True,
                },
            )
    record = await asyncio.to_thread(create_job, kind, fingerprint, inputs, params)
    job_id = str(record["job_id"])
    if kind == "ingest":
        # 首次执行：服务入口（同一实现也供 resume/retry 使用），不再构造旧 Tool。
        launch(
            job_id,
            _ingest_runner(
                record, ledger=arguments.get("ledger"), output_root=_ingest_root()
            ),
            params,
            arguments.get("ledger"),
        )
    else:
        launch(job_id, tool, params, arguments.get("ledger"))
    return ToolResult(
        output=(
            f"已提交 {kind} 作业 {job_id}（后台执行）。"
            f"用 job(action=status, job_id={job_id}, wait={int(MAX_STATUS_WAIT)}) "
            "等结束或等待到期后再看；取消用 job(action=cancel, job_id="
            f"{job_id})。"
        ),
        meta={"job_id": job_id, "status": "running", "kind": kind, "background": True},
    )


def _verify_dock_inputs(record: dict[str, Any], ledger: Any) -> str:
    if ledger is None:
        return "恢复作业需要会话登记表，但这次调用没有拿到。"
    for key in ("receptor", "ligands"):
        handle = str((record.get("inputs") or {}).get(key) or "")
        expected = str((record.get("inputs") or {}).get(f"{key}_fingerprint") or "")
        if not handle:
            continue
        try:
            entry = ledger.get(handle)
        except Exception as error:  # noqa: BLE001 - 统一转成可读的拒绝理由
            return f"{key}={handle} 已不在登记表：{error}"
        current = str(getattr(entry, "fingerprint", "") or "")
        if expected and current != expected:
            return f"{key}={handle} 的指纹从 {expected} 变成 {current}，输入已变，不能恢复。"
    return ""


def _ingest_root() -> Path:
    """产物根在调用方线程里取一次：后台线程不依赖 HOME 是否被改写。"""
    from . import ligand as _ligand

    return _ligand.prepared_ligandset_dir()


def _ingest_runner(record: dict[str, Any], *, ledger: Any = None, output_root: Path | None = None) -> Any:
    """返回一个可调用对象：首次、resume、retry 都走 ``ligand.run_ingest_direct``。

    不再构造旧 Tool 类；服务自己校验输入、重核旧尝试、只跑剩余记录。
    ``ledger`` 是提交/恢复那次调用实际持有的登记表（后台线程里不依赖 contextvar）。
    """
    from . import ligand as ligand_service

    def _run(arguments: dict[str, Any], _context: Any) -> ToolResult:
        # 每次执行都重新读盘：resume 时上一次尝试由服务回写进记录，不能吃闭包里的旧值。
        fresh_record = read_job(str(record.get("job_id") or "")) or record
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="恢复 ingest 作业需要会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        from vsagent.core.preparation import batch as _batch

        params = dict(fresh_record.get("params") or {})
        source = Path(
            str(
                (fresh_record.get("inputs") or {}).get("source")
                or params.get("source")
                or ""
            )
        )
        try:
            plan = _batch.plan_batch(
                source, offset=params.get("offset"), limit=params.get("limit")
            )
        except (_batch.BatchError, OSError) as error:
            return ToolResult(output=f"恢复被拒绝：{error}", failed=True)
        # 新尝试：不沿用旧凭据。resume 用上一次尝试的记录做重核；retry/首次不带旧记录。
        previous = fresh_record.get("attempt") or {}
        resumed = bool(arguments.get("_resumed"))
        if arguments.get("_retry"):
            previous = {}
            resumed = False
        result = ligand_service.run_ingest_direct(
            plan,
            ledger=ledger,
            name=str(params.get("name") or source.name),
            job_id=str(fresh_record.get("job_id") or ""),
            resumed=resumed,
            previous=previous,
            output_root=output_root,
        )
        return result

    return _run


def _request_cancel_files(job_id: str) -> tuple[dict[str, Any], asyncio.Task[Any] | None, bool]:
    record = read_job(job_id)
    if record.get("status") in FINAL_STATUSES:
        return record, None, False
    cancel_event(job_id).set()
    record = update_job(job_id, status="cancelling", cancel_requested=True)
    task = _TASKS.get(job_id)
    if task is not None and record.get("kind") in ("dock", "ingest"):
        # dock 走 task.cancel()；ingest 只置取消标志，让批量服务在分子边界收手，
        # 不写半成品。
        return record, task, record.get("kind") == "dock"
    if task is None:
        record = update_job(job_id, status="cancelled", finished_at=time.time())
    return record, None, False


async def request_cancel_async(job_id: str) -> dict[str, Any]:
    record, task, should_cancel = await asyncio.to_thread(_request_cancel_files, job_id)
    if should_cancel and task is not None:
        task.cancel()
    return record


def _remaining_ids(record: dict[str, Any]) -> list[str]:
    progress = record.get("progress") or {}
    remaining = progress.get("remaining_ids")
    if isinstance(remaining, list) and remaining:
        return [str(item) for item in remaining]
    completed = set(progress.get("completed_ids") or [])
    selected = [str(item) for item in progress.get("selected_ids") or []]
    return [item for item in selected if item not in completed]


def _tool_for(kind: str) -> Tool:
    """只保留 dock；ingest 已迁到 ``P/batch`` 服务，不构造旧 Tool 类。"""
    if kind == "dock":
        from .docking import DockTool

        return DockTool()
    raise ValueError(f"不认识的作业类型：{kind}")


def _ingest_attempt(record: dict[str, Any], *, retry: bool) -> dict[str, Any]:
    """为 retry/新尝试保留旧记录并清空当前 attempt（授权由新调用现给）。"""
    previous = record.get("attempt") or {}
    attempts = list(record.get("attempts") or [])
    if previous:
        attempts.append(previous)
    return {"attempt": None, "attempts": attempts}


async def resume(job_id: str, ledger: Any) -> ToolResult:
    record = await asyncio.to_thread(reconcile, await asyncio.to_thread(read_job, job_id))
    status = str(record.get("status") or "")
    if status not in RESUMABLE_STATUSES:
        return ToolResult(
            output=f"作业 {job_id} 当前是 {status}，只有 paused / partial / failed / cancelled 可以恢复。",
            failed=True,
        )
    kind = str(record.get("kind") or "")
    if kind == "dock":
        problem = await asyncio.to_thread(_verify_dock_inputs, record, ledger)
        if problem:
            return ToolResult(output=problem, failed=True)
        remaining = _remaining_ids(record)
        if not remaining:
            return ToolResult(
                output="作业没有记录剩余编号；用原参数重新提交一次 dock。", failed=True
            )
        params = dict(record.get("params") or {})
        params["only_ids"] = remaining
        params.pop("exclude_ids", None)
        params["offset"] = 0
        params["limit"] = min(len(remaining), 500)
        params.pop("force", None)
        _CANCEL.pop(job_id, None)
        await asyncio.to_thread(
            update_job, job_id, status="running", errors=[], cancel_requested=False
        )
        launch(job_id, _tool_for(kind), params, ledger)
        return ToolResult(
            output=(
                f"作业 {job_id} 已从剩余部分继续（后台执行）；"
                f"用 job(action=status, wait={int(MAX_STATUS_WAIT)}) 等结束或到期后再看。"
            ),
            meta={"job_id": job_id, "status": "running", "kind": kind},
        )
    if kind != "ingest":
        return ToolResult(output=f"不认识的作业类型：{kind}", failed=True)
    if not isinstance(ledger, SessionLedger):
        return ToolResult(
            output="恢复 ingest 作业需要会话登记表，但这次调用没有拿到。",
            failed=True,
        )
    # ingest：resume 只把上一次尝试的记录交给服务重核；新尝试编号与字段由服务生成/回写。
    _CANCEL.pop(job_id, None)
    updated = await asyncio.to_thread(
        update_job,
        job_id,
        status="running",
        errors=[],
        cancel_requested=False,
    )
    launch(
        job_id,
        _ingest_runner(updated, ledger=ledger, output_root=_ingest_root()),
        {"_resumed": True},
        ledger,
    )
    return ToolResult(
        output=(
            f"作业 {job_id} 已从剩余部分继续（后台执行）；"
            f"用 job(action=status, wait={int(MAX_STATUS_WAIT)}) 等结束或到期后再看。"
        ),
        meta={"job_id": job_id, "status": "running", "kind": kind},
    )


async def retry(job_id: str, ledger: Any) -> ToolResult:
    record = await asyncio.to_thread(reconcile, await asyncio.to_thread(read_job, job_id))
    status = str(record.get("status") or "")
    if status not in RESUMABLE_STATUSES:
        return ToolResult(
            output=f"作业 {job_id} 当前是 {status}，只有 paused / partial / failed / cancelled 可以重试。",
            failed=True,
        )
    kind = str(record.get("kind") or "")
    if kind == "dock":
        problem = await asyncio.to_thread(_verify_dock_inputs, record, ledger)
        if problem:
            return ToolResult(output=problem, failed=True)
        arguments = dict(record.get("params") or {})
        _CANCEL.pop(job_id, None)
        await asyncio.to_thread(
            update_job,
            job_id,
            status="running",
            errors=[],
            progress={},
            cancel_requested=False,
            result=None,
        )
        launch(job_id, _tool_for(kind), arguments, ledger)
        return ToolResult(
            output=(
                f"作业 {job_id} 已按原参数重试（后台执行）；"
                f"用 job(action=status, wait={int(MAX_STATUS_WAIT)}) 等结束或到期后再看。"
            ),
            meta={"job_id": job_id, "status": "running", "kind": kind},
        )
    if kind != "ingest":
        return ToolResult(output=f"不认识的作业类型：{kind}", failed=True)
    if not isinstance(ledger, SessionLedger):
        return ToolResult(
            output="重试 ingest 作业需要会话登记表，但这次调用没有拿到。",
            failed=True,
        )
    fields = _ingest_attempt(record, retry=True)
    _CANCEL.pop(job_id, None)
    updated = await asyncio.to_thread(
        update_job,
        job_id,
        status="running",
        errors=[],
        progress={},
        cancel_requested=False,
        result=None,
        **fields,
    )
    launch(
        job_id,
        _ingest_runner(updated, ledger=ledger, output_root=_ingest_root()),
        {"_retry": True},
        ledger,
    )
    return ToolResult(
        output=(
            f"作业 {job_id} 已按原参数重试（后台执行）；"
            f"用 job(action=status, wait={int(MAX_STATUS_WAIT)}) 等结束或到期后再看。"
        ),
        meta={"job_id": job_id, "status": "running", "kind": kind},
    )


def reconcile(record: dict[str, Any]) -> dict[str, Any]:
    """进程里已经没有对应任务时，把「运行中」改成 paused，避免永远显示在跑。"""
    job_id = str(record.get("job_id") or "")
    if (
        str(record.get("status") or "") in {"pending", "running", "cancelling"}
        and job_id not in _TASKS
    ):
        return update_job(
            job_id,
            status="paused",
            errors=["进程重启或任务已丢失，作业停在 paused；resume 可继续剩余部分。"],
        )
    return record


def reconcile_all() -> list[dict[str, Any]]:
    """启动时回收上一进程留下的「运行中」作业，避免界面与状态永远停在跑。"""
    return [reconcile(record) for record in list_jobs()]


def _brief_ids(ids: list[str], limit: int = 20) -> str:
    text = "、".join(ids[:limit])
    if len(ids) > limit:
        text += f"……（共 {len(ids)} 个）"
    return text


def _brief_failures(
    failures: list[dict[str, Any]], total: int, limit: int = 5
) -> str:
    lines = []
    for item in failures[:limit]:
        detail = str(item.get("detail") or item.get("reason") or "").strip()
        excerpt = " ".join(str(item.get("log_excerpt") or "").split())[:120]
        if excerpt and excerpt not in detail:
            detail = f"{detail}；{excerpt}"
        lines.append(f"  · {item.get('id')}：{detail}")
    rest = total - min(len(failures), limit)
    if rest > 0:
        lines.append(f"  · 还有 {rest} 条，完整记录见产物目录的 manifest.partial.json。")
    return "\n".join(lines)


def _status_signature(record: dict[str, Any]) -> str:
    """只跟踪作业状态与错误，不跟踪逐条进度。

    进度会在每个配体完成时变化；把它放进签名会让模型每次等待只拿到一个
    配体（约几秒）的结果，反复调用耗尽步骤，还会把这种返回误读成已经等待
    了很久。模型需要的是等到结束或状态变化，进度可以等等待到期后再看。
    """
    return json.dumps(
        {
            "status": record.get("status"),
            "errors": record.get("errors"),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )


async def wait_for_status(job_id: str, seconds: float) -> dict[str, Any]:
    """等作业状态变化或结束，最多等 `seconds` 秒；进度变化不提前返回。"""
    initial = _status_signature(
        await asyncio.to_thread(lambda: reconcile(read_job(job_id)))
    )
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        record = await asyncio.to_thread(lambda: reconcile(read_job(job_id)))
        if str(record.get("status") or "") not in ACTIVE_STATUSES:
            return record
        if _status_signature(record) != initial:
            return record
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return record
        await asyncio.sleep(min(0.5, remaining))


def _timing_text(record: dict[str, Any]) -> list[str]:
    """写出已运行时间与按当前吞吐估算的剩余时间。

    模型只能看到两次工具返回的进度差，却不知道中间真实过了多久；不给出
    墙钟时间与速度时，它会把「17/131」外推成十余小时。估算放在代码里，
    只用已落盘的 started_at 与 done，不靠模型心算。
    """
    started = record.get("started_at") or record.get("created_at")
    if not isinstance(started, (int, float)):
        return []
    now = time.time()
    finished = record.get("finished_at")
    end = float(finished) if isinstance(finished, (int, float)) else now
    elapsed = max(0.0, end - float(started))
    lines = [f"耗时：已运行 {elapsed:.0f} 秒（约 {elapsed / 60:.1f} 分钟）。"]
    if str(record.get("status") or "") not in ACTIVE_STATUSES:
        return lines
    progress = record.get("progress") or {}
    total = progress.get("total")
    done = progress.get("done")
    if not isinstance(total, int) or not isinstance(done, int) or total <= 0:
        return lines
    remaining = max(total - done, 0)
    if done <= 0 or elapsed <= 0:
        lines.append("还没有完成的条目，暂时无法估算剩余时间。")
        return lines
    rate = done / elapsed
    if remaining:
        lines.append(
            f"吞吐：平均 {rate:.2f} 个/秒；按此速度剩余 {remaining} 个约需 {remaining / rate:.0f} 秒。"
        )
    else:
        lines.append(f"吞吐：平均 {rate:.2f} 个/秒；条目已算完，正在收尾。")
    return lines


def _status_text(record: dict[str, Any]) -> str:
    progress = record.get("progress") or {}
    result = record.get("result") or {}
    lines = [
        f"作业 {record['job_id']}：{record['kind']}，状态 {record['status']}。"
    ]
    lines.extend(_timing_text(record))
    if progress:
        parts = [
            f"{key}={progress[key]}"
            for key in ("total", "done", "docked", "failed", "next_offset")
            if progress.get(key) not in (None, "", [])
        ]
        if parts:
            lines.append("进度：" + "，".join(parts) + "。")
        current = progress.get("current") or []
        if current:
            lines.append(f"正在算 {len(current)} 个：{_brief_ids(current, 10)}。")
        failures = progress.get("failures") or []
        failed_count = int(progress.get("failed") or len(failures) or 0)
        if failed_count:
            if failures:
                lines.append(
                    f"已失败 {failed_count} 条（单条失败不中断整批，其余继续跑）：\n"
                    + _brief_failures(failures, failed_count)
                )
            else:
                lines.append(
                    f"已失败 {failed_count} 条；明细未记录，完整记录见产物目录的 manifest.partial.json。"
                )
        remaining = progress.get("remaining_ids") or []
        if remaining:
            lines.append(f"未算 {len(remaining)} 个：{_brief_ids(remaining)}。")
    if result.get("handle"):
        lines.append(f"产物：{result['handle']}。")
    for error in (record.get("errors") or [])[:3]:
        lines.append(f"错误：{error}")
    if record["status"] in RESUMABLE_STATUSES:
        lines.append("可以 job(action=resume) 接着跑，或 job(action=retry) 按原参数重来。")
    if record["status"] in ACTIVE_STATUSES:
        lines.append(
            f"作业还在跑；继续等待用 job(action=status, wait={int(MAX_STATUS_WAIT)})，"
            "期间进度变化不会提前返回，只在结束、状态变化或等待到期时返回；"
            "按上面的已运行时间与预计剩余判断，不要连续立即轮询。"
        )
    return "\n".join(lines)


class JobTool(Tool):
    """查询、取消、重试与恢复后台批量作业。"""

    spec = ToolSpec(
        name="job",
        description=(
            "之前提交的后台对接或配体准备跑到哪了，能不能停或接着跑？\n"
            "输入：job_id 与 action；status 只看，cancel 停，retry 按原参数重来，"
            "resume 从记录的剩余部分继续。\n"
            "输出：状态、进度、产物 handle 与错误摘要；取消或恢复后给出下一步。\n"
            "边界：只服务 dock 与 ingest 两个后台作业；恢复前核对输入指纹，"
            "输入变了直接拒绝；不会因为 resume 而重复已经完成的分子。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "cancel", "retry", "resume"],
                    "description": "status 只看；cancel 停；retry 原参数重来；resume 从剩余部分继续",
                },
                "job_id": {
                    "type": "string",
                    "description": "提交时返回的作业编号",
                },
                "wait": {
                    "type": "number",
                    "description": (
                        f"status 等待秒数（默认 {DEFAULT_STATUS_WAIT:g}，0 立即返回，"
                        f"上限 {MAX_STATUS_WAIT:g}）"
                    ),
                },
            },
            "required": ["action", "job_id"],
            "additionalProperties": False,
        },
    )
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        action = str(arguments.get("action") or "").strip().lower()
        job_id = str(arguments.get("job_id") or "").strip()
        if action not in ("status", "cancel", "retry", "resume"):
            return ToolResult(
                output="action 只认 status / cancel / retry / resume。", failed=True
            )
        try:
            record = await asyncio.to_thread(read_job, job_id)
        except (OSError, ValueError) as error:
            return ToolResult(output=f"读不到作业 {job_id}：{error}", failed=True)

        if action == "status":
            wait = arguments.get("wait")
            if wait is None:
                seconds = DEFAULT_STATUS_WAIT
            elif isinstance(wait, bool) or not isinstance(wait, (int, float)):
                return ToolResult(output="wait 要写成秒数。", failed=True)
            else:
                seconds = float(wait)
                if not 0 <= seconds <= MAX_STATUS_WAIT:
                    return ToolResult(
                        output=(
                            f"wait 要在 0 到 {MAX_STATUS_WAIT:g} 秒之间（现在是 {wait}）。"
                        ),
                        failed=True,
                    )
            record = await asyncio.to_thread(reconcile, record)
            if seconds > 0 and str(record.get("status") or "") in ACTIVE_STATUSES:
                record = await wait_for_status(job_id, seconds)
            return ToolResult(output=_status_text(record), meta=dict(record))
        if action == "cancel":
            record = await request_cancel_async(job_id)
            if record.get("status") == "cancelled":
                text = f"作业 {job_id} 已取消；已完成的产物不受影响。"
            elif record.get("status") in FINAL_STATUSES:
                text = f"作业 {job_id} 已经是 {record['status']}，不需要再取消。"
            else:
                text = f"作业 {job_id} 已请求取消，正在收掉当前步骤；用 status 确认。"
            return ToolResult(output=text, meta=dict(record))
        ledger = arguments.get("ledger")
        if action == "resume":
            return await resume(job_id, ledger)
        return await retry(job_id, ledger)


def domain_tools() -> list[Tool]:
    return [JobTool()]
