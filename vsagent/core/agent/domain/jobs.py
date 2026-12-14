"""长任务的轻量作业记录：只服务 `dock` 与 `ingest` 两条批量路径。

作业状态写在本机 JSON 文件里，进程重启后还能读到最后一次进度；正在运行的
任务只在当前进程里有一份 `asyncio.Task`，重启后没有对应任务，读到时按中断
处理，由 `resume` 接着跑剩余部分。

这里不引入通用批处理平台：作业只有四种动作，参数就是原工具的参数，恢复时
再调一次原工具，靠 `only_ids` 或 `offset` 收窄到未完成部分。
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

from ..tools import Tool, ToolResult, ToolSpec
from . import products

ACTIVE_STATUSES = frozenset({"pending", "running", "cancelling"})
RESUMABLE_STATUSES = frozenset({"paused", "partial", "failed", "cancelled"})
FINAL_STATUSES = frozenset({"done", "partial", "failed", "cancelled"})

_CURRENT = contextvars.ContextVar("vsagent_job_id", default="")
_TASKS: dict[str, asyncio.Task[Any]] = {}
_CANCEL: dict[str, threading.Event] = {}
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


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
    jobs_dir().mkdir(parents=True, exist_ok=True)
    products.write_json_atomic(job_path(str(record["job_id"])), record)


def update_job(job_id: str, **fields: Any) -> dict[str, Any]:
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


async def _run_job(job_id: str, tool: Tool, arguments: dict[str, Any], context: Any) -> None:
    token = _CURRENT.set(job_id)
    try:
        update_job(job_id, status="running", started_at=time.time())
        try:
            result = await tool.execute(arguments, context=context)
        except asyncio.CancelledError:
            update_job(job_id, status="cancelled", finished_at=time.time())
            raise
        except Exception as error:  # noqa: BLE001 - 后台任务失败要落在记录里
            update_job(
                job_id,
                status="failed",
                errors=[f"{type(error).__name__}：{error}"],
                finished_at=time.time(),
            )
            return
        finish_from_result(job_id, result)
    finally:
        _CURRENT.reset(token)


def launch(
    job_id: str, tool: Tool, arguments: dict[str, Any], context: Any
) -> asyncio.Task[Any]:
    task = asyncio.create_task(_run_job(job_id, tool, arguments, context))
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
        duplicate = active_duplicate(kind, fingerprint)
        if duplicate is not None:
            job_id = str(duplicate["job_id"])
            hint = "；确实要再跑一遍时带 force=true" if kind == "dock" else ""
            return ToolResult(
                output=(
                    f"{kind} 作业 {job_id} 已在跑，参数与这次完全相同，不再另起一份。"
                    f"用 job(action=status, job_id={job_id}) 看进度{hint}。"
                ),
                meta={
                    "job_id": job_id,
                    "status": str(duplicate.get("status") or ""),
                    "kind": kind,
                    "duplicate": True,
                },
            )
    record = create_job(kind, fingerprint, inputs, params)
    job_id = str(record["job_id"])
    launch(job_id, tool, params, arguments.get("ledger"))
    return ToolResult(
        output=(
            f"已提交 {kind} 作业 {job_id}（后台执行）。"
            f"用 job(action=status, job_id={job_id}) 查看进度；"
            f"取消用 job(action=cancel, job_id={job_id})。"
        ),
        meta={"job_id": job_id, "status": "running", "kind": kind, "background": True},
    )


def request_cancel(job_id: str) -> dict[str, Any]:
    record = read_job(job_id)
    if record.get("status") in FINAL_STATUSES:
        return record
    cancel_event(job_id).set()
    record = update_job(job_id, status="cancelling", cancel_requested=True)
    task = _TASKS.get(job_id)
    if task is not None and record.get("kind") == "dock":
        task.cancel()
    elif task is None:
        record = update_job(job_id, status="cancelled", finished_at=time.time())
    return record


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


def _verify_ingest_inputs(record: dict[str, Any]) -> str:
    inputs = record.get("inputs") or {}
    source = Path(str(inputs.get("source") or ""))
    if not source.is_dir():
        return f"源目录不在了：{source}。"
    count = len([path for path in source.iterdir() if path.suffix.lower() == ".pdb"])
    expected = inputs.get("file_count")
    if isinstance(expected, int) and count != expected:
        return f"源目录从 {expected} 个 PDB 变成 {count} 个，输入已变，不能恢复。"
    return ""


def _remaining_ids(record: dict[str, Any]) -> list[str]:
    progress = record.get("progress") or {}
    remaining = progress.get("remaining_ids")
    if isinstance(remaining, list) and remaining:
        return [str(item) for item in remaining]
    completed = set(progress.get("completed_ids") or [])
    selected = [str(item) for item in progress.get("selected_ids") or []]
    return [item for item in selected if item not in completed]


def _tool_for(kind: str) -> Tool:
    if kind == "dock":
        from .docking import DockTool

        return DockTool()
    if kind == "ingest":
        from .ligand import IngestLigandDirectoryTool

        return IngestLigandDirectoryTool()
    raise ValueError(f"不认识的作业类型：{kind}")


def _resume_arguments(record: dict[str, Any]) -> tuple[dict[str, Any], str]:
    kind = str(record.get("kind") or "")
    params = dict(record.get("params") or {})
    if kind == "dock":
        remaining = _remaining_ids(record)
        if not remaining:
            return {}, "作业没有记录剩余编号；用原参数重新提交一次 dock。"
        params["only_ids"] = remaining
        params.pop("exclude_ids", None)
        params["offset"] = 0
        params["limit"] = min(len(remaining), 500)
        params.pop("force", None)
        return params, ""
    progress = record.get("progress") or {}
    next_offset = progress.get("next_offset")
    if not isinstance(next_offset, int):
        return params, ""
    original_offset = int(params.get("offset") or 0)
    original_limit = int(params.get("limit") or 0)
    touched = next_offset - original_offset
    params["offset"] = next_offset
    if original_limit:
        params["limit"] = max(original_limit - max(touched, 0), 1)
    return params, ""


async def resume(job_id: str, ledger: Any) -> ToolResult:
    record = reconcile(read_job(job_id))
    status = str(record.get("status") or "")
    if status not in RESUMABLE_STATUSES:
        return ToolResult(
            output=f"作业 {job_id} 当前是 {status}，只有 paused / partial / failed / cancelled 可以恢复。",
            failed=True,
        )
    kind = str(record.get("kind") or "")
    problem = _verify_dock_inputs(record, ledger) if kind == "dock" else _verify_ingest_inputs(record)
    if problem:
        return ToolResult(output=problem, failed=True)
    arguments, problem = _resume_arguments(record)
    if problem:
        return ToolResult(output=problem, failed=True)
    _CANCEL.pop(job_id, None)
    update_job(job_id, status="running", errors=[], cancel_requested=False)
    tool = _tool_for(kind)
    launch(job_id, tool, arguments, ledger)
    return ToolResult(
        output=f"作业 {job_id} 已从剩余部分继续（后台执行）；用 job(action=status) 查看。",
        meta={"job_id": job_id, "status": "running", "kind": kind},
    )


async def retry(job_id: str, ledger: Any) -> ToolResult:
    record = reconcile(read_job(job_id))
    status = str(record.get("status") or "")
    if status not in RESUMABLE_STATUSES:
        return ToolResult(
            output=f"作业 {job_id} 当前是 {status}，只有 paused / partial / failed / cancelled 可以重试。",
            failed=True,
        )
    kind = str(record.get("kind") or "")
    problem = _verify_dock_inputs(record, ledger) if kind == "dock" else _verify_ingest_inputs(record)
    if problem:
        return ToolResult(output=problem, failed=True)
    arguments = dict(record.get("params") or {})
    _CANCEL.pop(job_id, None)
    update_job(
        job_id,
        status="running",
        errors=[],
        progress={},
        cancel_requested=False,
        result=None,
    )
    tool = _tool_for(kind)
    launch(job_id, tool, arguments, ledger)
    return ToolResult(
        output=f"作业 {job_id} 已按原参数重试（后台执行）；用 job(action=status) 查看。",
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


def _status_text(record: dict[str, Any]) -> str:
    progress = record.get("progress") or {}
    result = record.get("result") or {}
    lines = [
        f"作业 {record['job_id']}：{record['kind']}，状态 {record['status']}。"
    ]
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
                    "description": "提交时返回的作业编号，如 dock-1a2b3c4d5e6f-ab12cd",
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
            record = read_job(job_id)
        except (OSError, ValueError) as error:
            return ToolResult(output=f"读不到作业 {job_id}：{error}", failed=True)

        if action == "status":
            record = reconcile(record)
            return ToolResult(output=_status_text(record), meta=dict(record))
        if action == "cancel":
            record = request_cancel(job_id)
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
