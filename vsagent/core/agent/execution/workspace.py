"""科研任务的工作空间：输入、工作目录、交付目录与临时目录。

任务身份来自真实会话（会话号 / 任务号 / 尝试号），不来自模型给的路径，也不改
进程全局 cwd。目录固定在 `~/.vsagent/workspaces/<session>/<task>/<attempt>/`：

    inputs/     经核对并复制的只读任务输入副本
    work/       程序、中间结果与工作副本（可写）
    outputs/    交付文件（可写，登记从这里发布）
    tmp/        临时文件（可写，任务结束可清）
    references/ 获准参考主题的只读副本
    inputs.json 只读任务输入清单（schema_version / revision / inputs）

输入副本由登记表与显式附件逐项解析、校验、复制后原子发布。私有来源与授权证据
写在任务目录之外的私有审计文件里，不进入模型清单；清单只使用相对当前任务工作
目录的只读路径，不写宿主绝对路径。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from vsagent.core import atomic
from vsagent.core.agent.permission import reference_topics as _role_reference_topics
from vsagent.core.agent.roles.prompt import POCKET_REFERENCE_TOPICS, rules_home
from vsagent.core.agent.tools import ToolError
from vsagent.core.agent.validators import inputs as input_checks
from vsagent.core.models import PartType, Session
from vsagent.core.paths import project_root, workspaces_root

SAFE_ID = re.compile(r"[A-Za-z0-9_.-]+\Z")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_.-]+\Z")
REFERENCE_NAMES = frozenset(name for name, _description in POCKET_REFERENCE_TOPICS)


def _role_name(session: Session) -> str:
    """会话角色名；空串按根会话 `principal` 处理。"""
    role = str(getattr(session, "agent_role", "") or "").strip()
    if not role and int(getattr(session, "depth", 0) or 0) <= 0:
        role = "principal"
    return role


def reference_files_for(
    session_or_role: Session | str,
    root: Path | None = None,
) -> tuple[Path, ...]:
    """本角色获准的只读参考主题的真实文件；唯一来源是 `permission.reference_topics`。

    返回解析后的绝对路径，顺序与映射一致。只返回存在、非符号链接、正文
    非空的文件；角色没有映射时返回空元组。
    """
    if isinstance(session_or_role, str):
        role = session_or_role
    else:
        role = _role_name(session_or_role)
    try:
        base = rules_home(root if root is not None else project_root())
    except (AttributeError, OSError, ValueError):
        # 冻结副本旁没有规则目录时没有可发布的参考，不在这里抛错。
        return ()
    home = base / "references"
    if not home.is_dir():
        return ()
    topics = _role_reference_topics(role, root=root)
    return tuple((home / name).resolve() for name, _description in topics)
INPUT_LIMIT_BYTES = 512 * 1024 * 1024
TASK_INPUT_LIMIT_BYTES = 1024 * 1024 * 1024
MANIFEST_NAME = "inputs.json"
MANIFEST_SCHEMA_VERSION = 1
CHUNK = 1024 * 1024

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(root: Path) -> threading.RLock:
    key = str(root.resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def workspaces_home() -> Path:
    """任务工作空间的根。测试用 `VSA_WORKSPACES_ROOT` 换到临时目录。"""
    override = os.environ.get("VSA_WORKSPACES_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return workspaces_root().resolve()


def _safe_id(value: str, label: str = "") -> str:
    text = str(value or "").strip()
    if not text:
        text = "default"
    if SAFE_ID.fullmatch(text):
        return text
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def is_task_workspace(session: Session) -> bool:
    """这个会话是否使用任务工作空间。"""
    mode = str(getattr(session, "workspace_mode", "") or "").strip()
    if mode == "task":
        return True
    if mode == "project":
        return False
    return bool(getattr(session, "is_subagent", False))


def zone_root(session: Session, project: Path | None = None) -> Path:
    """按真实会话身份算任务尝试目录；不创建目录、不改全局状态。"""
    base = workspaces_home()
    session_id = _safe_id(session.id)
    task_id = _safe_id(session.logical_task_id or session.task_id or "task")
    attempt = max(1, int(getattr(session, "task_attempt", 0) or 1))
    return base / session_id / task_id / str(attempt)


def workspace_path_for(session: Session, project: Path | None = None) -> Path | None:
    """任务会话对应的尝试目录；非任务会话返回 None。"""
    if not is_task_workspace(session):
        return None
    return zone_root(session, project)


def private_audit_path(root: Path, attempt: int) -> Path:
    """私有审计放在任务尝试目录之外，沙箱挂载看不到它。"""
    return root.parent / ".private" / f"attempt-{int(attempt)}.json"


def _safe_name(text: str, limit: int = 48) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]", "_", str(text or ""))[:limit].strip("._-")
    return clean or "input"


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default) + "\n",
    )


def read_manifest(root: Path) -> dict[str, Any] | None:
    """读取当前格式输入清单。

    旧版列表格式或损坏的清单不会被解释或覆盖：明确报错并保持原件不动。
    """
    path = root / MANIFEST_NAME
    if not path.is_file():
        return None
    if path.is_symlink():
        raise ToolError("任务输入清单是符号链接，拒绝读取")
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError) as error:
        raise ToolError(
            f"任务输入清单 {MANIFEST_NAME} 无法按当前格式读取；原文件保持未动（{type(error).__name__}）"
        ) from error
    if not isinstance(data, dict) or not isinstance(data.get("inputs"), list):
        raise ToolError(
            "任务输入清单为旧格式（不是当前受控清单），无法读取；原文件保持未动"
        )
    try:
        version = int(data.get("schema_version") or 0)
    except (TypeError, ValueError):
        version = 0
    if version != MANIFEST_SCHEMA_VERSION:
        raise ToolError(
            f"任务输入清单版本不支持：{data.get('schema_version')!r}；原文件保持未动"
        )
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "revision": int(data.get("revision") or 0),
        "inputs": [dict(row) for row in data["inputs"] if isinstance(row, dict)],
    }


def _manifest_legacy(root: Path) -> bool:
    path = root / MANIFEST_NAME
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not (isinstance(data, dict) and isinstance(data.get("inputs"), list)):
        return True
    try:
        return int(data.get("schema_version") or 0) != MANIFEST_SCHEMA_VERSION
    except (TypeError, ValueError):
        return True


def manifest_revision(session_or_root: Session | Path | None) -> int:
    """只读取得当前清单修订号；没有清单时为 0。"""
    if session_or_root is None:
        return 0
    if isinstance(session_or_root, Session):
        root = workspace_path_for(session_or_root)
    else:
        root = Path(session_or_root)
    if root is None:
        return 0
    try:
        manifest = read_manifest(root)
    except ToolError:
        return 0
    return int(manifest.get("revision") or 0) if manifest else 0


def _path_kind(path: Path) -> str:
    """检查路径本身与父目录不含符号链接，返回 file / dir / missing / denied / unsupported。"""
    text = str(path)
    absolute = Path(os.path.abspath(os.path.expanduser(text)))
    try:
        real = Path(os.path.realpath(text))
    except OSError:
        return "denied"
    if absolute != real:
        return "denied"
    try:
        info = os.lstat(absolute)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "denied"
    import stat as stat_module

    if stat_module.S_ISLNK(info.st_mode):
        return "denied"
    if stat_module.S_ISREG(info.st_mode):
        return "file"
    if stat_module.S_ISDIR(info.st_mode):
        return "dir"
    return "unsupported"


def _directory_safe(path: Path) -> tuple[bool, int]:
    """目录内不得含符号链接或特殊文件，返回（安全, 总字节）。"""
    total = 0
    try:
        for root, dirs, files in os.walk(path, followlinks=False):
            base = Path(root)
            for name in dirs:
                child = base / name
                if child.is_symlink():
                    return False, total
            for name in files:
                child = base / name
                if child.is_symlink():
                    return False, total
                kind = _path_kind(child)
                if kind != "file":
                    return False, total
                total += child.stat().st_size
    except OSError:
        return False, total
    return True, total


def _inspect_source(path: Path) -> tuple[str, str, int, str]:
    """返回（状态, 详情, 字节数, 资源类型）。状态为 ready/missing_asset/denied/oversize/unsupported_format。"""
    kind = _path_kind(path)
    if kind == "missing":
        return input_checks.MISSING_ASSET, "源文件或目录不存在", 0, ""
    if kind == "denied":
        return input_checks.DENIED, "源路径是符号链接或无法安全打开", 0, ""
    if kind == "unsupported":
        return input_checks.UNSUPPORTED_FORMAT, "源路径不是普通文件或目录", 0, ""
    limit = int(INPUT_LIMIT_BYTES)
    try:
        if kind == "file":
            size = path.stat().st_size
            if size > limit:
                return input_checks.OVERSIZE, "文件超过大小限制", size, "file"
            # 实际打开对象核验：不跟随符号链接，比较 inode 与路径一致。
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags)
            try:
                opened = os.fstat(fd)
                on_path = os.lstat(path)
                if (opened.st_dev, opened.st_ino) != (on_path.st_dev, on_path.st_ino):
                    return input_checks.DENIED, "实际打开对象与路径不一致", size, "file"
            finally:
                os.close(fd)
            return input_checks.READY, "", size, "file"
        safe, size = _directory_safe(path)
        if not safe:
            return input_checks.DENIED, "目录内含符号链接或特殊文件", 0, ""
        if size > limit:
            return input_checks.OVERSIZE, "目录超过大小限制", size, "dir"
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            opened = os.fstat(fd)
            on_path = os.lstat(path)
            if (opened.st_dev, opened.st_ino) != (on_path.st_dev, on_path.st_ino):
                return input_checks.DENIED, "实际打开对象与路径不一致", size, "dir"
        finally:
            os.close(fd)
        return input_checks.READY, "", size, "dir"
    except OSError:
        return input_checks.DENIED, "无法读取源路径", 0, kind if kind in ("file", "dir") else ""


def _digest_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    with Path(path).open("rb") as handle:
        while chunk := handle.read(CHUNK):
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest()[:16], total


def _digest_path(path: Path) -> str:
    from vsagent.core.agent.state.ledger import fingerprint_path

    return fingerprint_path(path)


def _asset_targets(entry: Any) -> dict[str, Path]:
    """登记条目可导出的受控逻辑资源名到实际路径。"""
    targets: dict[str, Path] = {}
    raw_path = getattr(entry, "path", None)
    path = Path(raw_path) if raw_path is not None else None
    meta = getattr(entry, "meta", None) or {}
    declared = meta.get("assets") if isinstance(meta, dict) else None
    if isinstance(declared, dict) and path is not None:
        base = path if path.is_dir() else path.parent
        root = base.resolve()
        for name, value in declared.items():
            asset_name = str(name).strip()
            if not asset_name or not _SAFE_TOKEN.fullmatch(asset_name):
                continue
            if not isinstance(value, str) or not value.strip():
                continue
            relative = Path(value.strip())
            if relative.is_absolute() or ".." in relative.parts:
                continue
            candidate = (base / relative).resolve()
            if candidate == root or root not in candidate.parents:
                continue
            if candidate.is_file() and not candidate.is_symlink():
                targets[asset_name] = candidate
            elif candidate.is_dir() and not candidate.is_symlink():
                targets[asset_name] = candidate
    if path is not None:
        if path.is_file():
            targets.setdefault("source", path)
        elif path.is_dir():
            targets.setdefault("source", path)
            try:
                for child in sorted(path.iterdir(), key=lambda item: item.name):
                    if (
                        child.is_file()
                        and not child.is_symlink()
                        and _SAFE_TOKEN.fullmatch(child.name)
                    ):
                        targets.setdefault(child.name, child)
            except OSError:
                pass
    return targets


def attachments_for(session: Session) -> list[dict[str, Any]]:
    """当前用户消息里的普通附件入口；不扫描历史消息或模型文字。"""
    for message in reversed(session.messages):
        if message.role != "user":
            continue
        out: list[dict[str, Any]] = []
        for part in message.parts:
            if part.type is not PartType.FILE or not part.file_path:
                continue
            out.append({
                "path": Path(part.file_path).expanduser(),
                "message_id": message.id,
                "part_id": part.id,
                "label": str(part.text or "").strip(),
            })
        return out
    return []


@dataclass
class PlannedResource:
    """一个槽位/资源组合的准备计划。"""

    slot: str
    ref: str
    asset: str
    state: str
    required: bool
    description: str = ""
    version: str = ""
    reason: str = ""
    resource_type: str = ""
    source: Path | None = None
    source_type: str = "delegation"
    evidence: dict[str, Any] = field(default_factory=dict)
    size: int = 0
    filename: str = ""

    def manifest_row(self, path: str | None = None) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "ref": self.ref,
            "asset": self.asset,
            "resource_type": self.resource_type,
            "version": self.version,
            "state": self.state,
            "required": bool(self.required),
            "path": path,
            "readonly": True,
            "reason": self.reason,
        }


def _ledger_table(ledger: Any) -> dict[str, Any]:
    if ledger is None:
        return {}
    reconcile = getattr(ledger, "reconcile", None)
    if callable(reconcile):
        reconcile()
    entries = getattr(ledger, "entries", None)
    if not callable(entries):
        return {}
    try:
        try:
            rows = entries(include_archived=True, include_inactive=True)
        except TypeError:
            rows = entries()
        return {str(getattr(entry, "handle", "")): entry for entry in rows}
    except Exception:
        return {}


def _stable_filename(ref: str, asset: str, version: str, source: Path, kind: str) -> str:
    prefix = f"{_safe_name(ref, 32)}--{_safe_name(asset, 24)}--{_safe_name(version or 'v0', 20)}"
    base = _safe_name(source.name, 56)
    name = f"{prefix}--{base}"
    if len(name) > 150:
        name = name[:150].rstrip("._-")
    return name


def _requested_assets(spec: input_checks.InputSpec) -> tuple[str, ...] | None:
    if spec.assets is None:
        return None
    if not spec.assets:
        return ()
    return tuple(spec.assets)


def _issue_plans(spec: input_checks.InputSpec, issue: input_checks.InputIssue) -> list[PlannedResource]:
    requested = _requested_assets(spec)
    assets: tuple[str, ...] = requested if requested else (("metadata",) if requested == () else ("source",))
    ref_value = spec.ref if issue.code != input_checks.INVALID_REF else ""
    return [
        PlannedResource(
            slot=spec.slot, ref=ref_value, asset=asset,
            state=issue.code, required=spec.required,
            description=spec.description, reason=issue.detail,
            source_type=spec.source,
        )
        for asset in assets
    ]


def plan_specs(
    specs: Iterable[input_checks.InputSpec],
    ledger: Any,
    *,
    issues: Iterable[input_checks.InputIssue] = (),
) -> list[PlannedResource]:
    """只做核对与规划，不写盘；派发前预检与清单准备共用这一份逻辑。"""
    items = tuple(specs)
    issue_list = list(issues)
    if not issue_list:
        issue_list = list(input_checks.validate_specs(items, ledger))
    by_slot = {}
    for issue in issue_list:
        by_slot.setdefault(issue.slot, issue)
    table = _ledger_table(ledger)
    plans: list[PlannedResource] = []
    for spec in items:
        issue = by_slot.get(spec.slot)
        if issue is not None:
            plans.extend(_issue_plans(spec, issue))
            continue
        entry = table.get(spec.ref)
        if entry is None:
            plans.extend(_issue_plans(spec, input_checks.InputIssue(
                spec.slot, spec.ref, input_checks.UNKNOWN_REF, "登记表里没有这一条", spec.required,
            )))
            continue
        requested = _requested_assets(spec)
        meta_path = getattr(entry, "path", None)
        entry_version = str(
            getattr(entry, "content_fingerprint", "")
            or getattr(entry, "fingerprint", "")
            or ""
        )
        targets = _asset_targets(entry)
        if requested == ():
            plans.append(PlannedResource(
                slot=spec.slot, ref=spec.ref, asset="metadata",
                state=input_checks.METADATA_ONLY, required=spec.required,
                description=spec.description, version=entry_version,
                reason="仅登记元数据", source_type=spec.source,
                evidence={"handle": spec.ref, "status": getattr(entry, "status", ""),
                          "source_type": spec.source},
            ))
            continue
        if requested is None:
            if meta_path is None or not targets:
                plans.append(PlannedResource(
                    slot=spec.slot, ref=spec.ref, asset="source",
                    state=input_checks.METADATA_ONLY, required=spec.required,
                    description=spec.description, version=entry_version,
                    reason="对象没有可导出文件，仅登记元数据",
                    source_type=spec.source,
                    evidence={"handle": spec.ref, "status": getattr(entry, "status", ""),
                              "source_type": spec.source},
                ))
                continue
            assets: tuple[str, ...] = ("source",)
        else:
            assets = requested
        for asset in assets:
            target = targets.get(asset)
            if target is None:
                plans.append(PlannedResource(
                    slot=spec.slot, ref=spec.ref, asset=asset,
                    state=input_checks.MISSING_ASSET, required=spec.required,
                    description=spec.description, version=entry_version,
                    reason="对象没有该逻辑资源", source_type=spec.source,
                    evidence={"handle": spec.ref, "status": getattr(entry, "status", ""),
                              "source_type": spec.source, "source_path": str(target or "")},
                ))
                continue
            state, detail, size, kind = _inspect_source(target)
            version = entry_version or ""
            if state == input_checks.READY:
                try:
                    if kind == "file":
                        version, measured = _digest_file(target)
                        if measured != size:
                            state, detail = input_checks.STAGE_FAILED, "文件大小在检查时发生变化"
                    elif not version:
                        version = _digest_path(target)
                except OSError:
                    state, detail = input_checks.STAGE_FAILED, "无法计算输入版本"
            plan = PlannedResource(
                slot=spec.slot, ref=spec.ref, asset=asset,
                state=state, required=spec.required,
                description=spec.description, version=version,
                reason=detail, resource_type=kind,
                source=target if state == input_checks.READY else None,
                source_type=spec.source, size=size,
                evidence={
                    "handle": spec.ref,
                    "status": getattr(entry, "status", ""),
                    "fingerprint": getattr(entry, "fingerprint", ""),
                    "content_fingerprint": getattr(entry, "content_fingerprint", ""),
                    "source_type": spec.source,
                    "source_path": str(target),
                },
            )
            if state == input_checks.READY:
                plan.filename = _stable_filename(spec.ref, asset, version, target, kind)
            plans.append(plan)
    _apply_total_limit(plans)
    return plans


def _apply_total_limit(plans: list[PlannedResource]) -> None:
    limit = int(TASK_INPUT_LIMIT_BYTES)
    total = 0
    for plan in plans:
        if plan.state != input_checks.READY:
            continue
        if total + plan.size > limit:
            plan.state = input_checks.OVERSIZE
            plan.reason = "任务输入总量超过限制"
            plan.source = None
            plan.resource_type = ""
            plan.filename = ""
            continue
        total += plan.size


def plan_attachments(session: Session) -> list[PlannedResource]:
    plans: list[PlannedResource] = []
    for index, item in enumerate(attachments_for(session), start=1):
        source: Path = item["path"]
        slot = f"attachment_{index}"
        ref_value = f"attachment:{index}"
        state, detail, size, kind = _inspect_source(source)
        version = ""
        if state == input_checks.READY:
            try:
                if kind == "file":
                    version, measured = _digest_file(source)
                    if measured != size:
                        state, detail = input_checks.STAGE_FAILED, "附件大小在检查时发生变化"
                else:
                    version = _digest_path(source)
            except OSError:
                state, detail = input_checks.STAGE_FAILED, "无法读取附件"
        filename = ""
        if state == input_checks.READY:
            filename = _stable_filename(ref_value, "source", version, source, kind)
        plans.append(PlannedResource(
            slot=slot, ref=ref_value, asset="source", state=state, required=False,
            description=str(item.get("label") or "").strip(),
            version=version, reason=detail, resource_type=kind,
            source=source if state == input_checks.READY else None,
            source_type="attachment", size=size, filename=filename,
            evidence={
                "source_type": "attachment",
                "source_path": str(source),
                "message_id": item.get("message_id", ""),
                "part_id": item.get("part_id", ""),
            },
        ))
    _apply_total_limit(plans)
    return plans


def plan_session_inputs(session: Session, ledger: Any) -> list[PlannedResource]:
    """收集声明的槽位与当前用户消息附件，取并集并逐项规划。"""
    declared = input_checks.specs_from_session(
        getattr(session, "input_refs", None),
        getattr(session, "input_specs", None),
    )
    issue_plans: list[PlannedResource] = []
    for issue in declared.issues:
        slot_spec = input_checks.InputSpec(
            slot=issue.slot or "inputs", ref=issue.ref, required=issue.required,
            assets=() if issue.asset == "metadata" else None,
        )
        issue_plans.extend(_issue_plans(slot_spec, issue))
    plans = issue_plans + plan_specs(declared.specs, ledger)
    plans.extend(plan_attachments(session))
    _apply_total_limit(plans)
    return plans


def _file_digest_and_size(path: Path) -> tuple[str, int]:
    return _digest_file(path)


def _copy_file_verified(source: Path, target: Path, expected: str) -> tuple[bool, str, str]:
    """复制单文件到临时名并验证长度、摘要与源未变；返回（成功, 摘要, 详情）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        before = os.lstat(source)
        digest, size = _digest_file(source)
        if expected and digest != expected:
            return False, digest, "源文件与登记版本不一致"
        hasher = hashlib.sha256()
        total = 0
        with source.open("rb") as reader, target.open("wb") as writer:
            while chunk := reader.read(CHUNK):
                writer.write(chunk)
                hasher.update(chunk)
                total += len(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        copied = hasher.hexdigest()[:16]
        if total != size or copied != digest:
            return False, copied, "临时副本长度或摘要不一致"
        target_digest, target_size = _digest_file(target)
        if target_size != size or target_digest != digest:
            return False, target_digest, "落盘副本校验失败"
        after = os.lstat(source)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
        ):
            return False, digest, "复制期间源文件发生变化"
        try:
            os.chmod(target, 0o444)
        except OSError:
            pass
        return True, digest, ""
    except OSError:
        return False, "", "复制输入文件失败"


