from __future__ import annotations

import json
import re
import shutil
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vsagent.core import atomic
from vsagent.core.agent.state.ledger import (
    STATUS_ACTIVE,
    STATUS_PROVISIONAL,
    Handle,
    LedgerError,
    SessionLedger,
    fingerprint_path,
    fingerprint_text,
)
from vsagent.core.paths import config_home

REPORT_KIND = "research_report"
SCHEMA_VERSION = 1
MANIFEST_FILE = "report.json"
MARKDOWN_FILE = "report.md"
_USABLE_STATUSES = (STATUS_ACTIVE, STATUS_PROVISIONAL)


class ReportError(RuntimeError):
    """报告参数、来源引用或读取路径不符合要求。"""


@dataclass(frozen=True)
class Report:
    handle: str
    id: str
    title: str
    markdown: str
    session_id: str
    family_id: str
    role: str
    task_id: str
    created_at: float
    evidence_refs: tuple[str, ...]
    directory: Path
    version: int = 1
    content_fingerprint: str = ""
    candidates: tuple[dict[str, Any], ...] = ()
    status: str = STATUS_ACTIVE


def report_root() -> Path:
    return config_home() / "reports"


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ReportError(f"{label}应当是字符串")
    text = value.strip()
    if not text:
        raise ReportError(f"{label}不能为空")
    return text


def _resolve_refs(
    ledger: SessionLedger, raw_refs: Iterable[str] | None
) -> tuple[tuple[str, ...], list[Handle]]:
    if raw_refs is None:
        return (), []
    if isinstance(raw_refs, (str, bytes)):
        raise ReportError("来源引用要写成数组，每一项是登记表 handle")
    try:
        values = list(raw_refs)
    except TypeError as error:
        raise ReportError("来源引用要写成数组，每一项是登记表 handle") from error
    refs: list[str] = []
    parents: list[Handle] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise ReportError("来源引用每一项都要是非空字符串")
        try:
            entry = ledger.get(value.strip())
        except LedgerError as error:
            raise ReportError(f"来源引用不在本会话登记表里：{value}") from error
        if entry.status not in _USABLE_STATUSES:
            raise ReportError(
                f"来源引用 {entry.handle} 当前状态为 {entry.status}，不能用于新报告"
            )
        key = str(entry.handle)
        if key in seen:
            continue
        seen.add(key)
        refs.append(key)
        parents.append(entry.handle)
    return tuple(refs), parents


_LINE_LOCATION = re.compile(r"(?:第\s*)?(\d+)\s*(?:行|line)?|line\s*[:=]\s*(\d+)", re.I)


def _candidate_line(location: Any) -> int | None:
    if isinstance(location, int) and not isinstance(location, bool):
        return location if location > 0 else -1
    if isinstance(location, dict):
        for key in ("line", "start_line"):
            value = location.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value if value > 0 else -1
        return None
    if isinstance(location, str):
        match = _LINE_LOCATION.search(location.strip())
        if match:
            value = int(match.group(1) or match.group(2))
            return value if value > 0 else -1
    return None


def verify_candidate_quote(candidate: dict[str, Any], markdown: str, *, label: str) -> str:
    """核对候选摘录与原文位置；返回问题说明，空串表示可复核。"""
    quote = candidate.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        return f"{label} 缺少 quote：候选必须保留原文摘录才能复核"
    location = candidate.get("location")
    if location is None or (isinstance(location, str) and not location.strip()):
        return f"{label} 缺少 location：候选必须标出原文位置"
    if quote not in markdown:
        return f"{label} 的 quote 不在报告原文里：原文已变化或摘录不实"
    line = _candidate_line(location)
    lines = markdown.splitlines()
    if line == -1:
        return f"{label} 的 location 不是有效行号：{location!r}"
    if line is not None:
        if line > len(lines):
            return f"{label} 的 location 超出原文行数：{line} > {len(lines)}"
        span = quote.count("\n") + 1
        block = "\n".join(lines[line - 1 : line - 1 + span])
        if quote not in block and lines[line - 1].strip() not in quote:
            return f"{label} 的 quote 不在原文第 {line} 行附近"
    return ""


