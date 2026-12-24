from __future__ import annotations

import time
import traceback
from pathlib import Path
from typing import Any

from vsagent.core import atomic
from vsagent.core.agent.domain import products
from vsagent.core.preparation import batch
from vsagent.core.preparation import ligand as prep

from .. import protocol
from ..worker import WorkerState

# 兼容别名：错误/质量常量只认 PR-01 与批量服务那一份，不在本模块另起。
ERROR_MOLECULE = batch.ERROR_MOLECULE
ERROR_FORMAT = batch.ERROR_FORMAT
ERROR_TOOL = batch.ERROR_TOOL
ERROR_ENVIRONMENT = batch.ERROR_ENVIRONMENT
ERROR_RESOURCE = batch.ERROR_RESOURCE
QUALITY_OK = batch.QUALITY_OK
QUALITY_DEGRADED = batch.QUALITY_DEGRADED
QUALITY_FAILED = batch.QUALITY_FAILED
QUALITY_SKIPPED = batch.QUALITY_SKIPPED
QUALITY_UNVERIFIED = batch.QUALITY_UNVERIFIED


def run(job: dict[str, Any], state: WorkerState) -> None:
    """作业类型 ``prepare_ligands``：逐分子调用 PR-01 的 prepare_molecule。

    本模块仍是 compute worker 的作业类型（不是旧 Tool 类）；转换实现、错误分类与
    质量常量来自 vsagent.core.preparation。
    """
    items = list(job.get("items") or [])
    used = _used_names(state.records)
    include_oversized = bool(state.policy.get("include_oversized"))

    target_dir = state.path(protocol.LIGANDS_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)

    for index, item in enumerate(items):
        if state.is_done(index, item):
            continue
        actual_heavy = _heavy_atoms(str(item.get("smiles") or ""))
        if actual_heavy is not None:
            # 源清单里的重原子数可能缺失或过期；按结构重算，确保超大分子一定进分桶。
            item["heavy_atoms"] = actual_heavy
        bucket = protocol.bucket_for(item, state.policy)
        if bucket == "oversized" and not include_oversized:
            state.record(
                _record(
                    index,
                    item,
                    status=protocol.TERMINAL_DEFERRED,
                    quality=QUALITY_SKIPPED,
                    error_kind="oversized",
                    error=(
                        f"{item.get('heavy_atoms') or 0} 个重原子，超过 "
                        f"{state.policy['complex_max_heavy_atoms']}；"
                        "默认推迟，include_oversized=true 时单独处理"
                    ),
                )
            )
            continue

        state.set_current(index, item)
        started = time.monotonic()
        cleaned = prep.Cleaned(
            input_smiles=str(item.get("smiles") or ""),
            smiles=str(item.get("smiles") or ""),
            heavy_atoms=int(item.get("heavy_atoms") or 0),
            fragments_removed=0,
        )
        try:
            prepared = prep.prepare_molecule(cleaned, seed=state.effective_seed)
        except prep.EmbedError as error:
            state.record(
                _record(
                    index,
                    item,
                    status=protocol.TERMINAL_EMBED,
                    quality=QUALITY_FAILED,
                    error_kind=ERROR_MOLECULE,
                    error=str(error),
                    elapsed_ms=_elapsed(started),
                )
            )
            continue
        except prep.MeekoError as error:
            state.record(
                _record(
                    index,
                    item,
                    status=protocol.TERMINAL_MEEKO,
                    quality=QUALITY_FAILED,
                    error_kind=ERROR_TOOL,
                    error=str(error),
                    elapsed_ms=_elapsed(started),
                )
            )
            continue
        except prep.LigandError as error:
            state.record(
                _record(
                    index,
                    item,
                    status=protocol.TERMINAL_INVALID,
                    quality=QUALITY_FAILED,
                    error_kind=ERROR_FORMAT,
                    error=str(error),
                    elapsed_ms=_elapsed(started),
                )
            )
            continue
        except Exception as error:
            state.record(
                _record(
                    index,
                    item,
                    status=protocol.TERMINAL_INTERNAL,
                    quality=QUALITY_FAILED,
                    error_kind="internal_error",
                    error=f"{type(error).__name__}: {error}\n{traceback.format_exc()}",
                    elapsed_ms=_elapsed(started),
                )
            )
            continue

        filename = _stem(item, used) + ".pdbqt"
        atomic.write_text(target_dir / filename, prepared.pdbqt, newline="")
        state.record(
            _record(
                index,
                item,
                status=protocol.TERMINAL_OK,
                quality=QUALITY_OK,
                error_kind="",
                error="",
                elapsed_ms=_elapsed(started),
                pdbqt=f"{protocol.LIGANDS_DIR}/{filename}",
                forcefield=prepared.forcefield,
                setups=prepared.setups,
                warnings=list(prepared.warnings),
            )
        )


def _heavy_atoms(smiles: str) -> int | None:
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    return int(mol.GetNumHeavyAtoms()) if mol is not None else None


def _record(
    index: int,
    item: dict[str, Any],
    *,
    status: str,
    quality: str,
    error_kind: str,
    error: str,
    elapsed_ms: int = 0,
    pdbqt: str = "",
    forcefield: str = "",
    setups: int = 0,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    ok = status == protocol.TERMINAL_OK
    return {
        "id": str(item.get("id") or ""),
        "index": index,
        "name": str(item.get("name") or ""),
        "smiles": str(item.get("smiles") or ""),
        "heavy_atoms": int(item.get("heavy_atoms") or 0),
        "source_index": int(item.get("source_index") or 0),
        "status": status,
        "route": "meeko" if ok else "",
        "conversion_status": "success" if ok else "failed",
        "pdbqt_usable": ok,
        "pose_pdb_exportable": "unknown",
        "quality_status": quality,
        "error_kind": error_kind,
        "pdbqt": pdbqt,
        "forcefield": forcefield,
        "setups": setups,
        "error": error,
        "warnings": list(warnings or []),
        "elapsed_ms": elapsed_ms,
    }


def _used_names(records: list[dict[str, Any]]) -> set[str]:
    used: set[str] = set()
    for record in records:
        value = str(record.get("pdbqt") or "")
        if value:
            used.add(Path(value).stem.lower())
    return used


def _stem(item: dict[str, Any], used: set[str]) -> str:
    base = products.safe_stem(str(item.get("id") or item.get("name") or "ligand"))
    candidate = base
    index = 2
    while candidate.lower() in used:
        candidate = f"{base}-{index}"
        index += 1
    used.add(candidate.lower())
    return candidate


def _elapsed(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