def _copy_dir_verified(source: Path, target: Path, expected: str) -> tuple[bool, str, str]:
    try:
        before = _digest_path(source)
        if expected and before != expected:
            return False, before, "源目录与登记版本不一致"
        target.mkdir(parents=True, exist_ok=False)
        for root, dirs, files in os.walk(source, followlinks=False):
            base = Path(root)
            relative = base.relative_to(source)
            destination = target / relative
            destination.mkdir(parents=True, exist_ok=True)
            for name in dirs:
                if (base / name).is_symlink():
                    return False, before, "目录内含符号链接"
            for name in files:
                child = base / name
                if child.is_symlink() or not child.is_file():
                    return False, before, "目录内含特殊文件"
                out = destination / name
                with child.open("rb") as reader, out.open("wb") as writer:
                    while chunk := reader.read(CHUNK):
                        writer.write(chunk)
                    writer.flush()
                    os.fsync(writer.fileno())
                try:
                    os.chmod(out, 0o444)
                except OSError:
                    pass
        after = _digest_path(source)
        copied = _digest_path(target)
        if after != before or copied != before:
            return False, copied, "目录副本校验失败或源在复制期间变化"
        return True, copied, ""
    except OSError:
        return False, "", "复制输入目录失败"


def _stage_resource(plan: PlannedResource, stage_dir: Path) -> tuple[Path | None, str, str]:
    if plan.source is None or plan.state != input_checks.READY:
        return None, plan.state, plan.reason
    target = stage_dir / plan.resource_type / plan.filename
    if plan.resource_type == "file":
        ok, digest, detail = _copy_file_verified(plan.source, target, plan.version)
    elif plan.resource_type == "dir":
        ok, digest, detail = _copy_dir_verified(plan.source, target, plan.version)
    else:
        return None, input_checks.UNSUPPORTED_FORMAT, "不支持的资源类型"
    if not ok:
        return None, input_checks.STAGE_FAILED, detail or "输入准备失败"
    return target, input_checks.READY, ""


