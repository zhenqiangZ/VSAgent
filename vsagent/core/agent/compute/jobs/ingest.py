"""旧 ``ingest`` 作业执行壳（兼容别名保留；不构造旧 Tool 类）。

- ``run``：旧作业 ``kind="ingest"`` 在 compute worker 中的执行入口（兼容别名）。
- ``new_attempt`` / ``resume_arguments`` / ``merge_records`` / ``quality_summary``：
  首次、resume、retry 共用的参数与记录合并工具。
真正的扫描、转换、进度、取消与恢复都在 ``vsagent.core.preparation.batch``。
"""

from __future__ import annotations

import secrets
from typing import Any

from vsagent.core.preparation import batch


def new_attempt(record: dict[str, Any]) -> dict[str, Any]:
    """给新尝试分配编号（旧尝试记录保留，不覆盖）。"""
    return {"attempt_id": f"att-{secrets.token_hex(6)}"}


def job_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """把工具参数裁成作业参数（去掉调度/登记表字段）。"""
    return {
        key: value
        for key, value in arguments.items()
        if key not in ("background", "ledger")
    }


def resume_arguments(record: dict[str, Any], remaining: list[str] | None = None) -> dict[str, Any]:
    """恢复参数：仍是原参数，只把范围收窄到剩余记录。"""
    params = dict(record.get("params") or {})
    if remaining is not None:
        params["remaining_ids"] = list(remaining)
    return params


def merge_records(
    prior: list[dict[str, Any]], current: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """合并两次尝试的记录：同一 id 以新记录为准，顺序按首次出现。"""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for row in [*prior, *current]:
        key = str(row.get("id") or "")
        if key not in merged:
            order.append(key)
        merged[key] = row
    return [merged[key] for key in order]


def quality_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    return batch.quality_counts(records, selected=len(records))


def run(job: dict[str, Any], state: Any) -> None:
    """旧作业 ``kind="ingest"`` 的执行入口：转换与提交都委托 ``P/batch``。"""
    from pathlib import Path

    from vsagent.core.preparation import conversion

    source = Path(str(job.get("source") or (job.get("params") or {}).get("source") or ""))
    params = dict(job.get("params") or {})
    try:
        plan = batch.plan_batch(source, offset=params.get("offset"), limit=params.get("limit"))
    except (batch.BatchError, OSError) as error:
        state.emit({"event": "error", "reason": str(error)})
        return
    try:
        obabel_bin = conversion.resolve_obabel()
    except Exception as error:  # noqa: BLE001 - 依赖缺失或二进制不可用
        state.emit({"event": "error", "reason": str(error)})
        return
    obabel_version = conversion.obabel_version(obabel_bin)
    engine = batch.engine_versions(obabel_version)
    result = batch.run_directory_import(
        plan, obabel=obabel_bin, obabel_version=obabel_version
    )
    done_ids = {
        str(row.get("id") or "")
        for row in state.records
        if str(row.get("status") or "") == "ok"
    }
    selected_ids = [path.stem for path in plan.selected]
    for row in result.records:
        rid = str(row.get("id") or "")
        if row.get("status") == "ok" and rid in done_ids:
            continue
        if rid not in selected_ids:
            continue
        index = selected_ids.index(rid)
        state.set_current(index, {"id": rid, "index": index})
        state.record({**row, "index": index})
    if result.ok and result.manifest is not None:
        root = Path(str(job.get("target_root") or state.work_dir))
        name = str(job.get("name") or plan.source.name)
        target, _reused = batch.commit_directory_import(
            result, root=root, name=name, params=batch.batch_params(plan, engine)
        )
        state.emit({"event": "committed", "target": str(target)})


__all__ = [
    "job_arguments",
    "merge_records",
    "new_attempt",
    "quality_summary",
    "resume_arguments",
    "run",
]
