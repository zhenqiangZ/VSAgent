from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

from vsagent.core import atomic

SCHEMA_VERSION = 1
JOB_FILE = "job.json"
PROGRESS_FILE = "progress.json"
RECORDS_FILE = "records.jsonl"
RESULT_FILE = "result.json"
LIGANDS_DIR = "ligands"

TERMINAL_OK = "ok"
TERMINAL_DEFERRED = "deferred"
TERMINAL_TIMEOUT = "timeout"
TERMINAL_FAILED = "failed"
TERMINAL_EMBED = "embed_failed"
TERMINAL_MEEKO = "meeko_failed"
TERMINAL_INVALID = "invalid"
TERMINAL_INTERNAL = "internal_error"

TERMINAL_STATUSES = frozenset(
    {
        TERMINAL_OK,
        TERMINAL_DEFERRED,
        TERMINAL_TIMEOUT,
        TERMINAL_FAILED,
        TERMINAL_EMBED,
        TERMINAL_MEEKO,
        TERMINAL_INVALID,
        TERMINAL_INTERNAL,
    }
)
FAILED_STATUSES = frozenset(
    {
        TERMINAL_TIMEOUT,
        TERMINAL_FAILED,
        TERMINAL_EMBED,
        TERMINAL_MEEKO,
        TERMINAL_INVALID,
        TERMINAL_INTERNAL,
    }
)

DEFAULT_POLICY: dict[str, Any] = {
    "normal_timeout_s": 60.0,
    "complex_timeout_s": 300.0,
    "oversized_timeout_s": 900.0,
    "normal_max_heavy_atoms": 100,
    "complex_max_heavy_atoms": 200,
    "normal_max_rotatable": 50,
    "complex_max_rotatable": 75,
    "include_oversized": False,
}


def normalize_policy(policy: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_POLICY)
    if policy:
        merged.update({key: value for key, value in policy.items() if value is not None})
    return merged


def bucket_for(item: dict[str, Any], policy: dict[str, Any]) -> str:
    heavy = _as_int(item.get("heavy_atoms"))
    rotatable = _as_int(item.get("rotatable"))
    if heavy > int(policy["complex_max_heavy_atoms"]) or (
        rotatable and rotatable > int(policy["complex_max_rotatable"])
    ):
        return "oversized"
    if heavy > int(policy["normal_max_heavy_atoms"]) or (
        rotatable and rotatable > int(policy["normal_max_rotatable"])
    ):
        return "complex"
    return "normal"


def timeout_for(item: dict[str, Any], policy: dict[str, Any]) -> float:
    bucket = bucket_for(item, policy)
    if bucket == "oversized":
        return float(policy["oversized_timeout_s"])
    if bucket == "complex":
        return float(policy["complex_timeout_s"])
    return float(policy["normal_timeout_s"])


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def write_json(path: Path, payload: Any) -> None:
    atomic.write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2),
        newline="\n",
    )


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def append_record(work_dir: Path, record: dict[str, Any]) -> None:
    path = Path(work_dir) / RECORDS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=False)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_records(work_dir: Path) -> list[dict[str, Any]]:
    path = Path(work_dir) / RECORDS_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            # 进程被杀时最后一行可能只写了一半；丢掉这一行，续跑时重做该分子。
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def write_records(work_dir: Path, records: Sequence[dict[str, Any]]) -> None:
    text = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=False) + "\n"
        for record in records
    )
    atomic.write_text(Path(work_dir) / RECORDS_FILE, text, newline="\n")


def record_key(record: dict[str, Any]) -> tuple[int, str]:
    return (_as_int(record.get("index")), str(record.get("id") or ""))


def terminal_map(records: Iterable[dict[str, Any]]) -> dict[tuple[int, str], dict[str, Any]]:
    done: dict[tuple[int, str], dict[str, Any]] = {}
    for record in records:
        if str(record.get("status") or "") in TERMINAL_STATUSES:
            done[record_key(record)] = record
    return done


def counts_from_records(records: Sequence[dict[str, Any]], total: int) -> dict[str, int]:
    done = len(terminal_map(records))
    prepared = sum(1 for record in records if record.get("status") == TERMINAL_OK)
    deferred = sum(1 for record in records if record.get("status") == TERMINAL_DEFERRED)
    failed = sum(
        1 for record in records if str(record.get("status") or "") in FAILED_STATUSES
    )
    return {
        "total": total,
        "done": done,
        "prepared": prepared,
        "deferred": deferred,
        "failed": failed,
        "remaining": max(total - done, 0),
    }


def write_progress(
    work_dir: Path,
    job: dict[str, Any],
    records: Sequence[dict[str, Any]],
    *,
    current: dict[str, Any] | None,
    effective_seed: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    total = len(job.get("items") or [])
    counts = counts_from_records(records, total)
    payload = {
        "schema": SCHEMA_VERSION,
        "kind": str(job.get("kind") or ""),
        "job_id": str(job.get("job_id") or ""),
        "params_fingerprint": str(job.get("params_fingerprint") or ""),
        "effective_seed": int(effective_seed),
        "counts": counts,
        "current": current,
        "updated_at": time.time(),
    }
    if extra:
        payload.update(extra)
    write_json(Path(work_dir) / PROGRESS_FILE, payload)
    return payload


def read_progress(work_dir: Path) -> dict[str, Any]:
    return read_json(Path(work_dir) / PROGRESS_FILE, {}) or {}


def all_terminal(job: dict[str, Any], records: Sequence[dict[str, Any]]) -> bool:
    done = terminal_map(records)
    for index, item in enumerate(job.get("items") or []):
        if (int(index), str(item.get("id") or "")) not in done:
            return False
    return True