def _target_matches(target: Path, plan: PlannedResource) -> bool:
    if not target.exists() or target.is_symlink():
        return False
    if plan.resource_type == "file":
        if not target.is_file():
            return False
        digest, _size = _digest_file(target)
        return digest == plan.version
    if plan.resource_type == "dir":
        if not target.is_dir():
            return False
        try:
            return _digest_path(target) == plan.version
        except OSError:
            return False
    return False


def _move_staged(staged: Path, target: Path) -> tuple[bool, str]:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not target.is_symlink():
            if target.is_dir() and not staged.is_dir():
                return False, "目标任务路径类型冲突"
            if staged.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        os.replace(staged, target)
        return True, ""
    except OSError:
        return False, "发布输入副本失败"


def _cleanup_obsolete(inputs_dir: Path, keep: set[str]) -> None:
    if not inputs_dir.is_dir():
        return
    try:
        for item in list(inputs_dir.iterdir()):
            if item.name in keep or item.name.startswith("."):
                continue
            try:
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink()
            except OSError:
                continue
    except OSError:
        return


def _empty_manifest() -> dict[str, Any]:
    return {"schema_version": MANIFEST_SCHEMA_VERSION, "revision": 0, "inputs": []}


def _session_signature(session: Session) -> str:
    payload = {
        "refs": dict(sorted((getattr(session, "input_refs", {}) or {}).items())),
        "specs": dict(sorted((getattr(session, "input_specs", {}) or {}).items())),
        "attachments": [
            str(item.get("path") or "")
            for item in attachments_for(session)
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=_json_default)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def materialize_inputs(
    session: Session,
    workspace: "TaskWorkspace | None" = None,
    *,
    ledger: Any = None,
    project: Path | None = None,
    attachments_only: bool = False,
) -> dict[str, Any]:
    """解析、校验并原子发布任务输入副本与只读清单。"""
    if workspace is None:
        if not is_task_workspace(session):
            raise ToolError("这个会话不使用任务工作空间，没有可准备的输入")
        root = zone_root(session, project)
        project_root_path = (project or project_root()).resolve()
        workspace = TaskWorkspace(
            session_id=session.id,
            task_id=str(session.logical_task_id or session.task_id or "task"),
            attempt=max(1, int(getattr(session, "task_attempt", 0) or 1)),
            root=root, inputs=root / "inputs", work=root / "work",
            outputs=root / "outputs", tmp=root / "tmp",
            references=rules_home(project_root_path) / "references",
            project=project_root_path,
            role=_role_name(session),
        )
        workspace.ensure()
    root = workspace.root
    lock = _lock_for(root)
    for _attempt in range(3):
        session_signature = _session_signature(session)
        with lock:
            legacy = _manifest_legacy(root)
            if legacy:
                old = None
            else:
                old = read_manifest(root)
            base_revision = int(old["revision"]) if old else 0
            old_entries = [dict(row) for row in old["inputs"]] if old else []
        if legacy:
            if not (session.input_refs or attachments_for(session)):
                return {
                    "manifest": _empty_manifest(), "revision": 0,
                    "plans": [], "changed": False, "legacy": True,
                }
            raise ToolError(
                "旧版 inputs.json 无法按当前格式读取；原文件保持未动，请新建任务尝试后再准备输入"
            )
        if attachments_only:
            plans = plan_attachments(session)
            preserved_entries = [
                dict(row) for row in old_entries
                if not str(row.get("slot") or "").startswith("attachment_")
            ] if old else []
        else:
            plans = plan_session_inputs(session, ledger)
            preserved_entries = []
        stage_root = workspace.tmp / f"stage-{os.getpid()}-{threading.get_ident()}-{time.monotonic_ns()}"
        try:
            stage_root.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(workspace.inputs, 0o755)
            except OSError:
                pass
            staging: dict[int, Path] = {}
            for index, plan in enumerate(plans):
                if plan.state != input_checks.READY:
                    continue
                final = workspace.inputs / plan.filename
                if _target_matches(final, plan):
                    continue
                staged, state, detail = _stage_resource(plan, stage_root)
                if staged is None:
                    plan.state = state
                    plan.reason = detail
                    plan.source = None
                    plan.resource_type = ""
                    plan.filename = ""
                    continue
                staging[index] = staged
            with lock:
                if _manifest_legacy(root):
                    continue
                current = read_manifest(root)
                current_revision = int(current["revision"]) if current else 0
                if current is not None and current_revision != base_revision:
                    continue
                if _session_signature(session) != session_signature:
                    continue
                paths: dict[int, str] = {}
                for index, plan in enumerate(plans):
                    if plan.state != input_checks.READY:
                        continue
                    final = workspace.inputs / plan.filename
                    if index in staging:
                        ok, detail = _move_staged(staging[index], final)
                        if not ok:
                            plan.state = input_checks.STAGE_FAILED
                            plan.reason = detail
                            plan.source = None
                            plan.resource_type = ""
                            plan.filename = ""
                            continue
                    elif not _target_matches(final, plan):
                        plan.state = input_checks.STAGE_FAILED
                        plan.reason = "已有输入副本与当前版本不一致"
                        plan.source = None
                        plan.resource_type = ""
                        plan.filename = ""
                        continue
                    relative = Path(os.path.relpath(final, workspace.work)).as_posix()
                    paths[index] = relative
                new_entries = preserved_entries + [
                    plan.manifest_row(paths.get(index))
                    for index, plan in enumerate(plans)
                ]
                changed = old is None or old_entries != new_entries
                if changed:
                    revision = (base_revision + 1) if old is not None else (1 if new_entries else 0)
                    manifest = {
                        "schema_version": MANIFEST_SCHEMA_VERSION,
                        "revision": revision,
                        "inputs": new_entries,
                    }
                else:
                    revision = base_revision
                    manifest = current or _empty_manifest()
                if changed or old is None:
                    _write_json(root / MANIFEST_NAME, manifest)
                audit = {
                    "schema_version": MANIFEST_SCHEMA_VERSION,
                    "revision": revision,
                    "session": workspace.session_id,
                    "task": workspace.task_id,
                    "attempt": workspace.attempt,
                    "preserved_inputs": len(preserved_entries),
                    "inputs": [
                        {
                            "slot": plan.slot,
                            "ref": plan.ref,
                            "asset": plan.asset,
                            "state": plan.state,
                            "reason": plan.reason,
                            "version": plan.version,
                            "resource_type": plan.resource_type,
                            "source_type": plan.source_type,
                            "description": plan.description,
                            "required": plan.required,
                            "target": paths.get(index) or "",
                            "filename": plan.filename,
                            "evidence": dict(plan.evidence),
                        }
                        for index, plan in enumerate(plans)
                    ],
                }
                audit_path = private_audit_path(root, workspace.attempt)
                if changed or old is None or not audit_path.is_file():
                    _write_json(audit_path, audit)
                if changed:
                    keep = {
                        Path(row["path"]).name for row in new_entries if row.get("path")
                    }
                    _cleanup_obsolete(workspace.inputs, keep)
                try:
                    os.chmod(workspace.inputs, 0o555)
                except OSError:
                    pass
                return {
                    "manifest": manifest,
                    "revision": revision,
                    "plans": plans,
                    "changed": changed,
                    "legacy": False,
                }
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)
    current = read_manifest(root) or _empty_manifest()
    return {
        "manifest": current,
        "revision": int(current.get("revision") or 0),
        "plans": [], "changed": False, "conflict": True,
    }


