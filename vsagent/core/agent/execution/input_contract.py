"""RT5-S01 C1 输入对象契约与分类验证（rt5-parallel-contracts/1.0.0）。

工作区用本模块生成唯一输入描述（InputObject），并只按对象类型验证：
普通文件流式取摘要；普通目录/报告目录按规范相对路径排序核对获准成员和
内容版本；绝不对目录调用 read_bytes。宿主与隔离进程共用同一描述和摘要
公式；授权边界仍由工作区只读副本与隔离挂载保证。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

CONTRACT_VERSION = "rt5-parallel-contracts/1.0.0"
INPUT_OBJECT_VERSION = "c1/1.0.0"
REPORT_MANIFEST_NAME = "report_manifest.json"
REPORT_MANIFEST_SCHEMA = "rt5-synthetic-report-dir/1"

KIND_FILE = "file"
KIND_DIR = "dir"
KIND_REPORT_DIR = "report_dir"
KIND_REGISTERED = "registered"
KIND_UNAVAILABLE = "unavailable"
INPUT_KINDS = (KIND_FILE, KIND_DIR, KIND_REPORT_DIR, KIND_REGISTERED, KIND_UNAVAILABLE)

STATE_READY = "ready"
STATE_MISSING = "missing"
STATE_CHANGED = "changed"
STATE_DENIED = "denied"
STATE_UNSUPPORTED = "unsupported"
INPUT_STATES = (STATE_READY, STATE_MISSING, STATE_CHANGED, STATE_DENIED, STATE_UNSUPPORTED)

ACCESS_READ_ONLY = "read_only"
ACCESS_READ_WRITE = "read_write"
ACCESS_MODES = (ACCESS_READ_ONLY, ACCESS_READ_WRITE)

INPUT_FIELDS = (
    "ref", "kind", "purpose", "access", "members", "entrypoint",
    "version", "readonly", "state", "reason", "impact",
)
CHUNK = 1024 * 1024


class InputContractError(ValueError):
    """输入对象字段或声明不满足 C1 契约。"""


@dataclass(frozen=True)
class InputObject:
    ref: str
    kind: str
    purpose: str = ""
    access: str = ACCESS_READ_ONLY
    members: tuple[str, ...] = ()
    entrypoint: str = ""
    version: str = ""
    readonly: bool = False
    state: str = STATE_READY
    reason: str = ""
    impact: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "kind": self.kind,
            "purpose": self.purpose,
            "access": self.access,
            "members": list(self.members),
            "entrypoint": self.entrypoint,
            "version": self.version,
            "readonly": bool(self.readonly),
            "state": self.state,
            "reason": self.reason,
            "impact": self.impact,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "InputObject":
        if not isinstance(raw, Mapping):
            raise InputContractError("输入对象必须是映射")
        keys = set(raw.keys())
        expected = set(INPUT_FIELDS)
        if keys != expected:
            missing = sorted(expected - keys)
            extra = sorted(keys - expected)
            raise InputContractError(
                f"输入对象字段不符合 C1：缺少 {missing}，多余 {extra}"
            )
        ref = raw["ref"]
        kind = raw["kind"]
        state = raw["state"]
        access = raw["access"]
        if not isinstance(ref, str) or not ref.strip():
            raise InputContractError("输入对象 ref 必须是非空字符串")
        if kind not in INPUT_KINDS:
            raise InputContractError(f"输入对象 kind 非法：{kind!r}")
        if state not in INPUT_STATES:
            raise InputContractError(f"输入对象 state 非法：{state!r}")
        if access not in ACCESS_MODES:
            raise InputContractError(f"输入对象 access 非法：{access!r}")
        members_raw = raw["members"]
        if not isinstance(members_raw, (list, tuple)):
            raise InputContractError("输入对象 members 必须是数组")
        members: list[str] = []
        for item in members_raw:
            try:
                member = normalize_member(item)
            except ValueError as error:
                raise InputContractError(str(error)) from error
            if member not in members:
                members.append(member)
        members.sort()
        entrypoint = raw["entrypoint"]
        if not isinstance(entrypoint, str):
            raise InputContractError("输入对象 entrypoint 必须是字符串")
        if entrypoint and kind == KIND_REPORT_DIR:
            entrypoint = normalize_member(entrypoint)
        elif entrypoint and kind != KIND_REPORT_DIR:
            entrypoint = ""
        version = raw["version"]
        reason = raw["reason"]
        impact = raw["impact"]
        purpose = raw["purpose"]
        if not all(isinstance(value, str) for value in (version, reason, impact, purpose)):
            raise InputContractError("输入对象文本字段必须是字符串")
        readonly = raw["readonly"]
        if not isinstance(readonly, bool):
            raise InputContractError("输入对象 readonly 必须是布尔值")
        return cls(
            ref=ref, kind=kind, purpose=purpose, access=access,
            members=tuple(members), entrypoint=entrypoint, version=version,
            readonly=readonly, state=state, reason=reason, impact=impact,
        )


@dataclass(frozen=True)
class MemberRecord:
    rel: str
    size: int
    sha256: str
    kind: str = "file"


@dataclass(frozen=True)
class ReportDeclaration:
    entrypoint: str
    members: tuple[str, ...]
    purpose: str = ""
    access: str = ACCESS_READ_ONLY


@dataclass(frozen=True)
class SourceInspection:
    kind: str
    state: str
    reason: str = ""
    version: str = ""
    members: tuple[str, ...] = ()
    entrypoint: str = ""
    purpose: str = ""
    size: int = 0
    records: tuple[MemberRecord, ...] = ()


@dataclass(frozen=True)
class Verification:
    state: str
    reason: str = ""
    version: str = ""
    entrypoint_readable: bool = False


def normalize_member(raw: Any) -> str:
    """规范化为 POSIX 相对成员路径；拒绝绝对路径、..、.、空段、反斜杠。"""
    if not isinstance(raw, str):
        raise ValueError("成员路径必须是字符串")
    text = raw.strip()
    if not text or "\x00" in text or "\\" in text:
        raise ValueError("成员路径不能为空或包含控制字符/反斜杠")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("成员路径不能包含控制字符")
    if text.startswith("/") or text.endswith("/"):
        raise ValueError("成员路径必须是相对路径且不能以斜杠结尾")
    parts = text.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise ValueError("成员路径不能包含 .、.. 或空段")
    return "/".join(parts)


def directory_version(records: Iterable[MemberRecord]) -> str:
    """与隔离探测一致的目录内容版本：按规范相对路径排序，含类型与内容摘要。"""
    hasher = hashlib.sha256()
    for record in sorted(records, key=lambda item: item.rel):
        hasher.update(record.rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(record.kind.encode("ascii"))
        hasher.update(b"\0")
        hasher.update(record.sha256.encode("ascii"))
        hasher.update(b"\0")
    return hasher.hexdigest()


def stream_file_digest(path: Path) -> tuple[str, int]:
    """仅对普通文件流式取 SHA-256；不跟随符号链接，不读取特殊文件。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("不是普通文件")
        hasher = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb", closefd=False) as handle:
            while chunk := handle.read(CHUNK):
                hasher.update(chunk)
                total += len(chunk)
        return hasher.hexdigest(), total
    finally:
        os.close(fd)


