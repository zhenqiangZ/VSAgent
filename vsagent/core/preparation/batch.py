"""批量制备服务（PR-02A）：目录导入、逐分子进度、取消与恢复。

不依赖任何 Tool 类、会话登记表或模型装配；首次执行、后台作业、resume 与 retry
调用同一套实现。落盘位置与参数由调用方给出；本模块不读 HOME、不写登记表。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from .. import atomic
from . import conversion
from .types import DependencyError

# 目录导入服务的参数边界（常量只此一份）。
DEFAULT_INGEST_LIMIT = 500
MAX_INGEST_LIMIT = 5_000
INGEST_WORKERS = min(8, os.cpu_count() or 1)
# 批量熔断：连续这么多条都是工具或环境错误时暂停整批，其余记「未尝试」。
INGEST_BREAKER_THRESHOLD = 5
BREAKER_KINDS = frozenset({conversion.ERROR_TOOL, conversion.ERROR_ENVIRONMENT})
# 质量口径（清单、计数、登记元数据共用这一份；由旧工具常量迁入并再导出）。
QUALITY_OK = "ok"
QUALITY_DEGRADED = "degraded"
QUALITY_FAILED = "failed"
QUALITY_SKIPPED = "skipped"
QUALITY_UNVERIFIED = "unverified"
QUALITY_STATUSES: tuple[str, ...] = (
    QUALITY_OK,
    QUALITY_DEGRADED,
    QUALITY_FAILED,
    QUALITY_SKIPPED,
    QUALITY_UNVERIFIED,
)
ERROR_MOLECULE = conversion.ERROR_MOLECULE
ERROR_FORMAT = conversion.ERROR_FORMAT
ERROR_TOOL = conversion.ERROR_TOOL
ERROR_ENVIRONMENT = conversion.ERROR_ENVIRONMENT
ERROR_RESOURCE = conversion.ERROR_RESOURCE
QUALITY_NORMAL = conversion.QUALITY_NORMAL

MANIFEST_FILE = "manifest.json"
PARAMS_FILE = "params.json"
PDBQT_DIR = "ligands"
ATTEMPT_FILE = "attempt.json"
CONVERSION_METHOD = "obabel-mol2-meeko+fallback"
PDB_SUFFIX = ".pdb"
# 会改变转换结果的方法/引擎版本键；任一变化即拒绝旧进度。
METHOD_KEYS: tuple[str, ...] = ("conversion", "obabel", "rdkit", "meeko")
MAX_PRODUCT_TRIES = 1000
_UNSAFE_STEM = re.compile(r"[^A-Za-z0-9._-]+")


def fingerprint_parts(*parts: object, length: int = 16) -> str:
    """与登记层同口径的参数指纹（仅用标准库，不引入登记表模块）。"""
    payload = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:length]


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_text(path: Path, text: str) -> None:
    atomic.write_text(Path(path), text, newline="")


def _write_json(path: Path, payload: Any) -> None:
    _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def safe_stem(text: str, *, fallback: str = "product") -> str:
    stem = _UNSAFE_STEM.sub("_", str(text)).strip("._-")
    return stem[:64] or fallback


def _has_product(directory: Path, required: Sequence[str]) -> bool:
    return all((directory / name).is_file() for name in required)


def content_dir(
    root: Path, stem: str, params: dict[str, Any], required: Sequence[str]
) -> tuple[Path, bool]:
    """内容寻址产物目录（与登记层 ``content_dir`` 同名同口径）。"""
    root = Path(root)
    digest = fingerprint_parts(params, length=8)
    base = f"{safe_stem(stem)}-{digest}"
    index = 1
    while True:
        name = base if index == 1 else f"{base}-{index}"
        candidate = root / name
        if not candidate.exists():
            root.mkdir(parents=True, exist_ok=True)
            return candidate, False
        if (
            candidate.is_dir()
            and _read_params(candidate) == params
            and _has_product(candidate, required)
        ):
            return candidate, True
        index += 1
        if index > MAX_PRODUCT_TRIES:
            raise OSError(
                f"同名产物目录已经超过 {MAX_PRODUCT_TRIES} 个（{root}），"
                "先清理旧产物或换一个 stem"
            )


def _read_params(directory: Path) -> Any:
    try:
        return _read_json(directory / PARAMS_FILE)
    except (OSError, json.JSONDecodeError):
        return object()


class BatchError(ValueError):
    """批量参数或输入校验失败；调用方转成可读拒绝理由。"""


@dataclass
class BatchResult:
    """一次目录导入的结果（不碰登记表）。"""

    ok: bool = False
    cancelled: bool = False
    environment_blocked: bool = False
    preflight_error: str = ""
    preflight_kind: str = ""
    records: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, Any] = field(default_factory=dict)
    manifest: dict[str, Any] | None = None
    problem: str = ""
    pdbqt_files: list[tuple[str, str]] = field(default_factory=list, repr=False)


def scan_directory(source: Path) -> tuple[list[Path], int]:
    """目录里的 .pdb，按文件名排序；跳过符号链接与子目录。委托 PR-01。"""
    return conversion.pdb_sources(Path(source))


def ingest_limit(value: Any) -> int:
    if value is None:
        return DEFAULT_INGEST_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise BatchError("参数 limit 应当是整数")
    if not 1 <= value <= MAX_INGEST_LIMIT:
        raise BatchError(f"limit 要在 1 到 {MAX_INGEST_LIMIT} 之间（现在是 {value}）")
    return value


def ingest_offset(value: Any, total: int) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise BatchError("参数 offset 应当是整数")
    if value < 0:
        raise BatchError("参数 offset 不能是负数")
    if value >= total:
        raise BatchError(f"offset 超出范围：目录里只有 {total} 个 PDB（现在 offset={value}）")
    return value


def _source_key(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def listing_sha256(paths: Sequence[Path], root: Path) -> str:
    digest = hashlib.sha256()
    for path in paths:
        digest.update(_source_key(path, root).encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def selected_sha256(paths: Sequence[Path], root: Path) -> str:
    digest = hashlib.sha256()
    for path in paths:
        digest.update(_source_key(path, root).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


@dataclass(frozen=True)
class BatchPlan:
    source: Path
    paths: tuple[Path, ...]
    skipped: int
    offset: int
    limit: int
    selected: tuple[Path, ...]
    remaining: int
    listing_hash: str
    source_hash: str

    @property
    def next_offset(self) -> int:
        return self.offset + len(self.selected)


def plan_batch(source: Path, *, offset: Any = None, limit: Any = None) -> BatchPlan:
    """读取目录并固定本批范围与输入指纹（offset/limit 校验在此）。"""
    source = Path(source)
    paths, skipped = scan_directory(source)
    if not paths:
        raise BatchError(
            f"目录里没有 .pdb 文件：{source}。已有 .pdbqt 配体库请整理后通过 register_product 登记。"
        )
    lim = ingest_limit(limit)
    off = ingest_offset(offset, len(paths))
    selected = tuple(paths[off : off + lim])
    remaining = max(len(paths) - off - len(selected), 0)
    return BatchPlan(
        source=source,
        paths=tuple(paths),
        skipped=skipped,
        offset=off,
        limit=lim,
        selected=selected,
        remaining=remaining,
        listing_hash=listing_sha256(paths, source),
        source_hash=selected_sha256(selected, source),
    )


def rdkit_version() -> str:
    from rdkit import rdBase

    return str(rdBase.rdkitVersion)


def meeko_version() -> str:
    try:
        from importlib.metadata import version

        return version("meeko")
    except Exception:  # noqa: BLE001 - 版本读不出不影响转换
        return "unknown"


def engine_versions(obabel_version: str) -> dict[str, str]:
    return {
        "obabel": obabel_version,
        "rdkit": rdkit_version(),
        "meeko": meeko_version(),
        "conversion": CONVERSION_METHOD,
    }


def batch_params(plan: BatchPlan, engine: dict[str, str]) -> dict[str, Any]:
    return {
        "source_format": "pdb-dir",
        "listing_sha256": plan.listing_hash,
        "source_sha256": plan.source_hash,
        "offset": plan.offset,
        "limit": plan.limit,
        "conversion": CONVERSION_METHOD,
        "obabel": engine.get("obabel", "unknown"),
        "rdkit": engine.get("rdkit", "unknown"),
        "meeko": engine.get("meeko", "unknown"),
    }


def quality_counts(records: Sequence[dict[str, Any]], *, selected: int) -> dict[str, Any]:
    """按质量状态汇总。`pdbqt_usable_rate` 以本次选中的条数为分母：
    降级产物仍能对接，所以算可用；「失败」与「未尝试」都不算。"""
    statuses = [str(row.get("quality_status") or "") for row in records]
    degraded_ids = [
        str(row.get("id") or "")
        for row in records
        if row.get("quality_status") == QUALITY_DEGRADED
    ]
    ok = statuses.count(QUALITY_OK)
    usable = ok + len(degraded_ids)
    return {
        "ok": ok,
        "degraded": len(degraded_ids),
        "degraded_ids": degraded_ids,
        "skipped": statuses.count(QUALITY_SKIPPED),
        "unverified": statuses.count(QUALITY_UNVERIFIED),
        "pdbqt_usable_rate": round(usable / selected, 4) if selected else 0.0,
    }
def _not_attempted(path: Path) -> dict[str, Any]:
    return {
        "id": path.stem,
        "name": path.stem,
        "source": path.name,
        "status": "skipped",
        "route": "",
        "quality": "",
        "conversion_status": "not_attempted",
        "pdbqt_usable": False,
        "pose_pdb_exportable": "unknown",
        "quality_status": QUALITY_SKIPPED,
        "error_kind": "",
        "heavy_atoms": 0,
        "pdbqt": "",
        "error": "批次因连续环境或工具错误暂停，本分子没有尝试",
        "warnings": [],
    }


def _record_for(
    path: Path, outcome: tuple[Path, conversion.PdbConversion | None, str, str]
) -> dict[str, Any]:
    _, result, error, error_kind = outcome
    if result is None:
        return {
            "id": path.stem,
            "name": path.stem,
            "source": path.name,
            "status": "failed",
            "route": "",
            "quality": "",
            "conversion_status": "failed",
            "pdbqt_usable": False,
            "pose_pdb_exportable": "unknown",
            "quality_status": QUALITY_FAILED,
            "error_kind": error_kind,
            "heavy_atoms": 0,
            "pdbqt": "",
            "error": error,
            "warnings": [],
        }
    degraded = result.quality == QUALITY_DEGRADED or result.route == "obabel"
    filename = f"{path.stem}.pdbqt"
    return {
        "id": path.stem,
        "name": path.stem,
        "source": path.name,
        "status": "ok",
        "route": result.route,
        "quality": result.quality,
        "conversion_status": "success",
        "pdbqt_usable": True,
        "pose_pdb_exportable": "unknown",
        "quality_status": QUALITY_DEGRADED if degraded else QUALITY_OK,
        "error_kind": "",
        "heavy_atoms": result.heavy_atoms,
        "pdbqt": f"{PDBQT_DIR}/{filename}",
        "error": "",
        "warnings": list(result.warnings),
    }


def _convert_one(
    path: Path, *, obabel: str, workdir: Path
) -> tuple[Path, conversion.PdbConversion | None, str, str]:
    try:
        converted = conversion.convert_pdb(path, obabel=obabel, workdir=workdir, route="auto")
        return path, converted, "", ""
    except conversion.PdbConversionError as error:
        return path, None, str(error), str(getattr(error, "kind", ERROR_MOLECULE))
    except OSError as error:
        return path, None, f"读文件失败（{type(error).__name__}：{error}）", ERROR_ENVIRONMENT


def _prepared_manifest(
    *,
    tool: str,
    source: dict[str, Any],
    engine: dict[str, str],
    counts: dict[str, Any],
    params: dict[str, Any],
    records: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    from ..agent.state.ledger import fingerprint_parts

    return {
        "schema_version": 1,
        "kind": "ligandset",
        "stage": "prepared",
        "tool": tool,
        "source": source,
        "engine": engine,
        "params": params,
        "params_fingerprint": fingerprint_parts(params, length=16),
        "counts": counts,
        "records": list(records),
    }


def reusable_manifest(target: Path) -> dict[str, Any] | None:
    pdbqt_dir = target / PDBQT_DIR
    manifest_path = target / MANIFEST_FILE
    if not pdbqt_dir.is_dir() or not manifest_path.is_file():
        return None
    if not any(pdbqt_dir.glob("*.pdbqt")):
        return None
    try:
        value = _read_json(manifest_path)
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def write_progress(work_dir: Path, payload: dict[str, Any]) -> None:
    _write_json(Path(work_dir) / "progress.json", payload)


def read_progress(work_dir: Path) -> dict[str, Any]:
    try:
        value = _read_json(Path(work_dir) / "progress.json")
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def with_selected(plan: BatchPlan, selected: Sequence[Path]) -> BatchPlan:
    """恢复时把计划收窄到剩余记录（offset/limit/剩余/指纹随之重新计算）。"""
    chosen = tuple(selected)
    return BatchPlan(
        source=plan.source,
        paths=plan.paths,
        skipped=plan.skipped,
        offset=plan.offset,
        limit=len(chosen),
        selected=chosen,
        remaining=max(len(plan.paths) - plan.offset - len(chosen), 0),
        listing_hash=plan.listing_hash,
        source_hash=selected_sha256(chosen, plan.source),
    )
def run_directory_import(
    plan: BatchPlan,
    *,
    obabel: str,
    obabel_version: str,
    progress_path: Path | None = None,
    progress_base: dict[str, Any] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    on_record: Callable[[dict[str, Any]], None] | None = None,
    workers: int | None = None,
    staging_dir: Path | None = None,
) -> BatchResult:
    """执行目录导入（不写产物目录、不登记）。

    本批实际执行 ``plan.selected``；恢复时调用方先用 ``resume_record`` 裁掉已完成
    且输出校验通过的记录，再用 ``with_selected`` 构造剩余计划。

    给了 ``staging_dir`` 时，每条成功的 PDBQT 立即原子写入暂存目录（保持
    ``ligands/<id>.pdbqt`` 相对路径），逐条回调 ``on_record`` 供调用方保存尝试
    记录；进程中断后下一次尝试可直接复用这些已完成输出。正式产物目录仍由
    调用方在整批完成后经 ``commit_directory_import`` 原子提交。
    """
    import tempfile

    selected = list(plan.selected)
    total = len(selected)
    progress_path = Path(progress_path) if progress_path is not None else None
    stage = Path(staging_dir) if staging_dir is not None else None
    base = dict(progress_base or {})

    def report(attempted: int) -> None:
        payload: dict[str, Any] = {
            "total": total,
            "done": attempted,
            "offset": plan.offset,
            "next_offset": plan.offset + attempted,
            "remaining_ids": [path.stem for path in selected[attempted:]],
        }
        payload.update(base)
        if progress_path is not None:
            write_progress(progress_path, payload)
        if on_progress is not None:
            on_progress(payload)

    report(0)
    pool_workers = max(1, int(workers if workers is not None else INGEST_WORKERS))
    with tempfile.TemporaryDirectory(prefix="vsagent-ingest-") as temp_dir:
        workdir = Path(temp_dir)
        preflight_error, preflight_kind = conversion.preflight_conversion(
            obabel, obabel_version, selected[0], workdir
        )
        if preflight_error and preflight_kind in BREAKER_KINDS:
            return BatchResult(
                environment_blocked=True,
                preflight_error=preflight_error,
                preflight_kind=preflight_kind,
                counts={
                    "input": len(plan.paths),
                    "selected": total,
                    "offset": plan.offset,
                    "prepared": 0,
                    "via_meeko": 0,
                    "via_obabel": 0,
                    "failed": 0,
                    "remaining": plan.remaining,
                    "next_offset": plan.offset,
                    "not_attempted": total,
                },
                records=[_not_attempted(path) for path in selected],
            )
        records: list[dict[str, Any]] = []
        prepared_files: list[tuple[str, str]] = []
        via_meeko = 0
        via_obabel = 0
        failed = 0
        consecutive = 0
        attempted = 0
        cancelled = False
        paused = False
        with ThreadPoolExecutor(max_workers=pool_workers) as pool:
            while attempted < total:
                if should_cancel is not None and should_cancel():
                    cancelled = True
                    break
                chunk = selected[attempted : attempted + pool_workers]
                chunk_outcomes = list(
                    pool.map(
                        lambda path: _convert_one(path, obabel=obabel, workdir=workdir),
                        chunk,
                    )
                )
                attempted += len(chunk)
                for path, converted, error, error_kind in chunk_outcomes:
                    if paused:
                        record = _not_attempted(path)
                    else:
                        record = _record_for(
                            path, (path, converted, error, error_kind)
                        )
                        if record["status"] != "ok":
                            failed += 1
                            consecutive = (
                                consecutive + 1
                                if error_kind in BREAKER_KINDS
                                else 0
                            )
                            if consecutive >= INGEST_BREAKER_THRESHOLD:
                                paused = True
                        else:
                            consecutive = 0
                            if record["route"] == "meeko":
                                via_meeko += 1
                            else:
                                via_obabel += 1
                            prepared_files.append(
                                (f"{path.stem}.pdbqt", converted.pdbqt)
                            )
                            if stage is not None:
                                _write_text(
                                    stage / PDBQT_DIR / f"{path.stem}.pdbqt",
                                    converted.pdbqt,
                                )
                    records.append(record)
                    if on_record is not None:
                        on_record(record)
                report(attempted)
                if paused:
                    break
        if paused and attempted < total:
            for path in selected[attempted:]:
                record = _not_attempted(path)
                records.append(record)
                if on_record is not None:
                    on_record(record)

    if cancelled:
        return BatchResult(
            cancelled=True,
            records=records,
            pdbqt_files=prepared_files,
            counts={
                "input": len(plan.paths),
                "selected": total,
                "offset": plan.offset,
                "prepared": len(prepared_files),
                "via_meeko": via_meeko,
                "via_obabel": via_obabel,
                "failed": failed,
                "remaining": plan.remaining,
                "next_offset": plan.offset + attempted,
                "attempted": attempted,
            },
        )

    counts: dict[str, Any] = {
        "input": len(plan.paths),
        "selected": total,
        "offset": plan.offset,
        "prepared": len(prepared_files),
        "via_meeko": via_meeko,
        "via_obabel": via_obabel,
        "failed": failed,
        "remaining": plan.remaining,
        "next_offset": (
            plan.offset + attempted
            if paused and attempted < total
            else plan.next_offset
        ),
        **quality_counts(records, selected=total),
    }
    if paused:
        counts["paused"] = True
        counts["environment_blocked"] = True
        counts["not_attempted"] = sum(
            1 for row in records if row.get("conversion_status") == "not_attempted"
        )
    result = BatchResult(records=records, counts=counts, pdbqt_files=prepared_files)
    if not prepared_files:
        result.problem = "整批失败，没有登记产物。"
        return result
    result.ok = True
    engine = engine_versions(obabel_version)
    result.manifest = _prepared_manifest(
        tool="ingest_ligand_directory",
        source={
            "path": str(plan.source),
            "format": "pdb-dir",
            "listing_sha256": plan.listing_hash,
            "source_sha256": plan.source_hash,
            "count": len(plan.paths),
        },
        engine=engine,
        counts=counts,
        params=batch_params(plan, engine),
        records=records,
    )
    return result
def commit_directory_import(
    result: BatchResult,
    *,
    root: Path,
    name: str,
    params: dict[str, Any],
    target: Path | None = None,
) -> tuple[Path, bool]:
    """把产物与清单写入内容目录（原子写；最后写 params.json 作完成标记）。

    返回 ``(target, content_reused)``。参数完全一致且清单齐全时直接复用。
    ``target`` 给定时写回该目录（恢复同一份产物，不另起二次指纹目录）。
    """
    if target is None:
        target, reused = content_dir(
            Path(root), name, params, (MANIFEST_FILE, PARAMS_FILE)
        )
        if reused:
            return target, True
    else:
        target = Path(target)
    manifest = result.manifest or {}
    target.mkdir(parents=True, exist_ok=True)
    (target / PDBQT_DIR).mkdir(parents=True, exist_ok=True)
    for filename, text in result.pdbqt_files:
        _write_text(target / PDBQT_DIR / Path(filename).name, text)
    _write_json(target / MANIFEST_FILE, manifest)
    # 最后写：缺它说明上一次写在中间崩了，不能当完整产物复用。
    _write_json(target / PARAMS_FILE, params)
    return target, False


# ---------------------------------------------------------------------------
# 跨进程尝试记录与恢复
# ---------------------------------------------------------------------------


def attempt_path(work_dir: Path) -> Path:
    return Path(work_dir) / ATTEMPT_FILE


def write_attempt(work_dir: Path, record: dict[str, Any]) -> None:
    payload = dict(record)
    payload["updated_at"] = time.time()
    _write_json(attempt_path(work_dir), payload)


def load_attempt(work_dir: Path) -> dict[str, Any]:
    try:
        value = _read_json(attempt_path(work_dir))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def attempt_output_root(attempt: dict[str, Any]) -> Path | None:
    """上次尝试可读取已完成输出的目录：已提交产物优先，否则是内部暂存目录。"""
    target = str(attempt.get("target") or "")
    if target:
        return Path(target)
    stage = str(attempt.get("stage_dir") or "")
    if stage:
        return Path(stage)
    return None


def output_digest(target: Path, records: Sequence[dict[str, Any]]) -> str:
    """已完成输出的内容摘要（按记录顺序，覆盖每个成功的 PDBQT）。"""
    digest = hashlib.sha256()
    for row in records:
        rel = str(row.get("pdbqt") or "")
        if not rel:
            continue
        path = Path(target) / rel
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        if path.is_file():
            digest.update(_file_digest(path).encode("utf-8"))
        else:
            digest.update(b"MISSING")
        digest.update(b"\n")
    return digest.hexdigest()


def completed_ok_ids(attempt: dict[str, Any]) -> set[str]:
    """上次尝试里成功且输出仍在、可复用的 id。"""
    reusable: set[str] = set()
    output_root = attempt_output_root(attempt)
    if output_root is None:
        return reusable
    for row in attempt.get("records") or []:
        if str(row.get("status") or "") != "ok":
            continue
        rel = str(row.get("pdbqt") or "")
        if rel and (output_root / rel).is_file():
            reusable.add(str(row.get("id") or ""))
    return reusable


def revalidate_attempt(
    attempt: dict[str, Any],
    *,
    source: Path,
    params: dict[str, Any],
    engine: dict[str, str],
    authorization: str = "",
    name: str = "",
    output_root: str = "",
) -> str:
    """新尝试前的重核：授权、输入版本、参数、方法版本、已完成输出。
    返回拒绝理由（空串为通过）。"""
    if not attempt:
        return "没有可恢复的尝试记录"
    if str(attempt.get("source") or "") != str(source):
        return "恢复作业的源目录与记录不一致"
    # 新尝试的授权由本次调用重新给出（不是沿用旧凭据）：没有有效身份就拒绝。
    if not authorization:
        return "授权已失效或缺失：恢复需要本次调用重新给出的有效身份，不能沿用旧授权"
    old_params = attempt.get("params") or {}
    for key in ("offset", "limit"):
        if old_params.get(key) != params.get(key):
            return f"参数 {key} 变化（{old_params.get(key)!r} → {params.get(key)!r}），不能恢复旧进度"
    if name and attempt.get("name") and str(attempt.get("name")) != str(name):
        return f"参数 name 变化（{attempt.get('name')!r} → {name!r}），不能恢复旧进度"
    if (
        output_root
        and attempt.get("output_root")
        and str(attempt.get("output_root")) != str(output_root)
    ):
        return (
            f"产物根变化（{attempt.get('output_root')!r} → {output_root!r}），"
            "不能恢复旧进度"
        )
    for key in ("listing_sha256", "source_sha256"):
        if old_params.get(key) and old_params.get(key) != params.get(key):
            return f"输入已变化（{key} 不一致），不能恢复旧进度"
    old_engine = attempt.get("engine") or {}
    for key in METHOD_KEYS:
        if str(old_engine.get(key) or "") != str(engine.get(key) or ""):
            return f"方法版本变化（{key}: {old_engine.get(key)!r} → {engine.get(key)!r}），不能恢复旧进度"
    records = list(attempt.get("records") or [])
    ok_rows = [row for row in records if str(row.get("status") or "") == "ok"]
    if ok_rows:
        root = attempt_output_root(attempt)
        if root is None or not root.is_dir():
            return "缺少已完成输出目录"
        current = output_digest(root, records)
        if attempt.get("output_digest") and current != attempt.get("output_digest"):
            return "已完成输出被改动或缺失，不能恢复旧进度"
        for row in ok_rows:
            rel = str(row.get("pdbqt") or "")
            if not rel or not (root / rel).is_file():
                return "已完成输出被改动或缺失，不能恢复旧进度"
    return ""


def resume_record(attempt: dict[str, Any], paths: Sequence[Path]) -> list[Path]:
    """只返回上次尚未尝试（或已完成输出缺失）的记录。

    已成功的记录在输出仍在时复用；已失败的记录已尝试过，保留失败原因，不因
    恢复而偷偷重跑（要整批重来用 retry）；``not_attempted``/缺失记录继续跑。
    """
    root = attempt_output_root(attempt)
    settled: set[str] = set()
    for row in attempt.get("records") or []:
        rid = str(row.get("id") or "")
        status = str(row.get("status") or "")
        conversion_status = str(row.get("conversion_status") or "")
        if conversion_status == "not_attempted" or status == "skipped":
            continue
        if status == "failed" or conversion_status == "failed":
            settled.add(rid)
            continue
        if status == "ok":
            rel = str(row.get("pdbqt") or "")
            if root is not None and rel and (root / rel).is_file():
                settled.add(rid)
    return [path for path in paths if path.stem not in settled]


def merge_records(
    base: Sequence[dict[str, Any]], current: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """按 id 合并记录：新记录覆盖同 id 旧记录，保留首次出现顺序。"""
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for row in list(base) + list(current):
        key = str(row.get("id") or "")
        if key not in by_id:
            order.append(key)
        by_id[key] = row
    return [by_id[key] for key in order]


def complete_records(
    records: Sequence[dict[str, Any]], plan: BatchPlan
) -> list[dict[str, Any]]:
    """按本批计划顺序补齐所有记录；缺失的记录记 not_attempted。"""
    by_id = {str(row.get("id") or ""): row for row in records}
    ordered: list[dict[str, Any]] = []
    for path in plan.selected:
        row = by_id.get(path.stem)
        ordered.append(row if row is not None else _not_attempted(path))
    return ordered


def next_offset_after(
    records: Sequence[dict[str, Any]], plan: BatchPlan
) -> int:
    """本批连续尝试到第几条之后：遇到未尝试/缺失记录就停下。"""
    by_id = {str(row.get("id") or ""): row for row in records}
    attempted = 0
    for path in plan.selected:
        row = by_id.get(path.stem)
        if row is None or row.get("conversion_status") == "not_attempted":
            break
        attempted += 1
    return plan.offset + attempted


def summarize_counts(
    records: Sequence[dict[str, Any]],
    plan: BatchPlan,
    *,
    next_offset: int | None = None,
) -> dict[str, Any]:
    """按完整计划与记录重算计数（质量口径与清单、登记元数据共用）。"""
    offset = next_offset_after(records, plan) if next_offset is None else next_offset
    ok_rows = [row for row in records if row.get("status") == "ok"]
    counts: dict[str, Any] = {
        "input": len(plan.paths),
        "selected": len(plan.selected),
        "offset": plan.offset,
        "prepared": len(ok_rows),
        "via_meeko": sum(1 for row in ok_rows if row.get("route") == "meeko"),
        "via_obabel": sum(1 for row in ok_rows if row.get("route") != "meeko"),
        "failed": sum(1 for row in records if row.get("status") == "failed"),
        "remaining": max(len(plan.paths) - offset, 0),
        "next_offset": offset,
        **quality_counts(records, selected=len(plan.selected)),
    }
    not_attempted = sum(
        1 for row in records if row.get("conversion_status") == "not_attempted"
    )
    if not_attempted:
        counts["paused"] = True
        counts["environment_blocked"] = True
        counts["not_attempted"] = not_attempted
    return counts


def collect_pdbqt_files(
    records: Sequence[dict[str, Any]],
    roots: Sequence[Path | None],
    new_files: Sequence[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """收集全部成功记录对应的 PDBQT 文本（新产物 + 既有/暂存输出）。"""
    texts = {Path(name).name: text for name, text in (new_files or [])}
    files: list[tuple[str, str]] = []
    missing: list[str] = []
    for row in records:
        if row.get("status") != "ok":
            continue
        rel = str(row.get("pdbqt") or "")
        if not rel:
            continue
        name = Path(rel).name
        if name in texts:
            files.append((name, texts[name]))
            continue
        for root in roots:
            if root is None:
                continue
            path = Path(root) / rel
            if path.is_file():
                files.append((name, path.read_text(encoding="utf-8")))
                break
        else:
            missing.append(rel)
    if missing:
        raise BatchError("已完成输出缺失：" + "、".join(missing))
    return files


def remove_stage(path: Path | str | None) -> None:
    """清理本服务自建的内部暂存目录；绝不删产物目录。"""
    if not path:
        return
    target = Path(path)
    shutil.rmtree(target, ignore_errors=True)



# 进程退出码：0 完成（含复用）；2 输入/参数不合法；3 环境阻断；4 整批失败；
# 5 熔断暂停（partial）；6 被取消；7 恢复被拒绝（输入/参数/方法/输出/授权变化）。
EXIT_OK = 0
EXIT_INVALID = 2
EXIT_ENVIRONMENT = 3
EXIT_FAILED = 4
EXIT_PAUSED = 5
EXIT_CANCELLED = 6
EXIT_REJECTED = 7


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _cancel_flag(work_dir: Path) -> Path:
    return work_dir / "cancel"


def _authorization(work_dir: Path, override: str = "") -> str:
    """本次调用的恢复凭据：每次新尝试由调用方现写/现传，不复用旧尝试的值。"""
    if override and str(override).strip():
        return str(override).strip()
    env = os.environ.get("VSA_PREPARATION_AUTHORIZATION", "").strip()
    if env:
        return env
    path = work_dir / "authorization"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def new_attempt_id() -> str:
    return f"att-{int(time.time())}-{uuid.uuid4().hex[:8]}"


_new_attempt_id = new_attempt_id


def _resolve_output_root(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser()
    from vsagent.core.agent.domain import ligand as old_ligand

    return Path(old_ligand.prepared_ligandset_dir())


def _history(stored: dict[str, Any]) -> list[dict[str, Any]]:
    """保留旧尝试记录（去掉递归 history 字段）。"""
    items = list(stored.get("history") or [])
    if stored.get("attempt_id"):
        trimmed = {key: value for key, value in stored.items() if key != "history"}
        if not any(item.get("attempt_id") == trimmed.get("attempt_id") for item in items):
            items.append(trimmed)
    return items

def _attempt_record(
    attempt_id: str,
    source: Path,
    params: dict[str, Any],
    engine: dict[str, str],
    authorization: str,
    records: list[dict[str, Any]],
    counts: dict[str, Any],
    target: str,
    *,
    status: str,
    output_digest: str = "",
    next_offset: int | None = None,
    name: str = "",
    output_root: str = "",
    stage_dir: str = "",
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "attempt_id": attempt_id,
        "source": str(source),
        "name": name,
        "output_root": output_root,
        "status": status,
        "params": params,
        "engine": engine,
        "authorization": authorization,
        "target": target,
        "stage_dir": stage_dir,
        "records": records,
        "counts": counts,
        "output_digest": output_digest,
        "next_offset": next_offset,
        "history": list(history or []),
        "updated_at": time.time(),
    }


def _run_attempt(
    *,
    work_dir: Path,
    source: Path,
    name: str,
    offset: int | None,
    limit: int | None,
    output_root: Path,
    workers: int | None,
    obabel: str | None,
    continue_attempt: str,
    authorization: str = "",
) -> tuple[int, dict[str, Any]]:
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    stored = load_attempt(work_dir)
    auth = _authorization(work_dir, authorization)
    try:
        plan = plan_batch(source, offset=offset, limit=limit)
    except BatchError as error:
        return EXIT_INVALID, {"event": "rejected", "reason": str(error)}
    except OSError as error:
        return EXIT_INVALID, {"event": "rejected", "reason": f"读目录失败：{error}"}
    try:
        obabel_bin = obabel or conversion.resolve_obabel()
    except DependencyError as error:
        return EXIT_ENVIRONMENT, {"event": "environment_blocked", "reason": str(error)}
    obabel_version = conversion.obabel_version(obabel_bin)
    engine = engine_versions(obabel_version)
    params = batch_params(plan, engine)

    previous: dict[str, Any] = {}
    if continue_attempt:
        candidate = (
            stored if str(stored.get("attempt_id") or "") == str(continue_attempt) else {}
        )
        if not candidate:
            return EXIT_REJECTED, {
                "event": "resume_rejected",
                "reason": "找不到指定的上一次尝试，不能恢复旧进度",
                "attempt_id": continue_attempt,
            }
        problem = revalidate_attempt(
            candidate,
            source=source,
            params=params,
            engine=engine,
            authorization=auth,
            name=name,
            output_root=str(output_root),
        )
        if problem:
            return EXIT_REJECTED, {
                "event": "resume_rejected",
                "reason": problem,
                "attempt_id": continue_attempt,
            }
        previous = candidate
    resumed = bool(previous)
    history = _history(stored) if stored else []

    if not resumed:
        manifest = None
        reused = False
        existing = Path(output_root)
        if existing.is_dir():
            existing, reused = content_dir(
                Path(output_root), name, params, (MANIFEST_FILE, PARAMS_FILE)
            )
            manifest = reusable_manifest(existing) if reused else None
        if reused and manifest is not None:
            attempt_id = new_attempt_id()
            records = list(manifest.get("records") or [])
            counts = dict(manifest.get("counts") or {})
            _write_attempt(
                work_dir,
                _attempt_record(
                    attempt_id, source, params, engine, auth, records, counts,
                    str(existing), status="done",
                    output_digest=output_digest(existing, records),
                    next_offset=next_offset_after(records, plan),
                    name=name, output_root=str(output_root), history=history,
                ),
            )
            return EXIT_OK, {
                "event": "finished",
                "attempt_id": attempt_id,
                "resumed": False,
                "status": "done",
                "target": str(existing),
                "content_reused": True,
                "counts": counts,
            }
    else:
        remaining = resume_record(previous, plan.selected)
        prev_target = str(previous.get("target") or "")
        if not remaining:
            records = complete_records(list(previous.get("records") or []), plan)
            counts = summarize_counts(records, plan)
            target = prev_target if prev_target and Path(prev_target).is_dir() else ""
            if target:
                return EXIT_OK, {
                    "event": "finished",
                    "attempt_id": previous.get("attempt_id"),
                    "resumed": True,
                    "status": "done",
                    "target": target,
                    "content_reused": True,
                    "remaining": 0,
                    "counts": counts,
                }
            return EXIT_FAILED, {
                "event": "failed",
                "attempt_id": previous.get("attempt_id"),
                "resumed": True,
                "status": "failed",
                "target": None,
                "counts": counts,
                "problem": "没有可恢复的已完成输出。",
            }

    attempt_id = new_attempt_id()
    base_records = list(previous.get("records") or []) if resumed else []
    prev_target = str(previous.get("target") or "") if resumed else ""
    prev_stage = str(previous.get("stage_dir") or "") if resumed else ""
    full_plan = plan
    if not resumed:
        remaining = list(plan.selected)
    stage_root = work_dir / "stages"
    stage_dir = stage_root / attempt_id

    if resumed:
        source_root = attempt_output_root(previous)
        for row in base_records:
            if row.get("status") != "ok":
                continue
            rel = str(row.get("pdbqt") or "")
            if source_root is None or not rel or not (source_root / rel).is_file():
                return EXIT_REJECTED, {
                    "event": "resume_rejected",
                    "reason": "已完成输出被改动或缺失，不能恢复旧进度",
                    "attempt_id": previous.get("attempt_id"),
                }
            _write_text(
                stage_dir / rel,
                (source_root / rel).read_text(encoding="utf-8"),
            )

    def write_state(
        records_now: list[dict[str, Any]],
        status: str,
        *,
        target_text: str = "",
        stage_text: str = "",
        digest: str = "",
        counts_now: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ordered = complete_records(merge_records(base_records, records_now), full_plan)
        nxt = next_offset_after(ordered, full_plan)
        counts_value = counts_now if counts_now is not None else summarize_counts(
            ordered, full_plan, next_offset=nxt
        )
        state = _attempt_record(
            attempt_id, source, params, engine, auth, ordered, counts_value,
            target_text, status=status, output_digest=digest, next_offset=nxt,
            name=name, output_root=str(output_root), stage_dir=stage_text,
            history=history,
        )
        _write_attempt(work_dir, state)
        return state

    new_records: list[dict[str, Any]] = []

    def on_record(record: dict[str, Any]) -> None:
        new_records.append(record)
        merged_now = complete_records(
            merge_records(base_records, new_records), full_plan
        )
        _write_attempt(
            work_dir,
            _attempt_record(
                attempt_id, source, params, engine, auth, merged_now,
                summarize_counts(merged_now, full_plan), prev_target,
                status="running",
                output_digest=output_digest(stage_dir, merged_now),
                next_offset=next_offset_after(merged_now, full_plan),
                name=name, output_root=str(output_root),
                stage_dir=str(stage_dir), history=history,
            ),
        )

    def on_progress(payload: dict[str, Any]) -> None:
        merged_now = complete_records(
            merge_records(base_records, new_records), full_plan
        )
        nxt = next_offset_after(merged_now, full_plan)
        _emit(
            {
                "event": "progress",
                "attempt_id": attempt_id,
                "total": len(full_plan.selected),
                "done": sum(
                    1 for row in merged_now
                    if row.get("conversion_status") != "not_attempted"
                ),
                "offset": full_plan.offset,
                "next_offset": nxt,
                "remaining_ids": [
                    path.stem for path in full_plan.selected
                    if path.stem
                    not in {
                        str(r.get("id") or "") for r in merged_now
                        if r.get("conversion_status") != "not_attempted"
                    }
                ],
            }
        )

    run_plan = with_selected(plan, remaining)
    write_state([], "running", target_text=prev_target, stage_text=str(stage_dir))
    _emit(
        {
            "event": "started",
            "attempt_id": attempt_id,
            "resumed": resumed,
            "total": len(run_plan.selected),
            "remaining": len(remaining),
            "offset": full_plan.offset,
        }
    )

    result = run_directory_import(
        run_plan,
        obabel=obabel_bin,
        obabel_version=obabel_version,
        progress_path=work_dir / "progress.json",
        progress_base={
            "attempt_id": attempt_id,
            "params_fingerprint": fingerprint_parts(params, length=16),
        },
        should_cancel=lambda: _cancel_flag(work_dir).exists(),
        on_progress=on_progress,
        on_record=on_record,
        workers=workers,
        staging_dir=stage_dir,
    )

    if result.cancelled:
        remove_stage(stage_dir)
        remove_stage(stage_root)
        if prev_stage and str(prev_stage) != str(stage_dir):
            remove_stage(prev_stage)
        cancel_records: list[dict[str, Any]] = []
        cancel_counts: dict[str, Any] = {}
        cancel_target = ""
        cancel_digest = ""
        if resumed and prev_target and Path(prev_target).is_dir():
            cancel_records = list(previous.get("records") or [])
            cancel_counts = dict(previous.get("counts") or {})
            cancel_target = prev_target
            cancel_digest = output_digest(Path(prev_target), cancel_records)
        _write_attempt(
            work_dir,
            _attempt_record(
                attempt_id, source, params, engine, auth, cancel_records,
                cancel_counts, cancel_target, status="cancelled",
                output_digest=cancel_digest,
                next_offset=next_offset_after(cancel_records, full_plan)
                if cancel_records else None,
                name=name, output_root=str(output_root), history=history,
            ),
        )
        return EXIT_CANCELLED, {
            "event": "cancelled",
            "attempt_id": attempt_id,
            "attempted": result.counts.get("attempted", 0),
            "next_offset": result.counts.get("next_offset"),
            "target": cancel_target or None,
        }

    if result.environment_blocked:
        remove_stage(stage_dir)
        remove_stage(stage_root)
        merged = complete_records(
            merge_records(base_records, result.records), full_plan
        )
        counts = summarize_counts(merged, full_plan)
        target_text = prev_target if prev_target and Path(prev_target).is_dir() else ""
        digest = output_digest(Path(target_text), merged) if target_text else ""
        _write_attempt(
            work_dir,
            _attempt_record(
                attempt_id, source, params, engine, auth, merged, counts,
                target_text, status="failed", output_digest=digest,
                next_offset=next_offset_after(merged, full_plan),
                name=name, output_root=str(output_root), history=history,
            ),
        )
        return EXIT_ENVIRONMENT, {
            "event": "environment_blocked",
            "attempt_id": attempt_id,
            "reason": result.preflight_error,
            "error_kind": result.preflight_kind,
            "not_attempted": len(run_plan.selected),
        }

    merged = complete_records(merge_records(base_records, result.records), full_plan)
    nxt = next_offset_after(merged, full_plan)
    counts = summarize_counts(merged, full_plan, next_offset=nxt)
    paused = bool(result.counts.get("paused")) or any(
        row.get("conversion_status") == "not_attempted" for row in merged
    )
    if paused:
        counts["paused"] = True
        counts["environment_blocked"] = True
        counts["not_attempted"] = sum(
            1 for row in merged if row.get("conversion_status") == "not_attempted"
        )
    ok_rows = [row for row in merged if row.get("status") == "ok"]
    if not ok_rows:
        remove_stage(stage_dir)
        remove_stage(stage_root)
        _write_attempt(
            work_dir,
            _attempt_record(
                attempt_id, source, params, engine, auth, merged, counts, "",
                status="failed", next_offset=nxt, name=name,
                output_root=str(output_root), history=history,
            ),
        )
        return EXIT_FAILED, {
            "event": "failed",
            "attempt_id": attempt_id,
            "resumed": resumed,
            "status": "failed",
            "target": None,
            "counts": counts,
            "problem": result.problem or "整批失败，没有登记产物。",
        }

    manifest = _prepared_manifest(
        tool="ingest_ligand_directory",
        source={
            "path": str(full_plan.source),
            "format": "pdb-dir",
            "listing_sha256": full_plan.listing_hash,
            "source_sha256": full_plan.source_hash,
            "count": len(full_plan.paths),
        },
        engine=engine,
        counts=counts,
        params=params,
        records=merged,
    )
    result.ok = True
    result.records = merged
    result.counts = counts
    result.manifest = manifest
    target_override = (
        Path(prev_target) if prev_target and Path(prev_target).is_dir() else None
    )
    try:
        result.pdbqt_files = collect_pdbqt_files(
            merged, [stage_dir], result.pdbqt_files
        )
        target, content_reused = commit_directory_import(
            result,
            root=output_root,
            name=name,
            params=params,
            target=target_override,
        )
    except (OSError, BatchError) as error:
        remove_stage(stage_dir)
        remove_stage(stage_root)
        return EXIT_FAILED, {"event": "commit_failed", "reason": str(error)}

    if content_reused:
        existing_manifest = reusable_manifest(target)
        if existing_manifest:
            merged = list(existing_manifest.get("records") or merged)
            counts = dict(existing_manifest.get("counts") or counts)
    final_digest = output_digest(target, merged)
    remove_stage(stage_dir)
    remove_stage(stage_root)
    if prev_stage and str(prev_stage) != str(stage_dir):
        remove_stage(prev_stage)
    status = "paused" if paused else "done"
    _write_attempt(
        work_dir,
        _attempt_record(
            attempt_id, source, params, engine, auth, merged, counts, str(target),
            status=status, output_digest=final_digest, next_offset=nxt,
            name=name, output_root=str(output_root), history=history,
        ),
    )
    code = EXIT_PAUSED if paused else EXIT_OK
    return code, {
        "event": "paused" if paused else "finished",
        "attempt_id": attempt_id,
        "resumed": resumed,
        "status": status,
        "target": str(target),
        "content_reused": bool(content_reused),
        "counts": counts,
        "problem": result.problem,
    }


def _write_attempt(work_dir: Path, record: dict[str, Any]) -> None:
    write_attempt(work_dir, record)


_merge_records = merge_records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m vsagent.core.preparation.batch",
        description="目录导入批处理：逐分子转换、可取消、可跨进程恢复。",
    )
    parser.add_argument("--source", required=True, help="装着 .pdb 的目录")
    parser.add_argument("--work-dir", required=True, help="尝试记录与进度目录")
    parser.add_argument("--name", default="", help="配体集显示名（默认取目录名）")
    parser.add_argument("--offset", type=int, default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--output-root", default=None)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--obabel", default=None)
    parser.add_argument(
        "--authorization",
        default="",
        help="本次新尝试的授权凭据（也可用 VSA_PREPARATION_AUTHORIZATION 或 work-dir/authorization）",
    )
    parser.add_argument(
        "--continue-attempt",
        default="",
        help="上一次尝试编号：给出时先重核输入/参数/方法版本/输出/授权，再只跑剩余记录",
    )
    args = parser.parse_args(argv)
    source = Path(args.source).expanduser()
    name = args.name.strip() or source.name
    try:
        code, payload = _run_attempt(
            work_dir=Path(args.work_dir).expanduser(),
            source=source,
            name=name,
            offset=args.offset,
            limit=args.limit,
            output_root=_resolve_output_root(args.output_root),
            workers=args.workers,
            obabel=args.obabel,
            continue_attempt=args.continue_attempt,
            authorization=args.authorization,
        )
    except Exception as error:  # noqa: BLE001 - 命令行要给出可解析失败摘要
        code = EXIT_FAILED
        payload = {
            "event": "failed",
            "reason": f"{type(error).__name__}: {error}",
        }
    _emit(payload)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
