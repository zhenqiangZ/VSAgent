from __future__ import annotations

import time
from typing import Any

from .. import protocol
from ..worker import WorkerState


def run(job: dict[str, Any], state: WorkerState) -> None:
    for index, item in enumerate(job.get("items") or []):
        if state.is_done(index, item):
            continue
        state.set_current(index, item)
        time.sleep(float(item.get("sleep") or 0.0))
        if item.get("fail"):
            state.record(
                {
                    "id": str(item.get("id") or ""),
                    "index": index,
                    "status": protocol.TERMINAL_FAILED,
                    "quality_status": "failed",
                    "error_kind": "probe",
                    "error": "probe failure",
                }
            )
            continue
        state.record(
            {
                "id": str(item.get("id") or ""),
                "index": index,
                "status": protocol.TERMINAL_OK,
                "quality_status": "ok",
                "error_kind": "",
                "error": "",
            }
        )