def _absolute_no_link(path: Path) -> tuple[Path | None, str]:
    text = str(path)
    absolute = Path(os.path.abspath(os.path.expanduser(text)))
    try:
        real = Path(os.path.realpath(absolute))
    except OSError:
        return None, "denied"
    if absolute != real:
        return None, "symlink_or_escape"
    return absolute, ""


def _lstat_kind(path: Path) -> tuple[str, os.stat_result | None]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "denied", None
    if stat.S_ISLNK(info.st_mode):
        return "symlink", info
    if stat.S_ISREG(info.st_mode):
        return "file", info
    if stat.S_ISDIR(info.st_mode):
        return "dir", info
    return "special", info


def _read_regular_json(path: Path) -> tuple[Any, str]:
    kind, _info = _lstat_kind(path)
    if kind != "file":
        return None, "report_manifest_invalid"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
        try:
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw = handle.read(1024 * 1024)
        finally:
            os.close(fd)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None, "report_manifest_invalid"
    return data, ""


def _declaration_from_mapping(
    raw: Mapping[str, Any], *, from_manifest: bool
) -> tuple[ReportDeclaration | None, str, str]:
    """返回 (declaration, state, reason)。"""
    if from_manifest:
        if raw.get("schema") != REPORT_MANIFEST_SCHEMA:
            return None, STATE_UNSUPPORTED, "report_manifest_schema"
    raw_members = raw.get("members")
    if not isinstance(raw_members, (list, tuple)) or not raw_members:
        return None, STATE_MISSING, "report_members_missing"
    members: list[str] = []
    for item in raw_members:
        try:
            member = normalize_member(item)
        except ValueError:
            return None, STATE_DENIED, "member_out_of_bounds"
        if member in members:
            return None, STATE_DENIED, "duplicate_member"
        members.append(member)
    members.sort()
    raw_entry = raw.get("entrypoint")
    if not isinstance(raw_entry, str) or not raw_entry.strip():
        return None, STATE_MISSING, "report_entrypoint_missing"
    try:
        entrypoint = normalize_member(raw_entry)
    except ValueError:
        return None, STATE_DENIED, "entrypoint_out_of_bounds"
    if entrypoint not in members:
        return None, STATE_DENIED, "report_entrypoint_unlisted"
    access = raw.get("access", ACCESS_READ_ONLY)
    if access != ACCESS_READ_ONLY:
        return None, STATE_DENIED, "input_access_not_readonly"
    purpose = raw.get("purpose")
    purpose_text = purpose.strip() if isinstance(purpose, str) else ""
    return ReportDeclaration(
        entrypoint=entrypoint, members=tuple(members),
        purpose=purpose_text, access=access,
    ), STATE_READY, ""