@dataclass(frozen=True)
class TaskWorkspace:
    """一个任务尝试的目录与只读输入清单。"""

    session_id: str
    task_id: str
    attempt: int
    root: Path
    inputs: Path
    work: Path
    outputs: Path
    tmp: Path
    references: Path
    project: Path = Path(".")
    role: str = ""

    @property
    def owner(self) -> dict[str, Any]:
        return {"session": self.session_id, "task": self.task_id, "attempt": self.attempt}

    def ensure(self) -> "TaskWorkspace":
        """创建目录、写所有权标记；输入复制与清单发布由 materialize_inputs 负责。"""
        root = self.root
        if root.is_symlink() or self.work.is_symlink() or self.references.is_symlink():
            raise ToolError("任务工作空间包含符号链接，拒绝使用")
        for folder in (root, self.inputs, self.work, self.outputs, self.tmp):
            folder.mkdir(parents=True, exist_ok=True)
            if folder.is_symlink():
                raise ToolError(f"任务工作空间目录是符号链接：{folder}")
        marker = root / "owner.json"
        if marker.is_file():
            try:
                saved = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = {}
            if saved and saved != self.owner:
                raise ToolError("任务工作空间属于另一个任务，拒绝复用")
        marker.write_text(json.dumps(self.owner, ensure_ascii=False), encoding="utf-8")
        return self

    def manifest(self) -> dict[str, Any] | None:
        return read_manifest(self.root)

    def manifest_revision(self) -> int:
        try:
            manifest = read_manifest(self.root)
        except ToolError:
            return 0
        return int(manifest.get("revision") or 0) if manifest else 0

    def input_entries(self) -> tuple[dict[str, Any], ...]:
        try:
            manifest = read_manifest(self.root)
        except ToolError:
            return ()
        if not manifest:
            return ()
        return tuple(dict(row) for row in manifest.get("inputs") or ())

    def input_paths(self) -> tuple[Path, ...]:
        """清单中 ready 项的只读任务路径；未就绪、被撤权的项不在范围内。"""
        base = self.inputs.resolve()
        found: list[Path] = []
        for row in self.input_entries():
            if str(row.get("state") or "") != input_checks.READY:
                continue
            raw = str(row.get("path") or "").strip()
            if not raw or Path(raw).is_absolute():
                continue
            candidate = (self.work / raw).resolve()
            if candidate != base and base not in candidate.parents:
                continue
            if not candidate.exists():
                continue
            if candidate not in found:
                found.append(candidate)
        return tuple(sorted(found))

    def reference_names(self) -> tuple[str, ...]:
        """本角色获准且真实存在的参考主题名，按映射顺序返回。"""
        allowed = _role_reference_topics(self.role, root=self.project)
        if not allowed or not self.references.is_dir():
            return ()
        out: list[str] = []
        for name, _description in allowed:
            path = self.references / name
            if path.is_symlink() or not path.is_file():
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(self.references.resolve()):
                continue
            if not resolved.stat().st_size:
                continue
            out.append(name)
        return tuple(out)

    def env_text(self) -> str:
        """任务资源视图：与循环环境说明共用同一构造入口。"""
        try:
            manifest = read_manifest(self.root)
        except ToolError:
            return render_resource_view(
                _empty_manifest(), self.work, self.outputs,
                legacy_notice="旧输入清单不可读，原文件保持未动",
                reference_names=self.reference_names(),
            )
        return render_resource_view(
            manifest or _empty_manifest(), self.work, self.outputs,
            reference_names=self.reference_names(),
        )

    def cleanup_tmp(self) -> None:
        """只清本次自建的临时目录；工作、输入、输出与参考都保留。"""
        if not self.tmp.is_dir():
            return
        for path in self.tmp.iterdir():
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except OSError:
                continue


