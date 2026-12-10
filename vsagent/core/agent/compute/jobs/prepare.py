from __future__ import annotations

import time
import traceback
from pathlib import Path
from typing import Any

from vsagent.core import atomic
from vsagent.core.agent.domain import ligand, products

from .. import protocol
from ..worker import WorkerState


def run(job: dict[str, Any], state: WorkerState) -> None:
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
                    quality=ligand.QUALITY_SKIPPED,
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
        cleaned = ligand.Cleaned(
            input_smiles=str(item.get("smiles") or ""),
            smiles=str(item.get("smiles") or ""),
            heavy_atoms=int(item.get("heavy_atoms") or 0),
            fragments_removed=0,
        )
        try:
            prepared = ligand.prepare_molecule(cleaned, seed=state.effective_seed)
        except ligand.EmbedError as error:
            state.record(
                _record(
                    index,
                    item,
                    status=protocol.TERMINAL_EMBED,
                    quality=ligand.QUALITY_FAILED,
                    error_kind=ligand.ERROR_MOLECULE,
                    error=str(error),
                    elapsed_ms=_elapsed(started),
                )
            )
            continue
        except ligand.MeekoError as error:
            state.record(
                _record(
                    index,
                    item,
                    status=protocol.TERMINAL_MEEKO,
                    quality=ligand.QUALITY_FAILED,
                    error_kind=ligand.ERROR_TOOL,
                    error=str(error),
                    elapsed_ms=_elapsed(started),
                )
            )
            continue
        except ligand.LigandError as error:
            state.record(
                _record(
                    index,
                    item,
                    status=protocol.TERMINAL_INVALID,
                    quality=ligand.QUALITY_FAILED,
                    error_kind=ligand.ERROR_FORMAT,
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
                    quality=ligand.QUALITY_FAILED,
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
                quality=ligand.QUALITY_OK,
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