def _scan_regular_tree(root: Path) -> tuple[list[tuple[str, Path]], str, str]:
    """不跟随链接遍历目录，返回 ([(相对路径, 绝对路径)], state, reason)。"""
    files: list[tuple[str, Path]] = []
    stack: list[tuple[Path, tuple[str, ...]]] = [(root, ())]
    while stack:
        current, parts = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda item: item.name)
        except OSError:
            return [], STATE_DENIED, "unreadable_directory"
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                return [], STATE_DENIED, "unreadable_directory"
            rel = "/".join(parts + (entry.name,))
            if stat.S_ISLNK(info.st_mode):
                return [], STATE_DENIED, "symlink_rejected"
            if stat.S_ISDIR(info.st_mode):
                stack.append((Path(entry.path), parts + (entry.name,)))
            elif stat.S_ISREG(info.st_mode):
                try:
                    normalize_member(rel)
                except ValueError:
                    return [], STATE_DENIED, "member_out_of_bounds"
                files.append((rel, Path(entry.path)))
            else:
                return [], STATE_UNSUPPORTED, "special_file"
    files.sort(key=lambda item: item[0])
    return files, STATE_READY, ""


def _digest_record(rel: str, path: Path) -> tuple[MemberRecord | None, str]:
    try:
        digest, size = stream_file_digest(path)
    except OSError:
        return None, "unreadable_member"
    return MemberRecord(rel=rel, size=size, sha256=digest), ""


def _inspect_file(path: Path, info: os.stat_result, limit_bytes: int) -> SourceInspection:
    if info.st_size > limit_bytes:
        return SourceInspection(KIND_FILE, STATE_DENIED, "oversize", size=info.st_size)
    try:
        digest, size = stream_file_digest(path)
    except OSError:
        return SourceInspection(KIND_FILE, STATE_DENIED, "unreadable_file")
    try:
        after = os.lstat(path)
    except OSError:
        return SourceInspection(KIND_FILE, STATE_CHANGED, "changed_while_reading")
    if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
    ) or size != info.st_size:
        return SourceInspection(KIND_FILE, STATE_CHANGED, "changed_while_reading")
    return SourceInspection(
        kind=KIND_FILE, state=STATE_READY, version=digest, size=size,
        records=(MemberRecord(rel="", size=size, sha256=digest),),
    )


