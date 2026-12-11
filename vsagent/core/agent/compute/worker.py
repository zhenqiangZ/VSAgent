from __future__ import annotations

import json
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from . import protocol


class WorkerState:
    def __init__(self, job: dict[str, Any], work_dir: Path) -> None:
        self.job = job
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.policy = protocol.normalize_policy(job.get("policy"))
        self.records = protocol.read_records(self.work_dir)
        self.done = protocol.terminal_map(self.records)
        raw_seed = int(job.get("seed") or 0)
        previous = protocol.read_progress(self.work_dir).get("effective_seed")
        if previous:
            self.effective_seed = int(previous)
        elif raw_seed == 0:
            self.effective_seed = secrets.randbelow(2_147_483_647) + 1
        else:
            self.effective_seed = raw_seed
        self._current: dict[str, Any] | None = None
        self._current_global: int | None = None
        self._write_progress(None)

    def path(self, *parts: str) -> Path:
        return self.work_dir.joinpath(*parts)

    def key(self, index: int, item: dict[str, Any]) -> tuple[int, str]:
        return (int(index), str(item.get("id") or ""))

    def is_done(self, index: int, item: dict[str, Any]) -> bool:
        return self.key(index, item) in self.done

    def set_current(self, index: int, item: dict[str, Any]) -> None:
        self._current_global = (
            int(item["global_index"]) if item.get("global_index") is not None else None
        )
        self._current = {
            "id": str(item.get("id") or ""),
            "index": int(index),
            "bucket": protocol.bucket_for(item, self.policy),
            "started_at": time.monotonic(),
            "timeout": protocol.timeout_for(item, self.policy),
        }
        self._write_progress(self._current)

    def record(self, record: dict[str, Any]) -> None:
        record.setdefault("index", int(record.get("index") or 0))
        if self._current_global is not None:
            record.setdefault("global_index", self._current_global)
        protocol.append_record(self.work_dir, record)
        self.records.append(record)
        status = str(record.get("status") or "")
        if status in protocol.TERMINAL_STATUSES:
            self.done[protocol.record_key(record)] = record
        self._current = None
        self._current_global = None
        self._write_progress(None)
        self.emit(
            {
                "event": "unit",
                "id": record.get("id"),
                "index": record.get("index"),
                "status": status,
            }
        )

    def emit(self, payload: dict[str, Any]) -> None:
        print(json.dumps(payload, ensure_ascii=False), flush=True)

    def _write_progress(self, current: dict[str, Any] | None) -> None:
        protocol.write_progress(
            self.work_dir,
            self.job,
            self.records,
            current=current,
            effective_seed=self.effective_seed,
        )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        raise SystemExit("用法：worker <job.json>")
    job_path = Path(args[0])
    job = protocol.read_json(job_path)
    if not isinstance(job, dict):
        raise SystemExit(f"读不出任务：{job_path}")
    work_dir = job_path.parent
    state = WorkerState(job, work_dir)
    state.emit(
        {
            "event": "started",
            "kind": job.get("kind"),
            "total": len(job.get("items") or []),
            "done": len(state.done),
        }
    )

    kind = str(job.get("kind") or "")
    if kind == "prepare_ligands":
        from .jobs.prepare import run as run_job
    elif kind == "conformers":
        from .jobs.conformers import run as run_job
    elif kind == "probe":
        from .jobs.probe import run as run_job
    else:
        raise SystemExit(f"不认识的计算任务：{kind}")

    run_job(job, state)
    counts = protocol.counts_from_records(state.records, len(job.get("items") or []))
    state.emit({"event": "finished", "counts": counts})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
