from __future__ import annotations

from pathlib import Path
from typing import Any

from vsagent.core.agent.domain import finetune

from .. import protocol
from ..worker import WorkerState


def run(job: dict[str, Any], state: WorkerState) -> None:
    directory = state.work_dir
    directory.mkdir(parents=True, exist_ok=True)
    cached = protocol.read_json(directory / "manifest.json", {}) or {}

    for index, item in enumerate(job.get("items") or []):
        if state.is_done(index, item):
            continue
        cid = str(item.get("id") or "")
        smiles = str(item.get("smiles") or "")
        known = cached.get(cid) or {}
        target = directory / f"{finetune._safe_name(cid)}.sdf"
        if known.get("smiles") == smiles and target.is_file():
            state.record(_record(index, item, protocol.TERMINAL_OK, str(target), ""))
            continue

        state.set_current(index, item)
        try:
            written = finetune.embed_conformer_one(item, directory, seed=state.effective_seed)
        except Exception as error:
            state.record(
                _record(
                    index,
                    item,
                    protocol.TERMINAL_FAILED,
                    "",
                    f"{type(error).__name__}: {error}",
                )
            )
            continue
        if written is None:
            state.record(
                _record(
                    index,
                    item,
                    protocol.TERMINAL_FAILED,
                    "",
                    "构象生成失败",
                )
            )
            continue
        state.record(_record(index, item, protocol.TERMINAL_OK, str(written), ""))

    manifest: dict[str, Any] = {}
    for record in state.records:
        if record.get("status") == protocol.TERMINAL_OK and record.get("sdf"):
            path = Path(str(record["sdf"]))
            manifest[str(record.get("id") or "")] = {
                "smiles": str(record.get("smiles") or ""),
                "file": path.name,
            }
    protocol.write_json(directory / "manifest.json", manifest)


def _record(
    index: int,
    item: dict[str, Any],
    status: str,
    sdf: str,
    error: str,
) -> dict[str, Any]:
    return {
        "id": str(item.get("id") or ""),
        "index": index,
        "smiles": str(item.get("smiles") or ""),
        "status": status,
        "quality_status": "ok" if status == protocol.TERMINAL_OK else "failed",
        "error_kind": "" if status == protocol.TERMINAL_OK else "molecule_error",
        "error": error,
        "sdf": sdf,
    }