def _inspect_directory(
    root: Path,
    *,
    declaration: Mapping[str, Any] | None,
    limit_bytes: int,
) -> SourceInspection:
    manifest_path = root / REPORT_MANIFEST_NAME
    manifest_kind, _manifest_info = _lstat_kind(manifest_path)
    if manifest_kind != "missing":
        kind = KIND_REPORT_DIR
        if manifest_kind != "file":
            state = STATE_DENIED if manifest_kind in ("symlink", "denied") else STATE_UNSUPPORTED
            return SourceInspection(kind, state, "report_manifest_invalid")
        raw, error = _read_regular_json(manifest_path)
        if error or not isinstance(raw, Mapping):
            return SourceInspection(kind, STATE_UNSUPPORTED, error or "report_manifest_invalid")
        declared, state, reason = _declaration_from_mapping(raw, from_manifest=True)
        if declared is None:
            return SourceInspection(kind, state, reason)
        if isinstance(declaration, Mapping) and (
            "entrypoint" in declaration or "members" in declaration
        ):
            declared_meta, meta_state, meta_reason = _declaration_from_mapping(
                declaration, from_manifest=False
            )
            if declared_meta is None:
                return SourceInspection(kind, meta_state, meta_reason)
            if (
                declared_meta.entrypoint != declared.entrypoint
                or declared_meta.members != declared.members
                or (
                    declared_meta.purpose
                    and declared.purpose
                    and declared_meta.purpose != declared.purpose
                )
            ):
                return SourceInspection(kind, STATE_DENIED, "report_declaration_mismatch")
    elif isinstance(declaration, Mapping) and (
        "entrypoint" in declaration or "members" in declaration
    ):
        kind = KIND_REPORT_DIR
        declared, state, reason = _declaration_from_mapping(declaration, from_manifest=False)
        if declared is None:
            return SourceInspection(kind, state, reason)
    else:
        kind = KIND_DIR

    files, scan_state, scan_reason = _scan_regular_tree(root)
    if scan_state != STATE_READY:
        return SourceInspection(kind, scan_state, scan_reason)
    available = {rel: path for rel, path in files}
    if kind == KIND_REPORT_DIR and declared is not None:
        members = declared.members
        entrypoint = declared.entrypoint
        purpose = declared.purpose
    else:
        members = tuple(rel for rel, _path in files)
        entrypoint = ""
        purpose = ""
    records: list[MemberRecord] = []
    total = 0
    for rel in members:
        path = available.get(rel)
        if path is None:
            reason = (
                "report_entrypoint_missing"
                if kind == KIND_REPORT_DIR and rel == entrypoint
                else f"missing_member:{rel}"
            )
            return SourceInspection(kind, STATE_MISSING, reason, members=tuple(members),
                                    entrypoint=entrypoint, purpose=purpose)
        try:
            normalize_member(rel)
        except ValueError:
            return SourceInspection(kind, STATE_DENIED, "member_out_of_bounds")
        record, error = _digest_record(rel, path)
        if record is None:
            return SourceInspection(kind, STATE_DENIED, f"{error}:{rel}")
        if kind == KIND_REPORT_DIR and rel == entrypoint:
            entry_path = root.joinpath(*rel.split("/"))
            if _lstat_kind(entry_path)[0] != "file":
                return SourceInspection(kind, STATE_MISSING, "report_entrypoint_unreadable")
        total += record.size
        if total > limit_bytes:
            return SourceInspection(kind, STATE_DENIED, "oversize", size=total,
                                    members=tuple(members), entrypoint=entrypoint, purpose=purpose)
        records.append(record)
    version = directory_version(records)
    return SourceInspection(
        kind=kind, state=STATE_READY, version=version, members=tuple(sorted(members)),
        entrypoint=entrypoint, purpose=purpose, size=total, records=tuple(records),
    )