def normalize_candidates(
    markdown: str, raw: Iterable[Any] | None
) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)):
        raise ReportError("候选要写成对象数组")
    try:
        values = list(raw)
    except TypeError as error:
        raise ReportError("候选要写成对象数组") from error
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(values):
        if not isinstance(item, dict):
            raise ReportError(f"候选[{index}] 应当是对象")
        candidate = dict(item)
        proposal_id = candidate.get("proposal_id")
        if not isinstance(proposal_id, str) or not proposal_id.strip():
            raise ReportError(f"候选[{index}] 缺少 proposal_id")
        proposal_id = proposal_id.strip()
        if proposal_id in seen:
            raise ReportError(f"候选提案编号重复：{proposal_id}")
        seen.add(proposal_id)
        candidate["proposal_id"] = proposal_id
        claim = candidate.get("claim")
        if not isinstance(claim, str) or not claim.strip():
            raise ReportError(f"候选 {proposal_id} 缺少 claim")
        problem = verify_candidate_quote(candidate, markdown, label=f"候选 {proposal_id}")
        if problem:
            raise ReportError(problem)
        out.append(candidate)
    return tuple(out)


def _contained(root: Path, target: Path, label: str) -> Path:
    base = root.resolve()
    resolved = target.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise ReportError(f"{label}越出允许目录")
    return resolved


def _safe_name(name: str) -> bool:
    if name in ("", ".", ".."):
        return False
    return "/" not in name and "\\" not in name and Path(name).name == name


def _create_directory(root: Path, created_at: float) -> tuple[str, Path]:
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(created_at))
    for _ in range(100):
        report_id = f"rpt-{stamp}-{uuid.uuid4().hex[:12]}"
        directory = root / report_id
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        return report_id, directory
    raise ReportError("无法生成唯一的报告编号")


def save_report(
    ledger: SessionLedger,
    *,
    title: str,
    markdown: str,
    session_id: str = "",
    family_id: str = "",
    role: str = "",
    task_id: str = "",
    evidence_refs: Iterable[str] | None = None,
    candidates: Iterable[Any] | None = None,
    root: str | Path | None = None,
    created_at: float | None = None,
) -> Report:
    cleaned_title = _required_text(title, "报告标题")
    if not isinstance(markdown, str) or not markdown.strip():
        raise ReportError("报告正文应当是非空字符串")
    cleaned_session = _required_text(session_id or ledger.session_id, "会话编号")
    if family_id:
        cleaned_family = _required_text(family_id, "会话家族编号")
        if ledger.session_id and cleaned_family != ledger.session_id:
            raise ReportError(
                f"会话家族 {cleaned_family} 与登记表会话 {ledger.session_id} 不一致"
            )
    else:
        # 调用方未单列家族时：与登记表绑定，按同一家族处理。
        if ledger.session_id and cleaned_session != ledger.session_id:
            raise ReportError(
                f"报告会话 {cleaned_session} 与登记表会话 {ledger.session_id} 不一致"
            )
        cleaned_family = ledger.session_id.strip() if ledger.session_id else cleaned_session
    cleaned_role = _required_text(role, "角色")
    if not isinstance(task_id, str):
        raise ReportError("任务编号应当是字符串")
    cleaned_task = task_id.strip()
    moment = time.time() if created_at is None else created_at
    if not isinstance(moment, (int, float)) or isinstance(moment, bool) or moment <= 0:
        raise ReportError("报告时间应当是正数")

    refs, parents = _resolve_refs(ledger, evidence_refs)
    cleaned_candidates = normalize_candidates(markdown, candidates)
    content_fingerprint = fingerprint_text(markdown)
    target_root = (Path(root) if root is not None else report_root()).resolve()
    report_id, directory = _create_directory(target_root, float(moment))
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "id": report_id,
        "title": cleaned_title,
        "markdown_file": MARKDOWN_FILE,
        "session_id": cleaned_session,
        "family_id": cleaned_family,
        "role": cleaned_role,
        "task_id": cleaned_task,
        "created_at": float(moment),
        "evidence_refs": list(refs),
        "version": 1,
        "content_fingerprint": content_fingerprint,
    }
    if cleaned_candidates:
        manifest["candidates"] = [dict(item) for item in cleaned_candidates]
    try:
        atomic.write_text(directory / MARKDOWN_FILE, markdown, newline="")
        atomic.write_text(
            directory / MANIFEST_FILE,
            json.dumps(manifest, ensure_ascii=False, indent=2),
            newline="",
        )
        fingerprint = fingerprint_path(directory)
        entry = ledger.add(
            "artifact",
            path=directory,
            summary=f"Markdown 报告 · {cleaned_title}",
            fingerprint=fingerprint,
            parents=list(parents),
            meta={
                "kind": REPORT_KIND,
                "id": report_id,
                "title": cleaned_title,
                "file": MARKDOWN_FILE,
                "manifest": MANIFEST_FILE,
                "session_id": cleaned_session,
                "family_id": cleaned_family,
                "role": cleaned_role,
                "task_id": cleaned_task,
                "created_at": float(moment),
                "evidence_refs": list(refs),
                "version": 1,
                "content_fingerprint": content_fingerprint,
                "candidates": [dict(item) for item in cleaned_candidates],
            },
            link_current_receptor=False,
        )
    except BaseException:
        # 先清理本次新建目录，再让异常继续向上抛出，避免留下未登记的残缺报告。
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return Report(
        handle=str(entry.handle),
        id=report_id,
        title=cleaned_title,
        markdown=markdown,
        session_id=cleaned_session,
        family_id=cleaned_family,
        role=cleaned_role,
        task_id=cleaned_task,
        created_at=float(moment),
        evidence_refs=refs,
        directory=directory.resolve(),
        version=1,
        content_fingerprint=content_fingerprint,
        candidates=cleaned_candidates,
        status=STATUS_ACTIVE,
    )