def render_resource_view(
    manifest: dict[str, Any],
    work: Path,
    outputs: Path,
    *,
    legacy_notice: str = "",
    reference_names: tuple[str, ...] = (),
) -> str:
    """按产品原文 B 渲染任务资源视图；缺失项不展示宿主路径。"""
    rows = [dict(row) for row in (manifest.get("inputs") or ()) if isinstance(row, dict)]
    revision = int(manifest.get("revision") or 0)
    ready: list[str] = []
    metadata: list[str] = []
    unavailable: list[str] = []
    for row in rows:
        slot = str(row.get("slot") or "")
        ref = str(row.get("ref") or "")
        asset = str(row.get("asset") or "")
        state = str(row.get("state") or "")
        required = bool(row.get("required", True))
        if state == input_checks.READY and row.get("path"):
            ready.append(f"{slot}（{ref}，{asset}）→ {row.get('path')}")
        elif state == input_checks.METADATA_ONLY:
            description = str(row.get("description") or "").strip()
            label = f"{slot}（{ref}）"
            metadata.append(f"{label}：{description}" if description else label)
        else:
            effect = "必需，阻塞依赖该输入的工作" if required else "可选，仅影响相关步骤"
            unavailable.append(f"{slot}（{ref or '未识别'}，{state}，{effect}）")
    if legacy_notice:
        unavailable.append(legacy_notice)
    ready_text = "；".join(ready) if ready else "无"
    metadata_text = "；".join(metadata) if metadata else "无"
    unavailable_text = "；".join(unavailable) if unavailable else "无"
    return "\n".join(
        (
            f"本次输入清单版本　{revision}",
            f"可直接使用的文件　{ready_text}",
            f"仅可参考的登记信息　{metadata_text}",
            f"缺少或受限的资源及影响　{unavailable_text}",
            f"工作目录　{work}",
            f"交付目录　{outputs}",
            f"可按需读取的参考主题为 {'、'.join(reference_names) or '无'}。",
            "登记信息与可读文件分开列出。只能使用当前获准的资源。原始输入保持只读。",
        )
    )