def inspect_source(
    path: Path,
    *,
    declaration: Mapping[str, Any] | None = None,
    limit_bytes: int,
) -> SourceInspection:
    """按实际类型检查源对象；不读取目录字节、不跟随链接、不猜入口。"""
    absolute, error = _absolute_no_link(path)
    if absolute is None:
        return SourceInspection(KIND_UNAVAILABLE, STATE_DENIED, error)
    kind, info = _lstat_kind(absolute)
    if kind == "missing":
        return SourceInspection(KIND_UNAVAILABLE, STATE_MISSING, "missing_asset")
    if kind in ("denied", "symlink"):
        return SourceInspection(
            KIND_UNAVAILABLE, STATE_DENIED,
            "symlink_rejected" if kind == "symlink" else "denied",
        )
    if kind == "special":
        return SourceInspection(KIND_UNAVAILABLE, STATE_UNSUPPORTED, "special_file")
    if kind == "file":
        if info is not None and (info.st_mode & 0o444) == 0:
            return SourceInspection(KIND_FILE, STATE_DENIED, "unreadable_file")
        return _inspect_file(absolute, info, limit_bytes)
    try:
        return _inspect_directory(absolute, declaration=declaration, limit_bytes=limit_bytes)
    except OSError:
        return SourceInspection(KIND_UNAVAILABLE, STATE_DENIED, "unreadable_directory")


DETAIL_STATE_MAP = {
    "ready": (STATE_READY, ""),
    "metadata_only": (STATE_READY, ""),
    "invalid_ref": (STATE_DENIED, "invalid_ref"),
    "unknown_ref": (STATE_MISSING, "unknown_ref"),
    "denied": (STATE_DENIED, "denied"),
    "missing_asset": (STATE_MISSING, "missing_asset"),
    "stale_version": (STATE_CHANGED, "stale_version"),
    "oversize": (STATE_DENIED, "oversize"),
    "unsupported_format": (STATE_UNSUPPORTED, "unsupported_format"),
    "stage_failed": (STATE_CHANGED, "stage_failed"),
}


def canonical_from_detail(detail_state: str, detail_reason: str = "") -> tuple[str, str]:
    state, reason = DETAIL_STATE_MAP.get(str(detail_state), (STATE_UNSUPPORTED, "unsupported_format"))
    if reason:
        return state, reason
    return state, ""


def impact_text(state: str, required: bool, *, metadata_only: bool = False) -> str:
    if metadata_only and state == STATE_READY:
        return "仅登记元数据，依赖文件内容的步骤不可用"
    if state == STATE_READY:
        return ""
    if required:
        return "必需输入，依赖该输入的工作被阻塞"
    return "可选输入，已从本次有效挂载移除，不影响其余工作"