def read_report(
    handle: Handle | str,
    ledger: SessionLedger,
    *,
    root: str | Path | None = None,
    include_inactive: bool = False,
) -> Report:
    try:
        entry = ledger.get(handle)
    except LedgerError as error:
        raise ReportError(f"本会话登记表里没有这条报告记录：{handle}") from error
    if entry.handle.kind != "artifact" or str(entry.meta.get("kind") or "") != REPORT_KIND:
        raise ReportError(f"{entry.handle} 不是 Markdown 报告产物")
    if entry.status not in _USABLE_STATUSES and not include_inactive:
        raise ReportError(f"报告 {entry.handle} 当前状态为 {entry.status}，不能读取")
    if entry.path is None:
        raise ReportError(f"报告 {entry.handle} 没有对应的产物目录")

    target_root = (Path(root) if root is not None else report_root()).resolve()
    directory = _contained(target_root, Path(entry.path), "报告目录")
    if not directory.is_dir():
        raise ReportError(f"报告 {entry.handle} 的产物目录不存在")
    manifest_path = _contained(directory, directory / MANIFEST_FILE, "报告元数据")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ReportError(f"报告元数据读取失败：{entry.handle}") from error
    schema_version = manifest.get("schema_version") if isinstance(manifest, dict) else None
    if (
        not isinstance(manifest, dict)
        or isinstance(schema_version, bool)
        or schema_version != SCHEMA_VERSION
    ):
        raise ReportError(f"报告元数据格式无法识别：{entry.handle}")
    manifest_id = manifest.get("id")
    if not isinstance(manifest_id, str) or manifest_id != directory.name:
        raise ReportError(f"报告编号与目录不一致：{entry.handle}")
    entry_id = entry.meta.get("id")
    if not isinstance(entry_id, str) or entry_id.strip() != manifest_id:
        raise ReportError(f"报告登记编号与元数据不一致：{entry.handle}")

    title = _required_text(manifest.get("title"), "报告标题")
    session_id = _required_text(manifest.get("session_id"), "会话编号")
    raw_family = manifest.get("family_id")
    if not isinstance(raw_family, str) or not raw_family.strip():
        raise ReportError(f"会话家族编号无法识别：{entry.handle}")
    family_id = raw_family.strip()
    role = _required_text(manifest.get("role"), "角色")
    if "task_id" not in manifest:
        raise ReportError(f"缺少任务编号：{entry.handle}")
    raw_task = manifest.get("task_id")
    if not isinstance(raw_task, str):
        raise ReportError(f"任务编号无法识别：{entry.handle}")
    task_id = raw_task.strip()
    created_at = manifest.get("created_at")
    if (
        not isinstance(created_at, (int, float))
        or isinstance(created_at, bool)
        or created_at <= 0
    ):
        raise ReportError(f"报告时间无法识别：{entry.handle}")
    raw_refs = manifest.get("evidence_refs")
    if not isinstance(raw_refs, list) or any(
        not isinstance(item, str) or not item.strip() for item in raw_refs
    ):
        raise ReportError(f"报告来源引用无法识别：{entry.handle}")
    markdown_file = manifest.get("markdown_file")
    if not isinstance(markdown_file, str) or not _safe_name(markdown_file):
        raise ReportError(f"报告正文文件名不合法：{entry.handle}")
    markdown_path = _contained(directory, directory / markdown_file, "报告正文")
    entry_session = entry.meta.get("session_id")
    if not isinstance(entry_session, str) or entry_session.strip() != session_id:
        raise ReportError(f"报告清单会话与登记条目不一致：{entry.handle}")
    entry_family = entry.meta.get("family_id")
    if entry_family is not None:
        if not isinstance(entry_family, str):
            raise ReportError(f"报告登记条目家族编号无法识别：{entry.handle}")
        if family_id and entry_family.strip() != family_id:
            raise ReportError(f"报告清单家族与登记条目不一致：{entry.handle}")
    for key, expected, label in (
        ("title", title, "报告登记标题与元数据不一致"),
        ("role", role, "报告登记角色与元数据不一致"),
        ("task_id", task_id, "报告登记任务编号与元数据不一致"),
        ("file", markdown_file, "报告登记正文文件名与元数据不一致"),
        ("manifest", MANIFEST_FILE, "报告登记清单文件名与元数据不一致"),
    ):
        if key not in entry.meta:
            continue
        value = entry.meta.get(key)
        if not isinstance(value, str) or value.strip() != expected:
            raise ReportError(f"{label}：{entry.handle}")
    if "created_at" in entry.meta:
        meta_created = entry.meta.get("created_at")
        if (
            not isinstance(meta_created, (int, float))
            or isinstance(meta_created, bool)
            or float(meta_created) != float(created_at)
        ):
            raise ReportError(f"报告登记时间与元数据不一致：{entry.handle}")
    if "evidence_refs" in entry.meta:
        meta_refs = entry.meta.get("evidence_refs")
        if (
            not isinstance(meta_refs, list)
            or any(not isinstance(item, str) for item in meta_refs)
            or tuple(meta_refs) != tuple(raw_refs)
        ):
            raise ReportError(f"报告登记来源引用与元数据不一致：{entry.handle}")
    manifest_candidates = manifest.get("candidates", [])
    if not isinstance(manifest_candidates, list) or any(
        not isinstance(item, dict) for item in manifest_candidates
    ):
        raise ReportError(f"报告候选无法识别：{entry.handle}")
    if "candidates" in entry.meta:
        meta_candidates = entry.meta.get("candidates")
        if (
            not isinstance(meta_candidates, list)
            or any(not isinstance(item, dict) for item in meta_candidates)
            or meta_candidates != manifest_candidates
        ):
            raise ReportError(f"报告登记候选与元数据不一致：{entry.handle}")
    version = manifest.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ReportError(f"报告版本无法识别：{entry.handle}")
    if "version" in entry.meta:
        meta_version = entry.meta.get("version")
        if (
            isinstance(meta_version, bool)
            or not isinstance(meta_version, int)
            or meta_version != version
        ):
            raise ReportError(f"报告登记版本与元数据不一致：{entry.handle}")
    try:
        markdown = markdown_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ReportError(f"报告正文读取失败：{entry.handle}") from error
    actual_fingerprint = fingerprint_text(markdown)
    manifest_fingerprint = manifest.get("content_fingerprint")
    if not isinstance(manifest_fingerprint, str) or not manifest_fingerprint.strip():
        raise ReportError(f"报告原文指纹无法识别：{entry.handle}")
    if manifest_fingerprint.strip() != actual_fingerprint:
        raise ReportError(f"报告原文已变化，内容指纹不一致：{entry.handle}")
    if "content_fingerprint" in entry.meta:
        meta_fingerprint = entry.meta.get("content_fingerprint")
        if not isinstance(meta_fingerprint, str) or meta_fingerprint.strip() != (
            manifest_fingerprint.strip()
            if isinstance(manifest_fingerprint, str)
            else ""
        ):
            raise ReportError(f"报告登记指纹与元数据不一致：{entry.handle}")
        if meta_fingerprint.strip() != actual_fingerprint:
            raise ReportError(f"报告原文已变化，内容指纹不一致：{entry.handle}")
    for candidate in manifest_candidates:
        problem = verify_candidate_quote(
            candidate, markdown, label=f"报告 {entry.handle} 的候选"
        )
        if problem:
            raise ReportError(problem)

    return Report(
        handle=str(entry.handle),
        id=manifest_id,
        title=title,
        markdown=markdown,
        session_id=session_id,
        family_id=family_id,
        role=role,
        task_id=task_id,
        created_at=float(created_at),
        evidence_refs=tuple(raw_refs),
        directory=directory,
        version=version,
        content_fingerprint=actual_fingerprint,
        candidates=tuple(dict(item) for item in manifest_candidates),
        status=entry.status,
    )