def workspace_for(
    session: Session,
    project: Path | None = None,
    *,
    ledger: Any = None,
    prepare: bool = True,
) -> TaskWorkspace | None:
    """按真实会话身份取任务工作空间；非任务会话返回 None。"""
    if not is_task_workspace(session):
        return None
    project_root_path = (project or project_root()).resolve()
    root = zone_root(session, project_root_path)
    workspace = TaskWorkspace(
        session_id=session.id,
        task_id=str(session.logical_task_id or session.task_id or "task"),
        attempt=max(1, int(getattr(session, "task_attempt", 0) or 1)),
        root=root,
        inputs=root / "inputs",
        work=root / "work",
        outputs=root / "outputs",
        tmp=root / "tmp",
        references=rules_home(project_root_path) / "references",
        project=project_root_path,
        role=_role_name(session),
    )
    workspace.ensure()
    if not prepare:
        return workspace
    has_manifest = (root / MANIFEST_NAME).is_file()
    if ledger is None and has_manifest:
        if attachments_for(session):
            materialize_inputs(
                session, workspace, ledger=None,
                project=project_root_path, attachments_only=True,
            )
        return workspace
    try:
        materialize_inputs(session, workspace, ledger=ledger, project=project_root_path)
    except ToolError:
        if _manifest_legacy(root) and not (session.input_refs or attachments_for(session)):
            return workspace
        raise
    return workspace