def verify_described_path(
    obj: InputObject, target: Path, *, allow_extra: bool = False
) -> Verification:
    """宿主/挂载副本按同一 C1 描述复核类型、成员、入口与内容版本。"""
    if obj.kind == KIND_REGISTERED:
        return Verification(obj.state, obj.reason, obj.version, False)
    if obj.kind == KIND_UNAVAILABLE:
        return Verification(obj.state, obj.reason, obj.version, False)
    absolute, error = _absolute_no_link(target)
    if absolute is None:
        return Verification(STATE_DENIED, error or "denied")
    kind, info = _lstat_kind(absolute)
    if kind == "missing":
        return Verification(STATE_MISSING, "input_missing")
    if kind in ("denied", "symlink"):
        return Verification(STATE_DENIED, "symlink_rejected" if kind == "symlink" else "denied")
    if kind == "special":
        return Verification(STATE_UNSUPPORTED, "special_file")
    if obj.kind == KIND_FILE:
        if kind != "file":
            return Verification(STATE_UNSUPPORTED, "type_mismatch")
        try:
            digest, size = stream_file_digest(absolute)
        except OSError:
            return Verification(STATE_DENIED, "unreadable_file")
        if digest != obj.version:
            return Verification(STATE_CHANGED, "version_mismatch", digest)
        return Verification(STATE_READY, "", digest, True)
    if kind != "dir":
        return Verification(STATE_UNSUPPORTED, "type_mismatch")
    files, scan_state, scan_reason = _scan_regular_tree(absolute)
    if scan_state != STATE_READY:
        return Verification(scan_state, scan_reason)
    available = {rel: path for rel, path in files}
    expected = set(obj.members)
    actual = set(available)
    missing = sorted(expected - actual)
    if missing:
        if obj.entrypoint and obj.entrypoint in missing:
            return Verification(STATE_MISSING, "report_entrypoint_missing")
        return Verification(STATE_MISSING, f"missing_member:{missing[0]}")
    if actual != expected:
        if not (allow_extra and expected < actual):
            return Verification(STATE_CHANGED, "member_mismatch")
    if obj.kind == KIND_REPORT_DIR:
        if not obj.entrypoint:
            return Verification(STATE_UNSUPPORTED, "report_entrypoint_missing")
        if obj.entrypoint not in expected:
            return Verification(STATE_DENIED, "report_entrypoint_unlisted")
    records: list[MemberRecord] = []
    entrypoint_readable = obj.kind != KIND_REPORT_DIR
    for rel in sorted(expected):
        path = available[rel]
        record, error = _digest_record(rel, path)
        if record is None:
            return Verification(STATE_DENIED, f"{error}:{rel}")
        if obj.kind == KIND_REPORT_DIR and rel == obj.entrypoint:
            if _lstat_kind(path)[0] != "file":
                return Verification(STATE_MISSING, "report_entrypoint_unreadable")
            entrypoint_readable = True
        records.append(record)
    version = directory_version(records)
    if version != obj.version:
        return Verification(STATE_CHANGED, "version_mismatch", version, entrypoint_readable)
    return Verification(STATE_READY, "", version, entrypoint_readable)


def evict_staged_path(root: Path, target: Path) -> bool:
    """仅移除任务 inputs 下已复制的失效副本；不触碰源对象或符号链接。"""
    root_real = None
    old_root_mode: int | None = None
    try:
        root_real = Path(os.path.realpath(root))
        target_abs = Path(os.path.abspath(target))
        if target_abs == root_real or root_real not in target_abs.parents:
            return False
        current = root_real
        for part in target_abs.relative_to(root_real).parts:
            current = current / part
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode):
                return False
        info = os.lstat(target_abs)
        if stat.S_ISDIR(info.st_mode):
            files, scan_state, _reason = _scan_regular_tree(target_abs)
            if scan_state != STATE_READY:
                return False
            old_root_mode = stat.S_IMODE(os.stat(root_real).st_mode)
            if not (old_root_mode & stat.S_IWUSR):
                os.chmod(root_real, old_root_mode | stat.S_IWUSR)
            shutil.rmtree(target_abs)
        elif stat.S_ISREG(info.st_mode):
            old_root_mode = stat.S_IMODE(os.stat(root_real).st_mode)
            if not (old_root_mode & stat.S_IWUSR):
                os.chmod(root_real, old_root_mode | stat.S_IWUSR)
            os.unlink(target_abs)
        else:
            return False
        return not os.path.lexists(target_abs)
    except OSError:
        return False
    finally:
        if root_real is not None and old_root_mode is not None:
            try:
                os.chmod(root_real, old_root_mode)
            except OSError:
                pass


def object_summary_scope(objects: Iterable[InputObject]) -> list[list[Any]]:
    """授权/缓存键用的输入范围摘要（不含宿主路径）。"""
    return [
        [
            obj.ref, obj.kind, obj.state, obj.version, obj.entrypoint,
            list(obj.members), bool(obj.readonly),
        ]
        for obj in objects
    ]
