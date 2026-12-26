"""正式科研产物登记：可信任务身份、受控复制、验证与可复用发布。

本模块只做一件事：把当前任务已经生成并检查过的文件或目录，验证后发布为
登记表里可复用的科研对象。边界：

- 调用身份、任务工作区、可写根与任务输入只来自运行时注入的 session/root/ledger；
- 原始文件只读：先从当前工作区复制到受控暂存，再针对副本验证结构、清单、
  覆盖及下游要求；验证失败返回具体缺项，不静默降级；
- metadata 只收白名单描述项，不能指定 stage、状态、授权根、指纹或当前对象；
- 先完成持久化，再调用 SessionLedger.add，且不隐式挂当前受体；失败只清理
  本次自建暂存；已发布副本与登记不一致时写待恢复记录；
- 命中复用标识时重验状态、权限、内容与覆盖；归档、待确认、失效项不自动激活。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core import atomic
from vsagent.core.agent.domain import downstream, products
from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.execution.workspace import is_task_workspace, workspace_for
from vsagent.core.agent.state.ledger import (
    SessionLedger,
    fingerprint_parts,
    make_handle,
)
from vsagent.core.agent.tools import (
    FailureKind,
    Tool,
    ToolResult,
    ToolSpec,
)
from vsagent.core.agent.validators.inputs import handle_like, parse_ref
from vsagent.core.paths import config_home, project_root

TOOL_NAME = "register_product"
DESCRIPTION = (
    "将已经生成并检查过的文件或目录登记为可复用科研对象。提供实际路径、对象类型、内容摘要及已有输入来源。"
    "需要交给其他 Agent 使用时说明下游用途。系统核查文件、来源和适用性，计算指纹并返回正式引用或具体缺项。"
    "登记不会执行制备、切换当前对象、覆盖已有文件或替代旧产物。临时文件和无需复用的普通交付文件不必登记。"
    "path 的相对路径以任务 work/ 目录为根（不是任务根目录），建议直接写绝对路径。"
    "purpose 只写简短标识：receptor 用 prepared_receptor / raw_receptor；"
    "ligandset 用 prepared_ligand_set / ligand_set；artifact 用 file 等简短名，不能写整句描述。"
    "prepared_receptor 要登记产物目录：含 receptor.pdb、receptor.pdbqt、box.txt（可带 manifest.json、params.json、report.json），"
    "parents 带原始 receptor 句柄（有口袋时加实际使用的口袋句柄）；"
    "prepared_ligand_set 要登记含 manifest.json 的产物目录：manifest 有 kind=ligandset、stage=prepared、"
    "schema_version、engine、params、params_fingerprint、counts、records（status=ok 的记录带 pdbqt 相对路径），"
    "parents 带配体集句柄。"
)
VALIDATOR_VERSION = "1"
REGISTRATION_MANIFEST = ".vsagent-registration.json"
KINDS = ("receptor", "ligandset", "artifact")
PUBLIC_KEYS = frozenset({"path", "kind", "summary", "parents", "purpose", "metadata"})
INJECTED_KEYS = frozenset({"ledger", "session", "root"})
_PUBLISH_LOCK = threading.RLock()
_STAGING_SEQ = 0

KIND_ALIASES = {
    "receptor": "receptor",
    "ligandset": "ligandset",
    "ligand_set": "ligandset",
    "artifact": "artifact",
}
PURPOSE_ALIASES = {
    "prepared_receptor": "prepared_receptor",
    "receptor_prepared": "prepared_receptor",
    "docking_receptor": "prepared_receptor",
    "raw_receptor": "raw_receptor",
    "receptor": "raw_receptor",
    "receptor_structure": "raw_receptor",
    "prepared_ligandset": "prepared_ligand_set",
    "prepared_ligand_set": "prepared_ligand_set",
    "docking_ligand_set": "prepared_ligand_set",
    "docking_ligands": "prepared_ligand_set",
    "ligandset": "ligand_set",
    "ligand_set": "ligand_set",
    "ligand_table": "ligand_set",
    "curated_ligand_set": "ligand_set",
    "reference_ligand_set": "ligand_set",
    "activity_table": "ligand_set",
    "artifact": "file",
    "file": "file",
    "reusable_file": "file",
    "deliverable": "file",
    "docking": "docking",
    "docking_result": "docking",
    "candidates": "candidates",
    "candidate_set": "candidates",
    "candidate": "candidates",
}
RECEPTOR_PURPOSES = frozenset({"prepared_receptor", "raw_receptor"})
LIGANDSET_PURPOSES = frozenset({"prepared_ligand_set", "ligand_set"})
FORMAL_PARENT_PURPOSES = frozenset(
    {"prepared_receptor", "prepared_ligand_set", "docking", "candidates"}
)
METADATA_KEYS = frozenset({"label", "title", "description", "notes", "note", "tags"})
FORBIDDEN_METADATA_KEYS = frozenset(
    {
        "stage", "status", "state", "object_status", "target_status",
        "auth_root", "authorization_root", "allowed_roots", "root", "roots",
        "writable_root", "workspace", "fingerprint", "content_fingerprint",
        "params_fingerprint", "reuse_fingerprint", "handle", "current",
        "current_receptor", "is_current", "link_current_receptor", "published_by",
        "task_id", "session_id", "attempt", "role", "owner", "input_key",
        "output_key", "key", "path", "target", "purpose", "parents", "frame",
        "site", "evidence_class", "kind", "meta", "validation", "parent",
        "parent_handle", "pocket", "source", "source_handle", "reuse_key",
        "context", "ledger", "session",
    }
)
ALLOWED_LIGANDSET_STAGES = frozenset(
    {"raw", "curated", "reference", "aligned", "selected", "filtered", "ligandset", "actives"}
)
_PURPOSE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


@dataclass(frozen=True)
class RequiredFile:
    path: str
    description: str = ""
    required: bool = True


@dataclass(frozen=True)
class ManifestContract:
    kind: str
    required_fields: dict[str, str] = field(default_factory=dict)
    optional_fields: dict[str, str] = field(default_factory=dict)
    template: dict[str, Any] = field(default_factory=dict)
    rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParentRule:
    required: bool = False
    allowed_kinds: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class ProductContract:
    kind: str
    purpose: str
    stage: str
    required_files: tuple[RequiredFile, ...] = ()
    optional_files: tuple[RequiredFile, ...] = ()
    manifest: ManifestContract | None = None
    parents: ParentRule = field(default_factory=ParentRule)
    checklist: tuple[str, ...] = ()
    summary: str = ""


_MANIFEST_LIGAND_REQUIRED: dict[str, str] = {
    "kind": "固定为 ligandset",
    "stage": "固定为 prepared",
    "schema_version": "整数，至少为 1",
    "engine": "对象，记录制备引擎与版本",
    "params": "对象，记录实际处理参数",
    "params_fingerprint": "非空字符串，参数指纹",
    "counts": "对象，prepared/ok 与实际可用记录数一致",
    "records": "非空数组；每条含 id、status、pdbqt 相对路径",
    "source": "对象；有来源时含 handle=科研来源句柄",
}

_CONTRACT_LIST: tuple[ProductContract, ...] = (
    ProductContract(
        kind="receptor",
        purpose="prepared_receptor",
        stage="prepared",
        summary="准备后的受体产物目录",
        required_files=(
            RequiredFile("receptor.pdb", "受体结构"),
            RequiredFile("receptor.pdbqt", "可对接受体 PDBQT"),
            RequiredFile("box.txt", "搜索空间/box"),
        ),
        optional_files=(
            RequiredFile("manifest.json", "可选清单", False),
            RequiredFile("params.json", "制备参数", False),
            RequiredFile("report.json", "制备报告", False),
            RequiredFile("ligand.pdb", "可选共晶配体", False),
        ),
        parents=ParentRule(
            required=True,
            allowed_kinds=("receptor", "pocket"),
            description="parents 带原始 receptor 句柄；有口袋时加实际使用的 pocket 句柄",
        ),
        checklist=(
            "登记 prepared_receptor 时 path 指向产物目录",
            "目录含 receptor.pdb、receptor.pdbqt、box.txt",
            "manifest.json 若存在：kind=receptor、stage=prepared",
            "report.json 若声明来源，source.handle 必须在 parents 中",
            "parents 至少含一个 receptor 句柄；最多一个 pocket 句柄",
        ),
    ),
    ProductContract(
        kind="receptor",
        purpose="raw_receptor",
        stage="raw",
        summary="原始受体结构文件或目录",
        required_files=(RequiredFile("receptor.pdb|receptor.cif", "PDB/mmCIF 结构文件；目录内只能一份"),),
        optional_files=(),
        parents=ParentRule(required=False, allowed_kinds=("receptor",), description="可选：结构来源句柄"),
        checklist=(
            "原始受体登记 PDB/mmCIF 结构文件或目录",
            "结构文件能读出 ATOM/HETATM 记录",
            "多来源时坐标参照必须一致",
        ),
    ),
    ProductContract(
        kind="ligandset",
        purpose="prepared_ligand_set",
        stage="prepared",
        summary="准备后的配体集产物目录",
        required_files=(
            RequiredFile("manifest.json", "配体集清单"),
            RequiredFile("ligands/*.pdbqt", "records 中 status=ok 的 PDBQT 文件"),
        ),
        optional_files=(RequiredFile("params.json", "可选参数文件", False),),
        manifest=ManifestContract(
            kind="ligandset",
            required_fields=dict(_MANIFEST_LIGAND_REQUIRED),
            template={
                "kind": "ligandset",
                "stage": "prepared",
                "schema_version": 1,
                "engine": {"name": "prepare_ligands", "version": "1"},
                "params": {},
                "params_fingerprint": "...",
                "counts": {"total": 1, "prepared": 1, "ok": 1, "failed": 0},
                "records": [
                    {"id": "lig_0001", "status": "ok", "pdbqt": "ligands/lig_0001.pdbqt"}
                ],
                "source": {"handle": "ligandset#1"},
            },
            rules=(
                "records 每条含 id、status；status=ok 时必须有可读的 pdbqt 相对路径",
                "counts.prepared/ok 必须与实际可用记录数一致",
                "params_fingerprint 由实际 params 生成，不能编造",
            ),
        ),
        parents=ParentRule(
            required=True,
            allowed_kinds=("ligandset",),
            description="parents 带配体集句柄；manifest.source.handle 若声明必须在 parents 中",
        ),
        checklist=(
            "登记 prepared_ligand_set 时 path 指向含 manifest.json 的产物目录",
            "manifest.json 含 kind=ligandset、stage=prepared、schema_version、engine、params、params_fingerprint、counts、records",
            "records 中 status=ok 的记录带可读的 pdbqt 相对路径",
            "counts.prepared/ok 与实际可用记录数一致",
            "parents 含已有配体集句柄，且 manifest.source.handle 若声明必须匹配",
        ),
    ),
    ProductContract(
        kind="ligandset",
        purpose="ligand_set",
        stage="raw",
        summary="原始/整理后的配体集目录或 CSV",
        required_files=(RequiredFile("ligands.csv 或配体目录", "含 id/name/smiles 等列"),),
        optional_files=(RequiredFile("manifest.json", "可选清单", False),),
        manifest=ManifestContract(
            kind="ligandset",
            required_fields={},
            optional_fields={"stage": "raw/curated/reference/aligned/selected/filtered", "records": "与 CSV 行数一致", "source": "来源句柄"},
            rules=("manifest.stage 不能是 prepared；prepared 请使用 prepared_ligand_set",),
        ),
        parents=ParentRule(required=False, allowed_kinds=("ligandset",), description="整理/筛选/叠合后的配体集需来源"),
        checklist=(
            "配体集可以是含 ligands.csv 的目录，或单个 CSV 文件",
            "CSV 至少含 id、name、smiles 与有效记录",
            "manifest.stage 不能是 prepared；prepared 产物用 prepared_ligand_set",
            "筛选/参考/叠合后的配体集需要来源 parents",
        ),
    ),
    ProductContract(
        kind="artifact",
        purpose="file",
        stage="file",
        summary="普通可复用文件或目录",
        required_files=(),
        optional_files=(RequiredFile("params.json", "可选参数", False),),
        parents=ParentRule(required=False, allowed_kinds=(), description="可选：实际使用的来源 handle"),
        checklist=("artifact 用 file 或短标识符（如 report、ligand_reference），不能写整句描述", "空目录或全空文件不能登记"),
    ),
)

_CONTRACT_MAP: dict[tuple[str, str], ProductContract] = {
    (item.kind, item.purpose): item for item in _CONTRACT_LIST
}
_PURPOSE_CHOICES = {
    "receptor": ("prepared_receptor", "raw_receptor"),
    "ligandset": ("prepared_ligand_set", "ligand_set"),
    "artifact": ("file", "report", "ligand_reference 等短标识符"),
}


def contract_for(kind: str, purpose: str) -> ProductContract:
    """按规范化 kind/purpose 返回唯一契约；未知用途报错。"""
    canonical_kind = _normalize_kind(kind)
    canonical_purpose = _normalize_purpose(canonical_kind, purpose, ())
    found = _CONTRACT_MAP.get((canonical_kind, canonical_purpose))
    if found is not None:
        return found
    if canonical_kind == "artifact":
        base = _CONTRACT_MAP[("artifact", "file")]
        return ProductContract(
            kind="artifact",
            purpose=canonical_purpose,
            stage="file" if canonical_purpose == "file" else "artifact",
            required_files=base.required_files,
            optional_files=base.optional_files,
            manifest=base.manifest,
            parents=base.parents,
            checklist=base.checklist,
            summary=f"普通可复用 artifact（用途 {canonical_purpose}）",
        )
    raise RegistrationError(
        "invalid_argument",
        f"{canonical_kind} 的 purpose 不支持 {purpose!r}；可用 "
        + " / ".join(_PURPOSE_CHOICES.get(canonical_kind, ())),
        missing=(f"{canonical_kind} 用途不支持：{purpose}",),
    )


def contract_payload(contract: ProductContract) -> dict[str, Any]:
    """只读工具与 dry_run 共用的结构化契约文本。"""
    return {
        "kind": contract.kind,
        "purpose": contract.purpose,
        "stage": contract.stage,
        "summary": contract.summary,
        "required_files": [
            {"path": item.path, "description": item.description, "required": bool(item.required)}
            for item in contract.required_files
        ],
        "optional_files": [
            {"path": item.path, "description": item.description, "required": bool(item.required)}
            for item in contract.optional_files
        ],
        "manifest": (
            {
                "kind": contract.manifest.kind,
                "required_fields": dict(contract.manifest.required_fields),
                "optional_fields": dict(contract.manifest.optional_fields),
                "template": json.loads(json.dumps(contract.manifest.template, ensure_ascii=False)),
                "rules": list(contract.manifest.rules),
            }
            if contract.manifest is not None
            else None
        ),
        "parents": {
            "required": bool(contract.parents.required),
            "allowed_kinds": list(contract.parents.allowed_kinds),
            "description": contract.parents.description,
        },
        "checklist": list(contract.checklist),
        "minimal_example": (
            contract.manifest.template if contract.manifest is not None else {}
        ),
    }


def _build_description() -> str:
    lines = [
        "将已经生成并检查过的文件或目录登记为可复用科研对象。提供实际路径、对象类型、内容摘要及已有输入来源；"
        "需要交给其他 Agent 使用时说明下游用途。系统核查文件、来源和适用性，计算指纹并返回正式引用或具体缺项；"
        "登记不执行制备、不切换当前对象、不覆盖文件；可用 dry_run=true 预检。",
        "path 相对路径按任务语义解析：work/、outputs/、tmp/ 分别映射对应目录，"
        "未命中时依次尝试 work → outputs → tmp → 任务根，也可写绝对路径。",
        "purpose 只写简短标识，不写整句描述：receptor 用 prepared_receptor / raw_receptor；"
        "ligandset 用 prepared_ligand_set / ligand_set；artifact 用 file 或 report 等短标识符。",
    ]
    for contract in _CONTRACT_LIST:
        files = "、".join(item.path for item in contract.required_files) or "无固定必需文件"
        parent = contract.parents.description or "parents 可选"
        lines.append(
            f"{contract.kind}/{contract.purpose}（{contract.stage}）：需 {files}；{parent}。"
        )
    return "\n".join(lines)


DESCRIPTION = _build_description()
PUBLIC_KEYS = frozenset({"path", "kind", "summary", "parents", "purpose", "metadata", "dry_run"})


class RegistrationError(ValueError):
    """一次登记被拒；code 是稳定类别，missing 是给模型看的缺项。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        missing: Sequence[str] = (),
        issues: Sequence[dict[str, Any]] | None = None,
        checklist: Sequence[str] = (),
        resolved_path: str = "",
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.missing = tuple(str(item) for item in missing)
        self.issues = tuple(dict(item) for item in (issues or ()))
        self.checklist = tuple(str(item) for item in checklist)
        self.resolved_path = str(resolved_path)


class RegistrationCancelled(Exception):
    """登记被取消：不得留下虚假交付或迟到的登记条目。"""


class SourceChanged(RegistrationError):
    def __init__(self, message: str = "复制期间源文件发生变化，请以当前版本重新登记") -> None:
        super().__init__("source_changed", message, missing=(message,))


@dataclass(frozen=True)
class RegistrationLimits:
    max_bytes: int = 512 * 1024 * 1024
    max_files: int = 5000
    max_members: int = 10000
    max_depth: int = 16


@dataclass(frozen=True)
class SnapshotFile:
    relative: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Snapshot:
    source_name: str
    is_dir: bool
    root: Path
    payload_path: Path
    files: tuple[SnapshotFile, ...]
    directories: tuple[str, ...]
    total_bytes: int
    content_sha256: str


@dataclass(frozen=True)
class Validated:
    kind: str
    purpose: str
    stage: str
    semantic_kind: str
    meta: dict[str, Any]
    params: dict[str, Any] = field(default_factory=dict)
    engine: dict[str, Any] = field(default_factory=dict)
    coverage: dict[str, Any] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()
    source_handle: str = ""
    pocket_handle: str = ""
    site: str = ""
    frame: str = ""
    evidence_class: str = ""
    input_key: str = ""


@dataclass
class PreparedRegistration:
    snapshot: Snapshot
    validated: Validated
    summary: str
    parents: tuple[str, ...]
    metadata: dict[str, Any]
    source_input: dict[str, Any] | None
    reuse_key: str
    publication: dict[str, Any]
    staged_root: Path
    resolved_path: str = ""


@dataclass(frozen=True)
class RegistrationResult:
    ok: bool
    handle: str = ""
    kind: str = ""
    purpose: str = ""
    stage: str = ""
    reused: bool = False
    summary: str = ""
    validation: dict[str, Any] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()
    content_sha256: str = ""
    path: str = ""
    resolved_path: str = ""
    error_code: str = ""
    message: str = ""
    missing: tuple[str, ...] = ()
    issues: tuple[dict[str, Any], ...] = ()
    checklist: tuple[str, ...] = ()
    dry_run: bool = False

    def meta(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "kind": self.kind,
            "purpose": self.purpose,
            "stage": self.stage,
            "reused": bool(self.reused),
            "validation": dict(self.validation),
            "limitations": list(self.limitations),
        }
        if self.resolved_path:
            data["resolved_path"] = self.resolved_path
        if self.issues:
            data["issues"] = [dict(item) for item in self.issues]
        if self.checklist:
            data["checklist"] = list(self.checklist)
        if self.dry_run:
            data["dry_run"] = True
        if self.ok:
            data.update(
                {
                    "handle": self.handle,
                    "content_sha256": self.content_sha256,
                    "path": self.path,
                }
            )
        else:
            data["error_code"] = self.error_code
            data["missing"] = list(self.missing)
            if self.message:
                data["message"] = self.message
        return data


def product_root() -> Path:
    """正式产物内容寻址持久目录。"""
    return config_home() / "products"


def staging_root() -> Path:
    return product_root() / ".staging"


def recovery_root() -> Path:
    return product_root() / ".recovery"


def discard_staging(prepared: PreparedRegistration | Path | None) -> None:
    """只清理本次自建暂存；不碰用户原目录或其他任务产物。"""
    if prepared is None:
        return
    if isinstance(prepared, PreparedRegistration):
        try:
            target = prepared.staged_root.resolve()
            if (
                target.name.startswith("stage-")
                and target.parent.name == ".staging"
                and target.is_dir()
            ):
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            return
        return
    root = Path(prepared)
    try:
        staging = staging_root().resolve()
        target = root.resolve()
        if target.parent == staging and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
    except OSError:
        return


def publish_file_copy(
    source: Path,
    *,
    dest_root: Path,
    stem: str,
    params: dict[str, Any],
    filename: str | None = None,
    marker_name: str = products.PARAMS_FILE,
    expected_sha256: str = "",
) -> tuple[Path, str, bool]:
    """把普通文件复制到内容寻址目录并验证；普通文件发布的唯一实现。"""
    source = Path(source)
    data = source.read_bytes()
    if not data:
        raise RegistrationError("empty_source", "当前文件为空，不能登记", missing=("文件为空",))
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 and digest != expected_sha256:
        raise SourceChanged()
    name = filename or source.name
    target, reused = products.content_dir(
        Path(dest_root), stem, params, (name, marker_name)
    )
    if not reused:
        target.mkdir(parents=True, exist_ok=True)
        atomic.write_bytes(target / name, data)
        products.write_json_atomic(target / marker_name, params)
    saved = target / name
    saved_digest = hashlib.sha256(saved.read_bytes()).hexdigest()
    if saved_digest != digest:
        raise RegistrationError("verify_failed", "持久副本校验不一致", missing=("持久副本校验不一致",))
    if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
        raise SourceChanged()
    return saved, digest, reused


def _sha_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            hasher.update(chunk)
    return hasher.hexdigest()


def _tree_digest(files: Sequence[tuple[str, str]], dirs: Sequence[str]) -> str:
    hasher = hashlib.sha256()
    for relative in sorted(dirs):
        hasher.update(b"D\0")
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\0")
    for relative, digest in sorted(files):
        hasher.update(b"F\0")
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(digest.encode("ascii"))
        hasher.update(b"\0")
    return hasher.hexdigest()


def _lstat_kind(path: Path) -> str:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "denied"
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISREG(info.st_mode):
        return "file"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    return "special"


def _safe_relative(relative: str) -> bool:
    if not relative or relative.startswith("/") or "\\" in relative:
        return False
    parts = relative.split("/")
    return all(part not in ("", ".", "..") for part in parts)


@dataclass(frozen=True)
class _Scanned:
    is_dir: bool
    files: tuple[SnapshotFile, ...]
    directories: tuple[str, ...]
    total_bytes: int
    digest: str


def _scan_source(source: Path, limits: RegistrationLimits) -> _Scanned:
    kind = _lstat_kind(source)
    if kind == "file":
        size = source.stat().st_size
        if size > limits.max_bytes:
            raise RegistrationError("oversize", "文件超过登记大小限制", missing=("文件超过大小限制",))
        digest = _sha_file(source)
        return _Scanned(
            False,
            (SnapshotFile(source.name, size, digest),),
            (),
            size,
            digest,
        )
    if kind == "dir":
        files: list[SnapshotFile] = []
        dirs: list[str] = []
        total = 0
        members = 0
        def _walk_error(error: OSError) -> None:
            raise error

        for root_text, names, filenames in os.walk(
            source, followlinks=False, onerror=_walk_error
        ):
            base = Path(root_text)
            relative_base = base.relative_to(source).as_posix()
            if relative_base != "." and _lstat_kind(base) != "dir":
                raise RegistrationError("denied", "目录内包含符号链接或特殊文件", missing=("目录内包含符号链接或特殊文件",))
            for name in sorted(names):
                child = base / name
                members += 1
                if members > limits.max_members:
                    raise RegistrationError("oversize", "目录成员数超过登记上限", missing=("目录成员过多",))
                relative = child.relative_to(source).as_posix()
                if not _safe_relative(relative):
                    raise RegistrationError("denied", "目录路径不合法", missing=("目录路径不合法",))
                if _lstat_kind(child) != "dir":
                    raise RegistrationError("denied", "目录内含符号链接或特殊文件", missing=("目录内含符号链接或特殊文件",))
                if len(Path(relative).parts) > limits.max_depth:
                    raise RegistrationError("oversize", "目录层级超过登记上限", missing=("目录层级过深",))
                dirs.append(relative)
            for name in sorted(filenames):
                child = base / name
                members += 1
                if members > limits.max_members:
                    raise RegistrationError("oversize", "目录成员数超过登记上限", missing=("目录成员过多",))
                if len(files) >= limits.max_files:
                    raise RegistrationError("oversize", "目录文件数超过登记上限", missing=("文件数超过登记上限",))
                relative = child.relative_to(source).as_posix()
                if not _safe_relative(relative) or relative == REGISTRATION_MANIFEST:
                    raise RegistrationError("denied", "目录路径不合法或含保留文件名", missing=("目录内路径不合法",))
                if _lstat_kind(child) != "file":
                    raise RegistrationError("denied", "目录内含符号链接或特殊文件", missing=("目录内含符号链接或特殊文件",))
                if len(Path(relative).parts) > limits.max_depth:
                    raise RegistrationError("oversize", "目录层级超过登记上限", missing=("目录层级过深",))
                size = child.stat().st_size
                total += size
                if total > limits.max_bytes:
                    raise RegistrationError("oversize", "目录大小超过登记上限", missing=("目录超过大小限制",))
                files.append(SnapshotFile(relative, size, _sha_file(child)))
        if not files:
            raise RegistrationError("empty_source", "目录为空，没有可登记的内容", missing=("空目录不能登记",))
        files.sort(key=lambda item: item.relative)
        dirs.sort()
        digest = _tree_digest([(f.relative, f.sha256) for f in files], dirs)
        return _Scanned(True, tuple(files), tuple(dirs), total, digest)
    if kind == "symlink":
        raise RegistrationError("denied", "不能登记符号链接", missing=("目标不能是符号链接",))
    if kind == "missing":
        raise RegistrationError("missing", "目标路径不存在", missing=("目标不存在",))
    raise RegistrationError("denied", "只接受普通文件或目录", missing=("只接受普通文件或目录",))


def _snapshot_source(source: Path, staged: Path, limits: RegistrationLimits) -> Snapshot:
    try:
        scanned = _scan_source(source, limits)
    except OSError as error:
        raise RegistrationError("denied", f"无法读取源路径：{error}", missing=("源路径不可读",)) from error
    if not scanned.is_dir:
        if scanned.total_bytes == 0:
            raise RegistrationError("empty_source", "当前文件为空，不能登记", missing=("文件为空",))
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != scanned.digest:
            raise SourceChanged()
        payload = staged / source.name
        atomic.write_bytes(payload, data)
        try:
            after = _scan_source(source, limits)
        except OSError as error:
            raise SourceChanged() from error
        if after.digest != scanned.digest:
            raise SourceChanged()
        return Snapshot(
            source_name=source.name,
            is_dir=False,
            root=staged,
            payload_path=payload,
            files=scanned.files,
            directories=(),
            total_bytes=scanned.total_bytes,
            content_sha256=scanned.digest,
        )
    for relative in scanned.directories:
        (staged / relative).mkdir(parents=True, exist_ok=True)
    for item in scanned.files:
        try:
            data = (source / item.relative).read_bytes()
        except OSError as error:
            raise SourceChanged() from error
        if hashlib.sha256(data).hexdigest() != item.sha256:
            raise SourceChanged()
        dest = staged / item.relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_bytes(dest, data)
    try:
        after = _scan_source(source, limits)
    except OSError as error:
        raise SourceChanged() from error
    if after.digest != scanned.digest:
        raise SourceChanged()
    return Snapshot(
        source_name=source.name,
        is_dir=True,
        root=staged,
        payload_path=staged,
        files=scanned.files,
        directories=scanned.directories,
        total_bytes=scanned.total_bytes,
        content_sha256=scanned.digest,
    )


def _tree_digest_path(path: Path, *, skip_manifest: bool = True) -> str:
    if not path.is_dir() or path.is_symlink():
        return ""
    files: list[tuple[str, str]] = []
    dirs: list[str] = []
    for root_text, names, filenames in os.walk(path, followlinks=False):
        base = Path(root_text)
        for name in sorted(names):
            child = base / name
            if _lstat_kind(child) != "dir":
                return ""
            dirs.append(child.relative_to(path).as_posix())
        for name in sorted(filenames):
            child = base / name
            relative = child.relative_to(path).as_posix()
            if skip_manifest and relative == REGISTRATION_MANIFEST:
                continue
            if _lstat_kind(child) != "file":
                return ""
            files.append((relative, _sha_file(child)))
    if not files:
        return ""
    return _tree_digest(files, dirs)


def _marker_matches(candidate: Path, reuse_key: str, content_sha256: str, is_dir: bool) -> bool:
    marker = candidate / REGISTRATION_MANIFEST
    if _lstat_kind(marker) != "file":
        return False
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if str(payload.get("publication_key") or "") != reuse_key:
        return False
    if str(payload.get("content_sha256") or "") != content_sha256:
        return False
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        return False
    for item in files:
        if not isinstance(item, dict):
            return False
        relative = str(item.get("path") or "")
        if not _safe_relative(relative) or relative == REGISTRATION_MANIFEST:
            return False
        target = candidate / relative
        if _lstat_kind(target) != "file":
            return False
        if target.stat().st_size != int(item.get("size") or -1):
            return False
        if _sha_file(target) != str(item.get("sha256") or ""):
            return False
    if is_dir:
        return _tree_digest_path(candidate) == content_sha256
    try:
        return _sha_file(candidate / files[0]["path"]) == content_sha256
    except OSError:
        return False


def _allocate_publication(
    root: Path, stem: str, reuse_key: str, content_sha256: str, is_dir: bool
) -> tuple[Path, bool]:
    root.mkdir(parents=True, exist_ok=True)
    base = f"{products.safe_stem(stem or 'product')}-{reuse_key[:12]}"
    for index in range(1, products.MAX_PRODUCT_TRIES + 1):
        candidate = root / (base if index == 1 else f"{base}-{index}")
        if _lstat_kind(candidate) == "missing":
            return candidate, False
        if _lstat_kind(candidate) == "dir" and _marker_matches(
            candidate, reuse_key, content_sha256, is_dir
        ):
            return candidate, True
    raise OSError(f"同名产物目录超过 {products.MAX_PRODUCT_TRIES} 个：{root}")


def _write_tree_publication(
    snapshot: Snapshot,
    candidate: Path,
    marker: dict[str, Any],
    limits: RegistrationLimits,
) -> None:
    root = candidate.parent
    root.mkdir(parents=True, exist_ok=True)
    temp = root / f".{candidate.name}.tmp-{os.getpid()}-{time.monotonic_ns()}"
    temp.mkdir(parents=False, exist_ok=False)
    try:
        for relative in snapshot.directories:
            (temp / relative).mkdir(parents=True, exist_ok=True)
        for item in snapshot.files:
            source = snapshot.payload_path / item.relative
            dest = temp / item.relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_bytes(dest, source.read_bytes())
        if _tree_digest_path(temp) != snapshot.content_sha256:
            raise OSError("发布暂存内容与受控副本校验不一致")
        products.write_json_atomic(temp / REGISTRATION_MANIFEST, marker)
        if _tree_digest_path(temp) != snapshot.content_sha256:
            raise OSError("发布标记写入后校验不一致")
        os.replace(temp, candidate)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def _metadata_errors(metadata: Any) -> tuple[dict[str, Any], list[str]]:
    if metadata is None:
        return {}, []
    if not isinstance(metadata, Mapping):
        return {}, ["metadata 应当是对象"]
    missing: list[str] = []
    clean: dict[str, Any] = {}
    for raw_key, value in metadata.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            missing.append("metadata 的键必须是非空字符串")
            continue
        key = raw_key.strip()
        if key in FORBIDDEN_METADATA_KEYS:
            missing.append(f"metadata 不允许指定 {key}（状态、授权根、指纹与当前对象由运行时核验）")
            continue
        if key not in METADATA_KEYS:
            missing.append(
                f"metadata 不接纳 {key}；只允许描述项：{'、'.join(sorted(METADATA_KEYS))}"
            )
            continue
        if key == "tags":
            if (
                not isinstance(value, list)
                or len(value) > 32
                or any(
                    not isinstance(item, str) or not item.strip() or len(item.strip()) > 64
                    for item in value
                )
            ):
                missing.append("metadata.tags 应当是不超过 32 个简短字符串的数组")
                continue
            clean[key] = [item.strip() for item in value]
            continue
        if not isinstance(value, str) or not value.strip():
            missing.append(f"metadata.{key} 应当是非空字符串")
            continue
        text = value.strip()
        limit = 120 if key in {"label", "title"} else 4000
        if len(text) > limit:
            missing.append(f"metadata.{key} 过长（上限 {limit} 字）")
            continue
        clean[key] = text
    if len(json.dumps(clean, ensure_ascii=False)) > 8192:
        missing.append("metadata 总长度超过上限")
    return clean, missing


def _task_identity(session: Any) -> str:
    task_id = str(getattr(session, "task_id", "") or "").strip()
    logical = str(getattr(session, "logical_task_id", "") or "").strip()
    return logical or task_id


def _trusted_identity(session: Any) -> dict[str, Any]:
    task_id = _task_identity(session)
    if not task_id:
        raise RegistrationError(
            "missing_identity",
            "缺少可信任务身份，不能登记正式产物",
            missing=("缺少可信任务身份",),
        )
    return {
        "task_id": task_id,
        "logical_task_id": str(getattr(session, "logical_task_id", "") or ""),
        "task_attempt": max(1, int(getattr(session, "task_attempt", 0) or 1)),
        "session_id": str(getattr(session, "id", "") or ""),
        "invocation_id": str(getattr(session, "invocation_id", "") or ""),
        "role": str(getattr(session, "agent_role", "") or ""),
    }


def _normalize_kind(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise RegistrationError("invalid_argument", "请提供对象类型 kind", missing=("kind 必填",))
    kind = KIND_ALIASES.get(raw.strip().lower())
    if kind is None:
        raise RegistrationError(
            "invalid_argument",
            f"kind 只能是 receptor / ligandset / artifact，收到 {raw!r}",
            missing=("kind 只能是 receptor / ligandset / artifact",),
        )
    return kind


def _normalize_purpose(kind: str, raw: Any, parents: Sequence[str]) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if kind == "artifact" and not parents:
            return "file"
        raise RegistrationError(
            "invalid_argument",
            "正式产物必须提供下游用途 purpose",
            missing=("缺少 purpose（下游用途）",),
        )
    if not isinstance(raw, str):
        raise RegistrationError("invalid_argument", "purpose 应当是字符串", missing=("purpose 格式不对",))
    text = raw.strip().lower().replace("-", "_").replace(" ", "_")
    canonical = PURPOSE_ALIASES.get(text, text)
    if kind == "receptor":
        if canonical not in RECEPTOR_PURPOSES:
            raise RegistrationError(
                "invalid_argument",
                f"receptor 的 purpose 不支持 {raw!r}；可用 prepared_receptor / raw_receptor",
                missing=(f"receptor 用途不支持：{raw}",),
            )
        return canonical
    if kind == "ligandset":
        if canonical not in LIGANDSET_PURPOSES:
            raise RegistrationError(
                "invalid_argument",
                f"ligandset 的 purpose 不支持 {raw!r}；可用 prepared_ligand_set / ligand_set",
                missing=(f"ligandset 用途不支持：{raw}",),
            )
        return canonical
    if canonical in RECEPTOR_PURPOSES | LIGANDSET_PURPOSES:
        raise RegistrationError(
            "invalid_argument",
            f"artifact 不能用科研对象用途 {raw!r}；请使用对应 kind",
            missing=(f"kind 与 purpose 不匹配：{raw}",),
        )
    if not _PURPOSE_RE.fullmatch(canonical):
        raise RegistrationError(
            "invalid_argument",
            f"purpose 不是合法的简短用途名：{raw!r}",
            missing=("purpose 格式不合法",),
        )
    return canonical


def _entry_readable(entry: Any) -> bool:
    raw = getattr(entry, "path", None)
    if raw is None or str(raw).strip() == "":
        return True
    path = Path(raw)
    try:
        kind = _lstat_kind(path)
        if kind == "file":
            return path.stat().st_size > 0
        if kind == "dir":
            return any(
                child.is_file() and not child.is_symlink()
                for child in path.rglob("*")
            )
    except OSError:
        return False
    return False


def _input_rows(workspace: Any) -> list[tuple[dict[str, Any], Path, str]]:
    rows: list[tuple[dict[str, Any], Path, str]] = []
    try:
        entries = workspace.input_entries()
    except Exception:
        return rows
    inputs = workspace.inputs.resolve()
    work = workspace.work.resolve()
    for row in entries:
        if str(row.get("state") or "") != "ready":
            continue
        raw = str(row.get("path") or "").strip()
        if not raw or Path(raw).is_absolute():
            continue
        try:
            target = (workspace.work / raw).resolve()
            target.relative_to(inputs)
        except (OSError, ValueError):
            continue
        if target == inputs or not target.exists() or target.is_symlink():
            continue
        # 任何中间目录含符号链接都不算受控输入。
        current = target
        bad = False
        while current != inputs and inputs in current.parents:
            if current.is_symlink():
                bad = True
                break
            current = current.parent
        if bad or not target.is_relative_to(work) and not target.is_relative_to(inputs):
            continue
        if target.is_file() and target.stat().st_size == 0:
            continue
        rows.append((dict(row), target, raw))
    return rows


def _task_input_handles(session: Any, rows: Sequence[tuple[dict[str, Any], Path, str]]) -> set[str]:
    out: set[str] = set()
    raw_refs = getattr(session, "input_refs", None)
    if isinstance(raw_refs, Mapping):
        for value in raw_refs.values():
            if handle_like(value):
                try:
                    out.add(parse_ref(value, field="session.input_refs"))
                except Exception:
                    pass
    for row, _target, _raw in rows:
        for key in ("ref", "handle"):
            value = row.get(key)
            if handle_like(value):
                try:
                    out.add(parse_ref(value, field=f"workspace.inputs.{key}"))
                except Exception:
                    pass
    return out


def _controlled_input_match(
    *,
    source: Path,
    snapshot: Snapshot,
    rows: Sequence[tuple[dict[str, Any], Path, str]],
) -> tuple[dict[str, Any] | None, list[str]]:
    if not rows:
        return None, ["纯附件登记需要本次任务的受控输入；当前没有可用输入记录"]
    source = source.resolve()
    matches: list[tuple[dict[str, Any], Path, str]] = []
    for row, target, raw in rows:
        if target == source:
            matches.append((row, target, raw))
            continue
        if snapshot.is_dir or not target.is_file():
            continue
        if _sha_file(target) == snapshot.content_sha256:
            matches.append((row, target, raw))
    if len(matches) > 1:
        return None, ["多个受控输入都匹配，请保留可区分的输入来源后重试"]
    if not matches:
        return None, ["纯附件登记须对应本次受控输入（路径或内容指纹）"]
    row, target, raw = matches[0]
    source_sha = ""
    try:
        if target.is_file():
            source_sha = _sha_file(target)
        elif target.is_dir():
            source_sha = _tree_digest_path(target, skip_manifest=False)
    except OSError:
        return None, ["受控输入文件不可读"]
    return (
        {
            "slot": str(row.get("slot") or ""),
            "ref": str(row.get("ref") or ""),
            "asset": str(row.get("asset") or ""),
            "version": str(row.get("version") or ""),
            "path": raw,
            "source_sha256": source_sha,
            "content_sha256": snapshot.content_sha256,
        },
        [],
    )


def _entry_table(ledger: Any) -> dict[str, Any]:
    reconcile = getattr(ledger, "reconcile", None)
    if callable(reconcile):
        try:
            reconcile()
        except Exception:
            pass
    try:
        rows = ledger.entries(include_archived=True, include_inactive=True)
    except TypeError:
        rows = ledger.entries()
    return {str(getattr(item, "handle", "")): item for item in rows}


def _parse_parents(raw: Any) -> tuple[str, ...]:
    if raw is None:
        raw = []
    if not isinstance(raw, (list, tuple)):
        raise RegistrationError("invalid_argument", "parents 应当是来源 handle 数组", missing=("parents 格式不对",))
    if len(raw) > 20:
        raise RegistrationError("invalid_argument", "parents 数量超过上限", missing=("parents 过多",))
    canonical: list[str] = []
    missing: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            missing.append("parents 中有空项或非字符串")
            continue
        if not handle_like(item):
            missing.append(f"parents 中有非法句柄：{item}")
            continue
        try:
            token = parse_ref(item, field="parents")
        except Exception as error:
            missing.append(f"parents 句柄不合法：{item}（{error}）")
            continue
        if token in canonical:
            missing.append(f"parents 中有重复句柄：{token}")
            continue
        canonical.append(token)
    if missing:
        raise RegistrationError("invalid_argument", "parents 不合格", missing=missing)
    return tuple(canonical)


def _lineage_handles(ledger: Any, handle: str) -> set[str]:
    lineage = getattr(ledger, "lineage", None)
    if not callable(lineage):
        return set()
    try:
        return {str(getattr(item, "handle", "")) for item in lineage(handle)}
    except Exception:
        return set()


def _validate_parents(
    canonical: Sequence[str],
    *,
    ledger: Any,
    session: Any,
    identity: dict[str, Any],
    rows: Sequence[tuple[dict[str, Any], Path, str]],
) -> tuple[tuple[str, ...], list[Any]]:
    if not canonical:
        return (), []
    table = _entry_table(ledger)
    task_inputs = _task_input_handles(session, rows)
    own_ids = {
        identity["task_id"],
        identity["logical_task_id"],
    }
    own_ids.discard("")
    entries: list[Any] = []
    missing: list[str] = []
    for handle in canonical:
        entry = table.get(handle)
        if entry is None:
            missing.append(f"来源 {handle} 不在登记表里")
            continue
        status = str(getattr(entry, "status", "active") or "active")
        if status not in ("active", "provisional"):
            missing.append(f"来源 {handle} 状态为 {status}，已失效或被归档")
            continue
        file_state = str(getattr(entry, "file_state", "ok") or "ok")
        if file_state != "ok" or not _entry_readable(entry):
            missing.append(f"来源 {handle} 的产物文件不可读（file_state={file_state}）")
            continue
        owner = str(getattr(entry, "published_by", "") or "")
        related = False
        if task_inputs:
            if handle in task_inputs or (owner and owner in own_ids):
                related = True
            elif any(handle in _lineage_handles(ledger, token) for token in task_inputs):
                related = True
            elif any(token in _lineage_handles(ledger, handle) for token in task_inputs):
                related = True
            if not related:
                missing.append(f"来源 {handle} 与本次任务输入无关")
                continue
        else:
            if owner and owner not in own_ids:
                missing.append(f"来源 {handle} 属于其他任务，不能作为本次来源")
                continue
        entries.append(entry)
    if missing:
        raise RegistrationError(
            "validation_failed",
            "登记来源不可用：" + "；".join(missing),
            missing=missing,
        )
    return tuple(canonical), entries


def _parent_frames(entries: Sequence[Any]) -> tuple[str, list[str]]:
    frames: list[str] = []
    for entry in entries:
        meta = getattr(entry, "meta", None) or {}
        frame = str(getattr(entry, "frame", "") or meta.get("frame") or "").strip()
        if frame and frame not in frames:
            frames.append(frame)
    if len(frames) > 1:
        return "", frames
    return (frames[0] if frames else ""), frames


def _is_pocket_entry(entry: Any) -> bool:
    meta = getattr(entry, "meta", None) or {}
    kind = str(getattr(getattr(entry, "handle", None), "kind", "") or "")
    return kind == "artifact" and (
        str(meta.get("kind") or "") == "pocket"
        or str(meta.get("purpose") or "") == "pocket"
        or str(meta.get("input_key") or "") == "pocket"
    )


def _entry_view(kind: str, path: Path, meta: Mapping[str, Any] | None = None) -> Any:
    view = type("ProductEntryView", (), {})()
    view.handle = make_handle(kind, 1)
    view.path = Path(path)
    view.meta = dict(meta or {})
    view.status = "active"
    view.file_state = "ok"
    return view


def _read_json(path: Path) -> tuple[Any, str]:
    if _lstat_kind(path) != "file":
        return None, f"缺少 {path.name}"
    try:
        return json.loads(path.read_text(encoding="utf-8")), ""
    except (OSError, ValueError) as error:
        return None, f"{path.name} 无法读取（{type(error).__name__}）"


def _atom_count(path: Path) -> int:
    if _lstat_kind(path) != "file":
        return 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return sum(1 for line in text.splitlines() if line.startswith(("ATOM", "HETATM")))


def _fail_validation(title: str, missing: list[str]) -> None:
    items = tuple(dict.fromkeys(item for item in missing if str(item).strip()))
    raise RegistrationError(
        "validation_failed",
        f"{title}：" + "；".join(items),
        missing=items,
    )


def _validate_prepared_receptor(
    snapshot: Snapshot, parents: Sequence[str], entries: Sequence[Any]
) -> Validated:
    if not snapshot.is_dir:
        _fail_validation("准备后的受体未通过登记验证", ["prepared 受体必须是包含结构、PDBQT 与搜索空间的产物目录"])
    root = snapshot.payload_path
    available = {item.relative for item in snapshot.files}
    missing: list[str] = []
    manifest: dict[str, Any] = {}
    report: dict[str, Any] = {}
    params: dict[str, Any] = {}
    if "manifest.json" in available:
        payload, error = _read_json(root / "manifest.json")
        if error:
            missing.append(error)
        elif not isinstance(payload, dict):
            missing.append("manifest.json 不是对象")
        else:
            manifest = payload
            if manifest.get("kind") not in (None, "", "receptor"):
                missing.append("manifest.json 的 kind 不是 receptor")
            if manifest.get("stage") not in (None, "", "prepared"):
                missing.append(f"manifest.json 的 stage 为 {manifest.get('stage')}，不是 prepared")
    if "params.json" in available:
        payload, error = _read_json(root / "params.json")
        if error:
            missing.append(error)
        elif not isinstance(payload, dict):
            missing.append("params.json 不是对象")
        else:
            params = payload
    if "report.json" in available:
        payload, error = _read_json(root / "report.json")
        if error:
            missing.append(error)
        elif not isinstance(payload, dict):
            missing.append("report.json 不是对象")
        else:
            report = payload
    if not params and isinstance(report.get("params"), dict):
        params = dict(report["params"])
    if isinstance(report.get("params"), dict) and "params.json" in available and report["params"] != params:
        missing.append("report.json 与 params.json 的参数不一致")

    def _pick(key: str, default: str) -> str:
        raw = manifest.get(key) if manifest.get(key) else default
        if not isinstance(raw, str) or not raw.strip():
            missing.append(f"manifest.json 的 {key} 不是有效文件名")
            return default
        name = raw.strip()
        if Path(name).name != name or "/" in name or "\\" in name or name in (".", ".."):
            missing.append(f"manifest.json 的 {key} 不是单个相对文件名：{name}")
            return default
        return name

    pdb_name = _pick("pdb_file", "receptor.pdb")
    pdbqt_name = _pick("pdbqt_file", "receptor.pdbqt")
    box_name = _pick("box_file", "box.txt")
    if "ligand_file" in manifest and manifest.get("ligand_file") is not None:
        ligand_name = _pick("ligand_file", "")
    else:
        ligand_name = "ligand.pdb" if "ligand.pdb" in available else ""
    if pdb_name not in available:
        missing.append(f"缺少受体结构文件 {pdb_name}")
    elif _atom_count(root / pdb_name) <= 0:
        missing.append(f"{pdb_name} 读不出 ATOM/HETATM 记录")
    if pdbqt_name not in available:
        missing.append(f"缺少受体 PDBQT 文件 {pdbqt_name}")
    elif _atom_count(root / pdbqt_name) <= 0:
        missing.append(f"{pdbqt_name} 读不出 ATOM/HETATM 记录")
    if ligand_name:
        if ligand_name not in available:
            missing.append(f"缺少共晶配体文件 {ligand_name}")
        elif _atom_count(root / ligand_name) <= 0:
            missing.append(f"{ligand_name} 读不出 ATOM/HETATM 记录")
    report_ligand = report.get("ligand") if isinstance(report.get("ligand"), dict) else {}
    if report_ligand.get("written") is True and not ligand_name:
        missing.append("report.json 声明写了共晶配体，但目录里没有 ligand_file")
    read_meta = {
        "stage": "prepared",
        "pdb_file": pdb_name,
        "pdbqt_file": pdbqt_name,
        "box_file": box_name,
        "params": params,
    }
    if ligand_name:
        read_meta["ligand_file"] = ligand_name
    proxy = _entry_view("receptor", root, read_meta)
    try:
        downstream.read_receptor_inputs(proxy, require_pdbqt=True, require_pdb=True)
    except downstream.ReadProblem as problem:
        missing.append(problem.message)
    try:
        from . import docking as docking_module
        docking_module.read_box(root, read_meta)
    except Exception as error:
        missing.append(f"搜索空间不可用：{error}")
    parent_handles = list(parents)
    parent_entries = list(entries)
    source_handle = ""
    report_source = report.get("source") if isinstance(report.get("source"), dict) else {}
    declared = str(report_source.get("handle") or "").strip()
    if declared:
        if not handle_like(declared):
            missing.append("report.json 的 source.handle 不是合法句柄")
        else:
            try:
                canonical = parse_ref(declared, field="report.source.handle")
            except Exception as error:
                missing.append(f"report.json 的 source.handle 不合法：{error}")
            else:
                if canonical not in parent_handles:
                    missing.append(f"report.json 声明的来源 {canonical} 不在 parents 中")
                elif not any(
                    str(getattr(entry, "handle", "")) == canonical
                    and getattr(getattr(entry, "handle", None), "kind", "") == "receptor"
                    for entry in parent_entries
                ):
                    missing.append(f"report.json 的来源 {canonical} 不是受体条目")
                else:
                    source_handle = canonical
    receptor_parents = [
        entry for entry in parent_entries
        if getattr(getattr(entry, "handle", None), "kind", "") == "receptor"
    ]
    if not source_handle:
        if not receptor_parents:
            missing.append("缺少原始受体来源（parents 中需要 receptor 句柄）")
        else:
            source_handle = str(receptor_parents[0].handle)
    pockets = [entry for entry in parent_entries if _is_pocket_entry(entry)]
    if len(pockets) > 1:
        missing.append("只能把一个实际使用的口袋来源放进 parents")
    pocket_entry = pockets[0] if pockets else None
    pocket_handle = str(pocket_entry.handle) if pocket_entry is not None else ""
    site = ""
    evidence_class = ""
    if pocket_entry is not None:
        meta = getattr(pocket_entry, "meta", None) or {}
        site = str(getattr(pocket_entry, "site", "") or meta.get("site") or "")
        evidence_class = str(
            getattr(pocket_entry, "evidence_class", "") or meta.get("evidence_class") or ""
        )
    frame, frames = _parent_frames(parent_entries)
    if len(frames) > 1:
        missing.append(f"来源坐标参照不一致：{'、'.join(frames)}")
    if missing:
        _fail_validation("准备后的受体未通过登记验证", missing)
    tool_name = str(report.get("tool") or manifest.get("tool") or "prepare_receptor")
    ligand_label = ""
    if isinstance(report.get("ligand"), dict):
        ligand_label = str(report["ligand"].get("label") or "").strip()
    meta = {
        "kind": "receptor",
        "stage": "prepared",
        "purpose": "prepared_receptor",
        "input_key": "prepared_receptor",
        "source_handle": source_handle,
        "prepared_from": source_handle,
        "pocket": pocket_handle,
        "pocket_handle": pocket_handle,
        "site": site,
        "frame": frame,
        "evidence_class": evidence_class,
        "tool": tool_name,
        "box_file": box_name,
        "pdb_file": pdb_name,
        "pdbqt_file": pdbqt_name,
        "ligand_file": ligand_name,
        "ligand_label": ligand_label,
        "params": dict(params),
    }
    if params:
        meta["params_fingerprint"] = fingerprint_parts(params, length=16)
    coverage = {
        "files": len(snapshot.files),
        "bytes": snapshot.total_bytes,
        "pdb_atoms": _atom_count(root / pdb_name),
        "pdbqt_atoms": _atom_count(root / pdbqt_name),
        "ligand_atoms": _atom_count(root / ligand_name) if ligand_name else 0,
    }
    return Validated(
        kind="receptor", purpose="prepared_receptor", stage="prepared",
        semantic_kind="receptor", meta=meta, params=dict(params),
        engine={"tool": tool_name, **({"meeko": params["meeko"]} if isinstance(params.get("meeko"), str) else {})},
        coverage=coverage, source_handle=source_handle, pocket_handle=pocket_handle,
        site=site, frame=frame, evidence_class=evidence_class, input_key="prepared_receptor",
    )


def _validate_prepared_ligand(
    snapshot: Snapshot, parents: Sequence[str], entries: Sequence[Any]
) -> Validated:
    title = "准备后的配体集未通过登记验证"
    if not snapshot.is_dir:
        _fail_validation(title, ["prepared 配体集必须是包含 manifest.json 的产物目录"])
    root = snapshot.payload_path
    available = {item.relative for item in snapshot.files}
    missing: list[str] = []
    manifest: dict[str, Any] = {}
    if "manifest.json" not in available:
        missing.append("缺少 manifest.json")
    else:
        payload, error = _read_json(root / "manifest.json")
        if error:
            missing.append(error)
        elif not isinstance(payload, dict):
            missing.append("manifest.json 不是对象")
        else:
            manifest = payload
    if str(manifest.get("kind") or "") != "ligandset":
        missing.append("manifest.json 的 kind 不是 ligandset")
    if str(manifest.get("stage") or "") != "prepared":
        missing.append("manifest.json 的 stage 不是 prepared（拒绝把原始或其它状态升格）")
    schema = manifest.get("schema_version")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema < 1:
        missing.append("manifest.json 缺少合法的 schema_version")
    engine = manifest.get("engine")
    if not isinstance(engine, Mapping):
        missing.append("manifest.json 缺少 engine 对象")
        engine = {}
    params = manifest.get("params")
    if not isinstance(params, Mapping):
        missing.append("manifest.json 缺少 params 对象")
        params = {}
    params = dict(params)
    params_fp = manifest.get("params_fingerprint")
    if not isinstance(params_fp, str) or not params_fp.strip():
        missing.append("manifest.json 缺少 params_fingerprint")
    counts = manifest.get("counts")
    if not isinstance(counts, Mapping):
        missing.append("manifest.json 缺少 counts 对象")
        counts = {}
    counts = dict(counts)
    records = manifest.get("records")
    if not isinstance(records, list) or not records:
        missing.append("manifest.json 的 records 为空或格式不对")
        records = []
    seen: set[str] = set()
    ok_ids: set[str] = set()
    for index, record in enumerate(records, start=1):
        if not isinstance(record, Mapping):
            missing.append(f"records 第 {index} 条不是对象")
            continue
        identifier = str(record.get("id") or "").strip()
        if not identifier:
            missing.append(f"records 第 {index} 条缺少 id（不能从文件名臆造身份）")
        elif identifier in seen:
            missing.append(f"records 第 {index} 条 id 重复：{identifier}")
        else:
            seen.add(identifier)
        status = str(record.get("status") or "").strip()
        if not status:
            missing.append(f"records 第 {index} 条缺少 status")
        elif status == "ok":
            if identifier:
                ok_ids.add(identifier)
            if not str(record.get("pdbqt") or "").strip():
                missing.append(f"records 第 {index} 条缺少 pdbqt 相对路径")
    proxy = _entry_view("ligandset", root, {"kind": "ligandset", "stage": "prepared"})
    ligand_input = None
    try:
        ligand_input = downstream.read_ligand_records(proxy, kind="prepared")
    except downstream.ReadProblem as problem:
        missing.append(problem.message)
    usable = len(ligand_input.records) if ligand_input is not None else 0
    unusable = set(ligand_input.unusable_ids) if ligand_input is not None else set()
    for identifier in sorted(ok_ids):
        if identifier in unusable:
            missing.append(f"有效记录 {identifier} 的 PDBQT 不可读或越界")
    if ligand_input is not None and usable == 0:
        missing.append("准备后的配体集没有有效记录（全失败清单不能登记为 prepared）")
    if ligand_input is not None:
        for key in ("prepared", "ok"):
            value = counts.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value != usable:
                missing.append(f"counts.{key}={value} 与实际可用记录 {usable} 不一致")
    if not parents:
        missing.append("准备后的配体集需要科研来源 parents")
    source = manifest.get("source") if isinstance(manifest.get("source"), Mapping) else {}
    source = dict(source)
    source_handle = ""
    declared = str(source.get("handle") or "").strip()
    if declared:
        if not handle_like(declared):
            missing.append("manifest.json 的 source.handle 不是合法句柄")
        else:
            try:
                canonical = parse_ref(declared, field="manifest.source.handle")
            except Exception as error:
                missing.append(f"manifest.json 的 source.handle 不合法：{error}")
            else:
                if canonical not in parents:
                    missing.append(f"manifest.json 声明的来源 {canonical} 不在 parents 中")
                else:
                    source_entry = next(
                        (item for item in entries if str(getattr(item, "handle", "")) == canonical),
                        None,
                    )
                    if source_entry is None or getattr(
                        getattr(source_entry, "handle", None), "kind", ""
                    ) != "ligandset":
                        missing.append(f"manifest.json 的来源 {canonical} 不是配体集条目")
                    else:
                        source_handle = canonical
    else:
        ligand_parents = [
            entry for entry in entries
            if getattr(getattr(entry, "handle", None), "kind", "") == "ligandset"
        ]
        if not ligand_parents:
            missing.append("准备后的配体集 parents 需要已有配体集来源")
        else:
            source_handle = str(ligand_parents[0].handle)
    frame, frames = _parent_frames(entries)
    if len(frames) > 1:
        missing.append(f"来源坐标参照不一致：{'、'.join(frames)}")
    if missing:
        _fail_validation(title, missing)
    total_records = len(records)
    failed_records = max(0, total_records - len(ok_ids))
    coverage = {
        "total": total_records,
        "usable": usable,
        "unusable": failed_records + len(ok_ids & unusable),
        "rate": round(usable / total_records, 4) if total_records else 0.0,
    }
    limitations: list[str] = []
    if failed_records:
        limitations.append(f"有 {failed_records} 条记录未成功，不能交给下游作为有效配体")
    missing_ok = sorted(ok_ids & unusable)
    if missing_ok:
        limitations.append("有标记有效但文件不可读的记录：" + "、".join(missing_ok[:6]))
    tool_name = str(manifest.get("tool") or "prepare_ligands")
    meta = {
        "kind": "ligandset",
        "stage": "prepared",
        "purpose": "prepared_ligand_set",
        "input_key": "prepared_ligand_set",
        "schema_version": schema,
        "tool": tool_name,
        "source": source,
        "source_handle": source_handle,
        "engine": dict(engine),
        "params": params,
        "params_fingerprint": str(params_fp).strip(),
        "counts": counts,
        "coverage": coverage,
        "file": "manifest.json",
        "pdbqt_dir": "ligands",
    }
    return Validated(
        kind="ligandset", purpose="prepared_ligand_set", stage="prepared",
        semantic_kind="ligandset", meta=meta, params=params, engine=dict(engine),
        coverage=coverage, limitations=tuple(limitations), source_handle=source_handle,
        frame=frame, input_key="prepared_ligand_set",
    )


def _validate_ligand_set(
    snapshot: Snapshot, parents: Sequence[str], entries: Sequence[Any]
) -> Validated:
    title = "配体集未通过登记验证"
    missing: list[str] = []
    manifest: dict[str, Any] = {}
    stage = "raw"
    if snapshot.is_dir:
        available = {item.relative for item in snapshot.files}
        if "manifest.json" in available:
            payload, error = _read_json(snapshot.payload_path / "manifest.json")
            if error:
                missing.append(error)
            elif not isinstance(payload, dict):
                missing.append("manifest.json 不是对象")
            else:
                manifest = payload
                if manifest.get("kind") not in (None, "", "ligandset"):
                    missing.append("manifest.json 的 kind 不是 ligandset")
                raw_stage = str(manifest.get("stage") or "").strip()
                if raw_stage == "prepared":
                    missing.append("manifest.json 的 stage 是 prepared，应登记为 prepared_ligand_set")
                elif raw_stage and raw_stage not in ALLOWED_LIGANDSET_STAGES:
                    missing.append(f"manifest.json 的 stage 不认识：{raw_stage}")
                elif raw_stage:
                    stage = raw_stage
        if "ligands.csv" not in available:
            missing.append("配体集目录缺少 ligands.csv")
            csv_name = "ligands.csv"
        else:
            csv_name = "ligands.csv"
    else:
        csv_name = snapshot.files[0].relative
        if not csv_name.lower().endswith(".csv"):
            missing.append("配体集需要目录（含 ligands.csv）或 CSV 文件")
    path = snapshot.payload_path if snapshot.is_dir else snapshot.payload_path
    proxy = _entry_view("ligandset", path, {"kind": "ligandset", "stage": stage})
    rows: list[dict[str, str]] = []
    usable_rows: list[dict[str, str]] = []
    try:
        rows = downstream.read_ligand_table(proxy)
    except downstream.ReadProblem as problem:
        missing.append(problem.message)
    if not missing:
        try:
            usable_rows = [
                {"id": row["id"], "name": row["name"], "smiles": row["smiles"]}
                for row in downstream.read_ligand_records(proxy, kind="ligandset").records
            ]
        except downstream.ReadProblem as problem:
            missing.append(problem.message)
    if csv_name and not missing and not rows:
        missing.append(f"{csv_name} 没有记录")
    elif csv_name and not missing and not usable_rows:
        missing.append(f"{csv_name} 没有带 smiles 的有效记录")
    declared_rows = manifest.get("records")
    if isinstance(declared_rows, list) and len(declared_rows) != len(rows):
        missing.append(f"manifest.records 数量 {len(declared_rows)} 与 {csv_name} 行数 {len(rows)} 不一致")
    source = manifest.get("source") if isinstance(manifest.get("source"), Mapping) else {}
    source = dict(source)
    source_handle = ""
    declared_source = str(source.get("handle") or "").strip()
    if declared_source:
        if not handle_like(declared_source):
            missing.append("manifest.json 的 source.handle 不是合法句柄")
        else:
            try:
                canonical = parse_ref(declared_source, field="manifest.source.handle")
            except Exception as error:
                missing.append(f"manifest.json 的 source.handle 不合法：{error}")
            else:
                if canonical not in parents:
                    missing.append(f"manifest.json 声明的来源 {canonical} 不在 parents 中")
                else:
                    source_handle = canonical
    elif parents:
        source_handle = parents[0]
    if stage in {"curated", "reference", "aligned", "selected", "filtered"} and not parents:
        missing.append("筛选、参考或叠合后的配体集需要来源 parents")
    frame, frames = _parent_frames(entries)
    if len(frames) > 1:
        missing.append(f"来源坐标参照不一致：{'、'.join(frames)}")
    if missing:
        _fail_validation(title, missing)
    total = len(rows)
    usable = len(usable_rows)
    coverage = {
        "total": total,
        "usable": usable,
        "unusable": max(0, total - usable),
        "rate": round(usable / total, 4) if total else 0.0,
    }
    limitations: list[str] = []
    if usable < total:
        limitations.append(f"有 {total - usable} 行没有有效 smiles，不能当作可用配体")
    params = manifest.get("params") if isinstance(manifest.get("params"), Mapping) else {}
    meta = {
        "kind": "ligandset",
        "stage": stage,
        "purpose": "ligand_set",
        "source": source,
        "source_handle": source_handle,
        "tool": str(manifest.get("tool") or "register_product"),
        "params": dict(params),
        "coverage": coverage,
        "file": csv_name,
    }
    if manifest:
        meta["manifest"] = "manifest.json"
        if isinstance(manifest.get("counts"), Mapping):
            meta["counts"] = dict(manifest["counts"])
    return Validated(
        kind="ligandset", purpose="ligand_set", stage=stage, semantic_kind="ligandset",
        meta=meta, params=dict(params), coverage=coverage,
        limitations=tuple(limitations), source_handle=source_handle, frame=frame,
    )


def _validate_raw_receptor(snapshot: Snapshot, entries: Sequence[Any]) -> Validated:
    title = "原始受体未通过登记验证"
    missing: list[str] = []
    atoms = 0
    structure_file = ""
    if snapshot.is_dir:
        pdb_files = [
            item for item in snapshot.files
            if item.relative.lower().endswith((".pdb", ".ent", ".cif", ".mmcif"))
        ]
        if not pdb_files:
            missing.append("原始受体目录缺少结构文件（PDB/mmCIF）")
        elif len(pdb_files) != 1:
            missing.append("原始受体目录只能包含一份结构文件")
        else:
            structure_file = pdb_files[0].relative
            atoms = _atom_count(snapshot.payload_path / structure_file)
            if atoms <= 0:
                missing.append(f"{structure_file} 读不出 ATOM/HETATM 记录")
    else:
        structure_file = snapshot.source_name
        if not structure_file.lower().endswith((".pdb", ".ent", ".cif", ".mmcif")):
            missing.append("原始受体应为 PDB/mmCIF 结构文件")
        else:
            atoms = _atom_count(snapshot.payload_path)
            if atoms <= 0:
                missing.append("结构文件读不出 ATOM/HETATM 记录")
    frame, frames = _parent_frames(entries)
    if len(frames) > 1:
        missing.append(f"来源坐标参照不一致：{'、'.join(frames)}")
    if missing:
        _fail_validation(title, missing)
    coverage = {"files": len(snapshot.files), "bytes": snapshot.total_bytes, "atoms": atoms}
    meta = {
        "kind": "receptor",
        "stage": "raw",
        "purpose": "raw_receptor",
        "input_key": "raw_receptor",
        "tool": "register_product",
        "structure_file": structure_file,
        "atoms": atoms,
        "frame": frame,
    }
    return Validated(
        kind="receptor", purpose="raw_receptor", stage="raw", semantic_kind="receptor",
        meta=meta, coverage=coverage, frame=frame,
    )


def _validate_docking(snapshot: Snapshot, parents: Sequence[str], entries: Sequence[Any]) -> Validated:
    title = "对接产物未通过登记验证"
    missing: list[str] = []
    if not snapshot.is_dir:
        _fail_validation(title, ["对接产物必须是包含 manifest.json 的目录"])
    root = snapshot.payload_path
    if _lstat_kind(root / "manifest.json") != "file":
        _fail_validation(title, ["对接产物缺少 manifest.json"])
    payload, error = _read_json(root / "manifest.json")
    if error:
        _fail_validation(title, [error])
    if not isinstance(payload, dict):
        _fail_validation(title, ["manifest.json 不是对象"])
    manifest = payload
    if str(manifest.get("kind") or "") != "docking":
        missing.append("manifest.json 的 kind 不是 docking")
    if not parents:
        missing.append("对接产物需要来源 parents")
    refs: list[str] = []
    for key in ("receptor", "ligands"):
        value = manifest.get(key)
        handle = ""
        if isinstance(value, Mapping):
            handle = str(value.get("handle") or "").strip()
        elif isinstance(value, str):
            handle = value.strip()
        if handle:
            refs.append(handle)
            if not handle_like(handle):
                missing.append(f"manifest.json 的 {key} handle 不合法：{handle}")
            else:
                try:
                    canonical = parse_ref(handle, field=f"manifest.{key}.handle")
                except Exception as error:
                    missing.append(f"manifest.json 的 {key} handle 不合法：{error}")
                else:
                    if canonical not in parents:
                        missing.append(f"manifest.json 声明的来源 {canonical} 不在 parents 中")
    proxy = _entry_view("artifact", root, {"kind": "docking"})
    try:
        ok, problems = downstream.read_pose_files(proxy)
    except downstream.ReadProblem as problem:
        missing.append(problem.message)
        ok, problems = {}, {}
    results = manifest.get("results")
    if not isinstance(results, list) or not results:
        missing.append("manifest.json 的 results 为空或格式不对")
        results = []
    failed_count = 0
    for index, item in enumerate(results, start=1):
        if not isinstance(item, Mapping):
            missing.append(f"results 第 {index} 条不是对象")
            continue
        identifier = str(item.get("id") or "").strip()
        status = str(item.get("status") or "").strip()
        if status not in ("", "ok"):
            failed_count += 1
            continue
        if not identifier:
            missing.append(f"results 第 {index} 条缺少 id")
        elif identifier not in ok:
            problem = problems.get(identifier)
            detail = problem.message if problem is not None else "pose_pdbqt 不可读或越界"
            missing.append(f"结果 {identifier} 的位姿不可用：{detail}")
    if not ok and results:
        missing.append("没有可读的有效对接位姿（全失败清单不能登记）")
    frame, frames = _parent_frames(entries)
    if len(frames) > 1:
        missing.append(f"来源坐标参照不一致：{'、'.join(frames)}")
    if missing:
        _fail_validation(title, missing)
    source_handle = refs[0] if refs else (parents[0] if parents else "")
    total = len(results)
    usable = len(ok)
    coverage = {
        "total": total,
        "usable": usable,
        "unusable": max(0, total - usable),
        "rate": round(usable / total, 4) if total else 0.0,
    }
    limitations = tuple(
        [f"有 {failed_count} 条结果状态不是 ok，不能作为有效位姿"]
        if failed_count else []
    )
    params = manifest.get("params") if isinstance(manifest.get("params"), Mapping) else {}
    meta = {
        "kind": "docking",
        "stage": "docking",
        "purpose": "docking",
        "tool": str(manifest.get("tool") or "dock"),
        "schema_version": manifest.get("schema_version", 1),
        "input_key": str(manifest.get("input_key") or ""),
        "receptor": refs[0] if len(refs) > 0 else "",
        "ligands": refs[1] if len(refs) > 1 else "",
        "counts": dict(manifest.get("counts") or {}) if isinstance(manifest.get("counts"), Mapping) else {},
        "engine": dict(manifest.get("engine") or {}) if isinstance(manifest.get("engine"), Mapping) else {},
        "scoring_config": dict(manifest.get("scoring") or {}) if isinstance(manifest.get("scoring"), Mapping) else {},
        "params": dict(params),
        "params_fingerprint": str(manifest.get("params_fingerprint") or ""),
        "coverage": coverage,
        "file": "manifest.json",
        "pose_dir": "poses",
        "source_handle": source_handle,
    }
    for key in ("execution", "scheduling", "quality", "failures", "not_attempted"):
        if isinstance(manifest.get(key), Mapping):
            meta[key] = dict(manifest[key])
    return Validated(
        kind="artifact", purpose="docking", stage="docking", semantic_kind="docking",
        meta=meta, params=dict(params), coverage=coverage, limitations=limitations,
        source_handle=source_handle, frame=frame,
    )


def _validate_candidates(snapshot: Snapshot, parents: Sequence[str], entries: Sequence[Any]) -> Validated:
    title = "候选表未通过登记验证"
    missing: list[str] = []
    if not snapshot.is_dir:
        _fail_validation(title, ["候选表必须是包含 candidates.json 的目录"])
    root = snapshot.payload_path
    if _lstat_kind(root / "candidates.json") != "file":
        _fail_validation(title, ["候选表目录缺少 candidates.json"])
    payload, error = _read_json(root / "candidates.json")
    if error:
        _fail_validation(title, [error])
    if not isinstance(payload, dict):
        _fail_validation(title, ["candidates.json 不是对象"])
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows:
        missing.append("candidates.json 没有逐分子行")
        raw_rows = []
    if not parents:
        missing.append("候选表需要来源 parents")
    proxy = _entry_view("artifact", root, {"kind": "candidates"})
    rows: list[dict[str, str]] = []
    try:
        rows = downstream.read_candidate_rows(proxy)
    except downstream.ReadProblem as problem:
        missing.append(problem.message)
    if raw_rows and not rows:
        missing.append("候选表没有带 id 与 smiles 的有效行")
    sources = payload.get("sources")
    source_values: list[str] = []
    if isinstance(sources, list):
        for item in sources:
            if not isinstance(item, str) or not item.strip():
                continue
            source_values.append(item.strip())
            if not handle_like(item):
                missing.append(f"candidates.json 的 sources 含非法句柄：{item}")
            else:
                try:
                    canonical = parse_ref(item, field="candidates.sources")
                except Exception as error:
                    missing.append(f"candidates.json 的来源句柄不合法：{error}")
                else:
                    if canonical not in parents:
                        missing.append(f"candidates.json 声明的来源 {canonical} 不在 parents 中")
    summary = payload.get("summary")
    total_declared = None
    if isinstance(summary, Mapping) and "total" in summary:
        value = summary.get("total")
        if isinstance(value, int) and not isinstance(value, bool):
            if value != len(raw_rows):
                missing.append(f"summary.total={value} 与 rows 行数 {len(raw_rows)} 不一致")
        else:
            missing.append("summary.total 不是整数")
    if raw_rows:
        total_declared = len(raw_rows)
    frame, frames = _parent_frames(entries)
    if len(frames) > 1:
        missing.append(f"来源坐标参照不一致：{'、'.join(frames)}")
    if missing:
        _fail_validation(title, missing)
    total = len(raw_rows)
    usable = len(rows)
    coverage = {
        "total": total,
        "usable": usable,
        "unusable": max(0, total - usable),
        "rate": round(usable / total, 4) if total else 0.0,
    }
    limitations = tuple(
        [f"有 {total - usable} 行缺少 id 或 smiles，不能作为可用候选"] if usable < total else []
    )
    source_handle = source_values[0] if source_values else (parents[0] if parents else "")
    meta = {
        "kind": "candidates",
        "stage": "candidates",
        "purpose": "candidates",
        "tool": "register_product",
        "sources": source_values,
        "source_handle": source_handle,
        "coverage": coverage,
        "score_column": str(payload.get("score_column") or ""),
        "higher_is_better": payload.get("higher_is_better"),
        "file": "candidates.json",
    }
    if isinstance(summary, Mapping):
        meta["summary"] = dict(summary)
    if isinstance(payload.get("counts"), Mapping):
        meta["counts"] = dict(payload["counts"])
    return Validated(
        kind="artifact", purpose="candidates", stage="candidates", semantic_kind="candidates",
        meta=meta, coverage=coverage, limitations=limitations,
        source_handle=source_handle, frame=frame,
    )


def _validate_artifact(
    snapshot: Snapshot, purpose: str, parents: Sequence[str], entries: Sequence[Any]
) -> Validated:
    if purpose == "docking":
        return _validate_docking(snapshot, parents, entries)
    if purpose == "candidates":
        return _validate_candidates(snapshot, parents, entries)
    title = "产物未通过登记验证"
    missing: list[str] = []
    if snapshot.is_dir and sum(item.size for item in snapshot.files) <= 0:
        missing.append("产物目录里的文件全为空，没有可复用内容")
    frame, frames = _parent_frames(entries)
    if len(frames) > 1:
        missing.append(f"来源坐标参照不一致：{'、'.join(frames)}")
    if missing:
        _fail_validation(title, missing)
    source_handle = parents[0] if parents else ""
    coverage = {
        "files": len(snapshot.files),
        "bytes": snapshot.total_bytes,
        "records": "unknown",
    }
    semantic_kind = purpose if purpose != "file" else "file"
    stage = "file" if purpose == "file" else "artifact"
    params: dict[str, Any] = {}
    if snapshot.is_dir and any(item.relative == "params.json" for item in snapshot.files):
        payload, error = _read_json(snapshot.payload_path / "params.json")
        if not error and isinstance(payload, dict):
            params = payload
    meta: dict[str, Any] = {
        "kind": semantic_kind,
        "stage": stage,
        "purpose": purpose,
        "source_handle": source_handle,
        "tool": "register_product",
        "coverage": coverage,
        "file": snapshot.source_name if not snapshot.is_dir else "",
    }
    if snapshot.is_dir and len(snapshot.files) == 1:
        meta["file"] = snapshot.files[0].relative
    if params:
        meta["params"] = dict(params)
    if frame:
        meta["frame"] = frame
    return Validated(
        kind="artifact", purpose=purpose, stage=stage, semantic_kind=semantic_kind,
        meta=meta, params=params, coverage=coverage, source_handle=source_handle, frame=frame,
    )


def _validate(
    *,
    kind: str,
    purpose: str,
    snapshot: Snapshot,
    parents: Sequence[str],
    entries: Sequence[Any],
) -> Validated:
    try:
        if kind == "receptor":
            if purpose == "prepared_receptor":
                return _validate_prepared_receptor(snapshot, parents, entries)
            return _validate_raw_receptor(snapshot, entries)
        if kind == "ligandset":
            if purpose == "prepared_ligand_set":
                return _validate_prepared_ligand(snapshot, parents, entries)
            return _validate_ligand_set(snapshot, parents, entries)
        return _validate_artifact(snapshot, purpose, parents, entries)
    except RegistrationError as error:
        if error.code != "validation_failed":
            raise
        try:
            contract = contract_for(kind, purpose)
        except RegistrationError:
            raise error
        checklist = contract.checklist
        issues = [
            {"code": "validation_failed", "field": "artifact", "message": item}
            for item in error.missing
        ]
        suffix = "；checklist：" + "；".join(checklist) if checklist else ""
        if contract.manifest is not None:
            suffix += "；最小示例：" + json.dumps(
                contract.manifest.template, ensure_ascii=False
            )
        raise RegistrationError(
            error.code,
            error.message + suffix,
            missing=error.missing,
            issues=issues,
            checklist=checklist,
            resolved_path=error.resolved_path,
        ) from error


def _lookup_existing(
    ledger: Any,
    *,
    kind: str,
    validated: Validated,
    reuse_key: str,
    content_sha256: str,
    snapshot_is_dir: bool,
) -> tuple[RegistrationResult | None, str]:
    find = getattr(ledger, "find", None)
    if not callable(find):
        return None, "登记表不支持按指纹复用"
    reconcile = getattr(ledger, "reconcile", None)
    if callable(reconcile):
        try:
            reconcile()
        except Exception:
            pass
    try:
        candidates = find(
            kind=kind,
            fingerprint=reuse_key,
            include_archived=True,
            include_inactive=True,
        )
    except TypeError:
        candidates = find(kind=kind, fingerprint=reuse_key, include_archived=True)
    except Exception as error:
        return None, f"读登记表失败：{error}"
    active: list[Any] = []
    inactive: list[Any] = []
    for entry in candidates:
        handle = getattr(entry, "handle", None)
        if getattr(handle, "kind", "") != kind:
            continue
        meta = getattr(entry, "meta", None) or {}
        if str(meta.get("purpose") or "") != validated.purpose:
            continue
        if str(meta.get("stage") or "") != validated.stage:
            continue
        status = str(getattr(entry, "status", "active") or "active")
        if status == "active":
            active.append(entry)
        else:
            inactive.append(entry)
    if active:
        problems: list[str] = []
        for entry in sorted(active, key=lambda item: str(getattr(item, "handle", ""))):
            path_raw = getattr(entry, "path", None)
            if path_raw is None or str(path_raw).strip() == "":
                problems.append(f"{getattr(entry, 'handle', '')} 没有持久路径")
                continue
            path = Path(path_raw)
            kind_on_disk = _lstat_kind(path)
            if kind_on_disk == "symlink" or kind_on_disk not in ("file", "dir"):
                problems.append(f"{getattr(entry, 'handle', '')} 的持久路径不可读或不是普通文件/目录")
                continue
            if snapshot_is_dir != (kind_on_disk == "dir"):
                problems.append(f"{getattr(entry, 'handle', '')} 的对象形态与登记内容不一致")
                continue
            if str(getattr(entry, "file_state", "ok") or "ok") != "ok":
                problems.append(f"{getattr(entry, 'handle', '')} 文件状态不是 ok")
                continue
            try:
                actual = _tree_digest_path(path) if snapshot_is_dir else _sha_file(path)
            except OSError:
                actual = ""
            if not actual or actual != content_sha256:
                problems.append(f"{getattr(entry, 'handle', '')} 的实际内容与登记时不一致")
                continue
            if snapshot_is_dir:
                marker_ok = _marker_matches(path, reuse_key, content_sha256, True)
                if not marker_ok:
                    problems.append(f"{getattr(entry, 'handle', '')} 的持久化标记缺失或与内容不符")
                    continue
            return (
                RegistrationResult(
                    ok=True,
                    handle=str(entry.handle),
                    kind=validated.kind,
                    purpose=validated.purpose,
                    stage=validated.stage,
                    reused=True,
                    summary=str(getattr(entry, "summary", "") or ""),
                    validation={
                        "ok": True,
                        "stage": validated.stage,
                        "reused": True,
                        "content_sha256": content_sha256,
                        "coverage": dict(validated.coverage),
                        "limitations": list(validated.limitations),
                    },
                    limitations=tuple(validated.limitations),
                    content_sha256=content_sha256,
                    path=str(path),
                ),
                "",
            )
        if problems:
            return None, "；".join(problems)
    if inactive:
        detail = "、".join(
            f"{getattr(item, 'handle', '')}（{getattr(item, 'status', '')}）"
            for item in inactive[:4]
        )
        return None, (
            f"存在同指纹但非 active 的对象：{detail}；已归档、待确认或失效项不能自动激活"
        )
    return None, ""


def _validate_public_arguments(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, Mapping):
        raise RegistrationError("invalid_argument", "参数应当是对象", missing=("参数格式不对",))
    issues: list[dict[str, Any]] = []
    missing: list[str] = []

    def add(field: str, message: str) -> None:
        issues.append({"field": field, "message": message})
        if message not in missing:
            missing.append(message)

    for key in sorted(str(item) for item in arguments if item not in PUBLIC_KEYS):
        add("arguments", "参数包含未允许字段：" + key)
    raw_path = arguments.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        add("path", "path 必填")
        path_value = ""
    else:
        path_value = raw_path.strip()
    raw_summary = arguments.get("summary")
    if not isinstance(raw_summary, str) or not raw_summary.strip():
        add("summary", "summary 必填")
        summary = ""
    else:
        summary = raw_summary.strip()
        if len(summary) > 1000:
            add("summary", "summary 过长（上限 1000 字）")
    kind: str | None = None
    try:
        kind = _normalize_kind(arguments.get("kind"))
    except RegistrationError as error:
        add("kind", error.message)
    raw_parents = arguments.get("parents")
    parents: tuple[str, ...] = ()
    try:
        parents = _parse_parents(raw_parents)
    except RegistrationError as error:
        for item in error.missing or (error.message,):
            add("parents", item)
    purpose_raw = arguments.get("purpose")
    if kind is not None:
        try:
            _normalize_purpose(kind, purpose_raw, parents)
        except RegistrationError as error:
            for item in error.missing or (error.message,):
                add("purpose", item)
            choices = _PURPOSE_CHOICES.get(kind, ())
            if choices:
                add("purpose", "purpose 可用：" + " / ".join(choices))
    elif purpose_raw is not None and not isinstance(purpose_raw, str):
        add("purpose", "purpose 应当是字符串")
    metadata_missing: tuple[str, ...] = ()
    try:
        _meta, metadata_missing = _metadata_errors(arguments.get("metadata"))
    except Exception as error:
        metadata_missing = (f"metadata 格式不对：{error}",)
    for item in metadata_missing:
        add("metadata", item)
    raw_dry = arguments.get("dry_run", False)
    if not isinstance(raw_dry, bool):
        add("dry_run", "dry_run 应当是布尔值")
        dry_run = False
    else:
        dry_run = raw_dry
    if issues:
        only_metadata = all(item.get("field") == "metadata" for item in issues)
        checklist: list[str] = []
        if kind is not None:
            for contract in _CONTRACT_LIST:
                if contract.kind == kind:
                    for item in contract.checklist:
                        if item not in checklist:
                            checklist.append(item)
        raise RegistrationError(
            "invalid_metadata" if only_metadata else "invalid_argument",
            "登记参数不合格：" + "；".join(missing),
            missing=missing,
            issues=issues,
            checklist=checklist,
        )
    return {
        "path": path_value,
        "kind": kind or "",
        "summary": summary,
        "parents_raw": raw_parents,
        "purpose_raw": purpose_raw,
        "metadata_raw": arguments.get("metadata"),
        "dry_run": dry_run,
    }


def resolve_registration_path(scope: Any, raw: str) -> tuple[Path | None, list[dict[str, Any]]]:
    """按任务语义解析登记路径：work -> outputs -> tmp -> 任务根。

    显式前缀 work/、outputs/、tmp/ 先映射到对应目录；无前缀的相对路径依次
    在上述目录中查找。返回选中的路径（找不到时为 None）与每个候选的存在/
    允许状态，供报错一次列出全部候选。
    """
    text = str(raw or "").strip()
    given = Path(text).expanduser()
    roots: list[tuple[Path, str]] = []
    if given.is_absolute():
        roots.append((given, ""))
    else:
        normalized = text.replace("\\", "/")
        if normalized == "work" or normalized.startswith("work/"):
            rel = normalized[5:] if normalized.startswith("work/") else ""
            roots.append((scope.writable, rel))
        elif normalized == "outputs" or normalized.startswith("outputs/"):
            base = scope.outputs if scope.outputs is not None else scope.workspace / "outputs"
            rel = normalized[8:] if normalized.startswith("outputs/") else ""
            roots.append((base, rel))
        elif normalized == "tmp" or normalized.startswith("tmp/"):
            base = scope.tmp if scope.tmp is not None else scope.workspace / "tmp"
            rel = normalized[4:] if normalized.startswith("tmp/") else ""
            roots.append((base, rel))
        else:
            roots.append((scope.writable, normalized))
            if scope.outputs is not None:
                roots.append((scope.outputs, normalized))
            if scope.tmp is not None:
                roots.append((scope.tmp, normalized))
            roots.append((scope.workspace, normalized))
    attempts: list[dict[str, Any]] = []
    selected: Path | None = None
    for base, rel in roots:
        candidate = Path(os.path.normpath(str(base / rel if rel else base)))
        kind = _lstat_kind(candidate)
        try:
            allowed, reason = scope.permitted("write", {"path": str(candidate)})
        except Exception as error:
            allowed, reason = False, str(error)
        attempts.append(
            {
                "path": str(candidate),
                "exists": kind != "missing",
                "kind": kind,
                "allowed": bool(allowed),
                "reason": "" if allowed else str(reason),
            }
        )
        if kind != "missing" and allowed and selected is None:
            selected = candidate
    return selected, attempts


def _target_context(session: Any, path_raw: str, root: Path, ledger: Any) -> tuple[Any, Path]:
    if not is_task_workspace(session):
        raise RegistrationError("out_of_scope", "只有当前任务工作区可以登记正式产物", missing=("不是任务工作区",))
    try:
        scope = scope_for(session, Path(root), ledger=ledger)
        selected, attempts = resolve_registration_path(scope, path_raw)
    except RegistrationError:
        raise
    except Exception as error:
        raise RegistrationError("out_of_scope", f"路径未获准：{error}", missing=(str(error),)) from error
    attempted = "；".join(
        f"{item['path']}（{ '存在' if item['exists'] else '不存在' }"
        + ("" if item["allowed"] else f"，{item['reason']}")
        + "）"
        for item in attempts
    )
    if selected is None:
        existing = [item for item in attempts if item["exists"]]
        if attempts and not any(item["allowed"] for item in attempts) and not existing:
            reason = str(attempts[0].get("reason") or "不在本次任务可写范围")
            raise RegistrationError(
                "out_of_scope",
                f"路径不在本次任务获准范围：{reason}；候选：{attempted}",
                missing=(f"路径未获准：{reason}",),
                issues=[{"code": "path_not_allowed", "message": reason, "candidates": attempts}],
                resolved_path=str(attempts[0]["path"]),
            )
        if existing:
            reason = existing[0].get("reason") or "不在本次任务可写范围"
            raise RegistrationError(
                "out_of_scope",
                f"路径不在本次任务获准范围：{reason}；候选：{attempted}",
                missing=(f"路径未获准：{reason}",),
                issues=[{"code": "path_not_allowed", "message": str(reason), "candidates": attempts}],
                resolved_path=str(existing[0]["path"]),
            )
        first = attempts[0]["path"] if attempts else str(path_raw)
        raise RegistrationError(
            "missing",
            f"目标路径不存在：{first}（按任务语义依次尝试 work → outputs → tmp → 任务根；"
            f"候选：{attempted}）",
            missing=("目标不存在",),
            issues=[{"code": "path_missing", "message": "目标路径不存在", "candidates": attempts}],
            resolved_path=first,
        )
    try:
        source = scope.write_path(str(selected))
    except Exception as error:
        raise RegistrationError("out_of_scope", f"路径未获准：{error}", missing=(str(error),)) from error
    roots = [
        item.resolve()
        for item in (scope.writable, scope.outputs, scope.tmp)
        if item is not None
    ]
    if not any(source == item or item in source.parents for item in roots):
        raise RegistrationError(
            "out_of_scope",
            "目标不在本次任务的可写范围",
            missing=("目标不在任务可写目录",),
            resolved_path=str(source),
        )
    if source == scope.workspace.resolve():
        raise RegistrationError(
            "out_of_scope",
            "不能登记整个任务工作区根目录",
            missing=("目标不能是任务工作区根",),
            resolved_path=str(source),
        )
    kind = _lstat_kind(source)
    if kind == "missing":
        raise RegistrationError(
            "missing",
            f"目标路径不存在：{source}（候选：{attempted}）",
            missing=("目标不存在",),
            resolved_path=str(source),
        )
    if kind not in ("file", "dir"):
        raise RegistrationError(
            "denied",
            "只接受普通文件或目录（不能是符号链接或特殊文件）",
            missing=("目标不是普通文件或目录",),
            resolved_path=str(source),
        )
    return scope, source


def check_registration_path(
    session: Any, arguments: Mapping[str, Any], *, root: Path | None = None, ledger: Any = None
) -> tuple[bool, str]:
    """供权限层调用的路径检查接口：验证任务目标路径，不登记、不发布。"""
    try:
        if not isinstance(arguments, Mapping):
            return False, "参数应当是对象"
        raw = arguments.get("path")
        if not isinstance(raw, str) or not raw.strip():
            return False, "缺少 path"
        if not _task_identity(session):
            return False, "缺少可信任务身份"
        _target_context(session, raw.strip(), root or project_root(), ledger)
        return True, ""
    except RegistrationError as error:
        return False, error.message
    except Exception as error:
        return False, f"路径检查失败：{error}"


class RegistrationService:
    """可单测的登记服务：prepare 只处理受控暂存；commit 才发布并登记。"""

    def __init__(
        self,
        *,
        limits: RegistrationLimits | None = None,
        store_root: Path | None = None,
    ) -> None:
        self.limits = limits or RegistrationLimits()
        self._store_root = Path(store_root) if store_root is not None else None

    @property
    def store_root(self) -> Path:
        return self._store_root if self._store_root is not None else product_root()

    def _new_staging(self) -> Path:
        root = self.store_root / ".staging"
        root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="stage-", dir=root))

    def discard_staging(self, path: PreparedRegistration | Path | None) -> None:
        """只清理本次服务自建的暂存目录。"""
        if isinstance(path, PreparedRegistration):
            path = path.staged_root
        self._discard(Path(path) if path is not None else None)

    def _discard(self, path: Path | None) -> None:
        if path is None:
            return
        try:
            root = (self.store_root / ".staging").resolve()
            target = Path(path).resolve()
            if target.parent == root and target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            return

    def _record_recovery(self, payload: dict[str, Any]) -> str:
        try:
            root = self.store_root / ".recovery"
            root.mkdir(parents=True, exist_ok=True)
            stamp = f"{int(time.time() * 1000)}-{os.getpid()}-{threading.get_ident()}"
            path = root / f"pending-{stamp}.json"
            products.write_json_atomic(path, payload)
            return str(path)
        except OSError:
            return ""

    def prepare(
        self,
        arguments: Mapping[str, Any],
        *,
        session: Any,
        ledger: Any,
        root: Path,
        cancel: threading.Event | None = None,
    ) -> PreparedRegistration | RegistrationResult:
        if not isinstance(ledger, SessionLedger):
            raise RegistrationError("internal", "内核装配问题：登记缺少会话登记表", missing=("缺少登记表",))
        args = _validate_public_arguments(arguments)
        identity = _trusted_identity(session)
        if not is_task_workspace(session):
            raise RegistrationError("out_of_scope", "只有当前任务工作区可以登记正式产物", missing=("不是任务工作区",))
        scope, source = _target_context(session, args["path"], Path(root), ledger)
        try:
            workspace = workspace_for(session, Path(root), ledger=ledger, prepare=False)
        except Exception as error:
            raise RegistrationError("out_of_scope", f"取不到当前任务工作区：{error}", missing=(str(error),)) from error
        if workspace is None:
            raise RegistrationError("out_of_scope", "取不到当前任务工作区", missing=("缺少任务工作区",))
        if (
            workspace.session_id != str(getattr(session, "id", "") or "")
            or workspace.task_id != _task_identity(session)
            or workspace.attempt != max(1, int(getattr(session, "task_attempt", 0) or 1))
        ):
            raise RegistrationError("missing_identity", "任务工作区归属与当前会话不一致", missing=("工作区归属不匹配",))
        rows = _input_rows(workspace)
        metadata, metadata_missing = _metadata_errors(args["metadata_raw"])
        if metadata_missing:
            raise RegistrationError("invalid_metadata", "metadata 不合格：" + "；".join(metadata_missing), missing=metadata_missing)
        raw_parents = _parse_parents(args["parents_raw"])
        parents, parent_entries = _validate_parents(
            raw_parents, ledger=ledger, session=session, identity=identity, rows=rows
        )
        kind = args["kind"]
        purpose = _normalize_purpose(kind, args["purpose_raw"], parents)
        if purpose in FORMAL_PARENT_PURPOSES and not parents:
            raise RegistrationError(
                "validation_failed",
                f"{purpose} 登记需要已有科研来源 parents",
                missing=(f"{purpose} 需要已有来源 handle",),
            )
        if cancel is not None and cancel.is_set():
            raise RegistrationCancelled()
        staged = self._new_staging()
        try:
            snapshot = _snapshot_source(source, staged, self.limits)
            if cancel is not None and cancel.is_set():
                raise RegistrationCancelled()
            try:
                validated = _validate(
                    kind=kind, purpose=purpose, snapshot=snapshot,
                    parents=parents, entries=parent_entries,
                )
            except RegistrationError as error:
                if not error.resolved_path:
                    error.resolved_path = str(source)
                raise
            if cancel is not None and cancel.is_set():
                raise RegistrationCancelled()
            source_input: dict[str, Any] | None = None
            if not parents:
                source_input, input_missing = _controlled_input_match(
                    source=source, snapshot=snapshot, rows=rows
                )
                if input_missing:
                    raise RegistrationError(
                        "validation_failed",
                        "缺少受控输入来源：" + "；".join(input_missing),
                        missing=input_missing,
                    )
            reuse_payload = {
                "schema_version": 1,
                "kind": kind,
                "purpose": purpose,
                "stage": validated.stage,
                "content_sha256": snapshot.content_sha256,
                "params": validated.params,
                "method": {
                    "tool": str(validated.meta.get("tool") or "register_product"),
                    "validator_version": VALIDATOR_VERSION,
                    "engine": validated.engine,
                },
                "parents": list(parents),
                "source_input": source_input,
            }
            reuse_key = fingerprint_parts(reuse_payload, length=16)
            existing_result, conflict = _lookup_existing(
                ledger, kind=validated.kind, validated=validated,
                reuse_key=reuse_key, content_sha256=snapshot.content_sha256,
                snapshot_is_dir=snapshot.is_dir,
            )
            if existing_result is not None:
                self._discard(staged)
                return existing_result
            if conflict:
                raise RegistrationError("reuse_conflict", conflict, missing=(conflict,))
            meta = dict(validated.meta)
            meta.update(
                {
                    "purpose": validated.purpose,
                    "stage": validated.stage,
                    "kind": validated.semantic_kind,
                    "validation": {
                        "ok": True,
                        "validator_version": VALIDATOR_VERSION,
                        "stage": validated.stage,
                        "purpose": validated.purpose,
                        "content_sha256": snapshot.content_sha256,
                        "coverage": dict(validated.coverage),
                        "limitations": list(validated.limitations),
                    },
                    "coverage": dict(validated.coverage),
                    "limitations": list(validated.limitations),
                    "content_sha256": snapshot.content_sha256,
                    "published_by": identity["task_id"],
                    "task_id": identity["task_id"],
                    "task_attempt": identity["task_attempt"],
                    "invocation_id": identity["invocation_id"],
                }
            )
            if validated.source_handle:
                meta["source_handle"] = validated.source_handle
            if parents:
                meta["parents"] = list(parents)
            if source_input is not None:
                meta["source_input"] = dict(source_input)
            if metadata:
                meta["metadata"] = dict(metadata)
                for key, value in metadata.items():
                    meta[key] = value
            method = {
                "tool": str(validated.engine.get("tool") or validated.meta.get("tool") or "register_product"),
                "validator_version": VALIDATOR_VERSION,
                "engine": validated.engine,
            }
            publication_manifest = {
                "schema_version": 1,
                "tool": TOOL_NAME,
                "validator_version": VALIDATOR_VERSION,
                "kind": validated.kind,
                "purpose": validated.purpose,
                "stage": validated.stage,
                "publication_key": reuse_key,
                "content_sha256": snapshot.content_sha256,
                "payload_kind": "dir" if snapshot.is_dir else "file",
                "payload_name": snapshot.source_name if not snapshot.is_dir else "",
                "files": [
                    {"path": item.relative, "size": item.size, "sha256": item.sha256}
                    for item in snapshot.files
                ],
                "directories": list(snapshot.directories),
                "parents": list(parents),
                "method": method,
                "params": validated.params,
                "source_input": source_input,
            }
            return PreparedRegistration(
                snapshot=snapshot,
                validated=validated,
                summary=args["summary"],
                parents=parents,
                metadata=metadata,
                source_input=source_input,
                reuse_key=reuse_key,
                publication={
                    "manifest": publication_manifest,
                    "meta": meta,
                    "identity": identity,
                    "method": method,
                },
                staged_root=staged,
                resolved_path=str(source),
            )
        except BaseException:
            self._discard(staged)
            raise

    def commit(
        self,
        prepared: PreparedRegistration,
        ledger: SessionLedger,
        *,
        cancel: threading.Event | None = None,
    ) -> RegistrationResult:
        """先持久化，再调用 SessionLedger.add；失败清理暂存并记录待恢复。"""
        staged = prepared.staged_root
        validated = prepared.validated
        identity = prepared.publication["identity"]
        try:
            with _PUBLISH_LOCK:
                if cancel is not None and cancel.is_set():
                    raise RegistrationCancelled()
                existing_result, conflict = _lookup_existing(
                    ledger,
                    kind=validated.kind,
                    validated=validated,
                    reuse_key=prepared.reuse_key,
                    content_sha256=prepared.snapshot.content_sha256,
                    snapshot_is_dir=prepared.snapshot.is_dir,
                )
                if existing_result is not None:
                    return existing_result
                if conflict:
                    return RegistrationResult(
                        ok=False, kind=validated.kind, purpose=validated.purpose,
                        stage=validated.stage, error_code="reuse_conflict",
                        message=conflict, missing=(conflict,),
                    )
                if cancel is not None and cancel.is_set():
                    raise RegistrationCancelled()
                kind_root = self.store_root / validated.kind
                if prepared.snapshot.is_dir:
                    stem = prepared.snapshot.source_name or validated.purpose
                    try:
                        candidate, marker_reused = _allocate_publication(
                            kind_root, stem, prepared.reuse_key,
                            prepared.snapshot.content_sha256, True,
                        )
                        if not marker_reused:
                            _write_tree_publication(
                                prepared.snapshot, candidate,
                                prepared.publication["manifest"], self.limits,
                            )
                    except OSError as error:
                        return RegistrationResult(
                            ok=False, kind=validated.kind, purpose=validated.purpose,
                            stage=validated.stage, error_code="publish_failed",
                            message=f"持久化失败，交付目录写入没有完成：{error}",
                            missing=(f"持久化失败：{error}",),
                        )
                    saved = candidate
                else:
                    try:
                        saved_file, _digest, _reused_copy = publish_file_copy(
                            prepared.snapshot.payload_path,
                            dest_root=kind_root,
                            stem=prepared.snapshot.source_name,
                            params=prepared.publication["manifest"],
                            filename=prepared.snapshot.source_name,
                            marker_name=REGISTRATION_MANIFEST,
                        )
                    except SourceChanged as error:
                        return RegistrationResult(
                            ok=False, kind=validated.kind, purpose=validated.purpose,
                            stage=validated.stage, error_code="source_changed",
                            message=error.message, missing=error.missing,
                        )
                    except RegistrationError as error:
                        return RegistrationResult(
                            ok=False, kind=validated.kind, purpose=validated.purpose,
                            stage=validated.stage, error_code=error.code,
                            message=error.message, missing=error.missing,
                        )
                    except OSError as error:
                        return RegistrationResult(
                            ok=False, kind=validated.kind, purpose=validated.purpose,
                            stage=validated.stage, error_code="publish_failed",
                            message=f"持久化失败，交付目录写入没有完成：{error}",
                            missing=(f"持久化失败：{error}",),
                        )
                    candidate = saved_file.parent
                    saved = saved_file
                if cancel is not None and cancel.is_set():
                    self._record_recovery({
                        "schema_version": 1, "status": "pending_recovery",
                        "reason": "cancelled_before_ledger_add",
                        "path": str(candidate), "saved": str(saved),
                        "publication_key": prepared.reuse_key,
                        "content_sha256": prepared.snapshot.content_sha256,
                        "kind": validated.kind, "purpose": validated.purpose,
                        "stage": validated.stage,
                        "task_id": identity["task_id"],
                        "session_id": identity["session_id"],
                    })
                    raise RegistrationCancelled()
                meta = dict(prepared.publication["meta"])
                meta["registration"] = {
                    "schema_version": 1,
                    "manifest": REGISTRATION_MANIFEST if candidate.is_dir() else REGISTRATION_MANIFEST,
                    "publication_key": prepared.reuse_key,
                    "publication_dir": str(candidate),
                    "path": str(saved),
                    "task_id": identity["task_id"],
                    "task_attempt": identity["task_attempt"],
                    "session_id": identity["session_id"],
                    "invocation_id": identity["invocation_id"],
                    "approved_scope": "runtime",
                }
                try:
                    entry = ledger.add(
                        validated.kind,
                        path=saved,
                        summary=prepared.summary,
                        fingerprint=prepared.reuse_key,
                        parents=list(prepared.parents),
                        meta=meta,
                        link_current_receptor=False,
                        status="active",
                        site=validated.site,
                        frame=validated.frame,
                        evidence_class=validated.evidence_class,
                        published_by=identity["task_id"],
                    )
                except Exception as error:
                    recovery = self._record_recovery({
                        "schema_version": 1, "status": "pending_recovery",
                        "reason": "ledger_add_failed",
                        "path": str(candidate), "saved": str(saved),
                        "publication_key": prepared.reuse_key,
                        "content_sha256": prepared.snapshot.content_sha256,
                        "kind": validated.kind, "purpose": validated.purpose,
                        "stage": validated.stage,
                        "task_id": identity["task_id"],
                        "session_id": identity["session_id"],
                        "error": f"{type(error).__name__}: {error}",
                    })
                    return RegistrationResult(
                        ok=False, kind=validated.kind, purpose=validated.purpose,
                        stage=validated.stage, error_code="ledger_add_failed",
                        message=(
                            "已发布副本与登记不一致，已记录待恢复状态"
                            + (f"：{recovery}" if recovery else "")
                            + f"（{type(error).__name__}: {error}）"
                        ),
                        missing=(f"登记写入失败：{error}",),
                    )
                if cancel is not None and cancel.is_set():
                    removed = False
                    remove_error = ""
                    try:
                        ledger.remove(entry.handle)
                        removed = True
                    except Exception as error:
                        remove_error = f"{type(error).__name__}: {error}"
                    self._record_recovery({
                        "schema_version": 1, "status": "pending_recovery",
                        "reason": "cancelled_after_ledger_add",
                        "path": str(candidate), "saved": str(saved),
                        "publication_key": prepared.reuse_key,
                        "content_sha256": prepared.snapshot.content_sha256,
                        "kind": validated.kind, "purpose": validated.purpose,
                        "stage": validated.stage, "handle": str(entry.handle),
                        "removed": removed,
                        "error": remove_error,
                        "task_id": identity["task_id"],
                        "session_id": identity["session_id"],
                    })
                    raise RegistrationCancelled()
                return RegistrationResult(
                    ok=True, handle=str(entry.handle), kind=validated.kind,
                    purpose=validated.purpose, stage=validated.stage,
                    reused=False, summary=prepared.summary,
                    validation={
                        "ok": True, "stage": validated.stage, "reused": False,
                        "content_sha256": prepared.snapshot.content_sha256,
                        "coverage": dict(validated.coverage),
                        "limitations": list(validated.limitations),
                    },
                    limitations=tuple(validated.limitations),
                    content_sha256=prepared.snapshot.content_sha256,
                    path=str(saved),
                )
        finally:
            self._discard(staged)

    def register_sync(
        self,
        arguments: Mapping[str, Any],
        *,
        session: Any = None,
        ledger: Any = None,
        root: Path | None = None,
        cancel: threading.Event | None = None,
    ) -> RegistrationResult:
        dry_run = isinstance(arguments, Mapping) and arguments.get("dry_run") is True
        try:
            if session is None or ledger is None or root is None:
                raise RegistrationError("internal", "登记缺少运行时会话、登记表或任务工作目录", missing=("缺少运行时上下文",))
            prepared = self.prepare(
                arguments, session=session, ledger=ledger,
                root=Path(root), cancel=cancel,
            )
            if isinstance(prepared, RegistrationResult):
                if dry_run:
                    return replace(prepared, dry_run=True)
                return prepared
            if dry_run:
                validated = prepared.validated
                contract = contract_for(validated.kind, validated.purpose)
                validation = {
                    "ok": True,
                    "dry_run": True,
                    "stage": validated.stage,
                    "reused": False,
                    "resolved_path": prepared.resolved_path,
                    "content_sha256": prepared.snapshot.content_sha256,
                    "coverage": dict(validated.coverage),
                    "limitations": list(validated.limitations),
                    "issues": [],
                    "checklist": list(contract.checklist),
                    "contract": contract_payload(contract),
                }
                self.discard_staging(prepared)
                return RegistrationResult(
                    ok=True,
                    kind=validated.kind,
                    purpose=validated.purpose,
                    stage=validated.stage,
                    reused=False,
                    summary=prepared.summary,
                    validation=validation,
                    limitations=tuple(validated.limitations),
                    content_sha256=prepared.snapshot.content_sha256,
                    path=prepared.resolved_path,
                    resolved_path=prepared.resolved_path,
                    checklist=contract.checklist,
                    dry_run=True,
                )
            return self.commit(prepared, ledger, cancel=cancel)
        except RegistrationError as error:
            checklist = error.checklist
            if not checklist:
                try:
                    kind = _normalize_kind(arguments.get("kind") if isinstance(arguments, Mapping) else None)
                    purpose = _normalize_purpose(
                        kind,
                        arguments.get("purpose") if isinstance(arguments, Mapping) else None,
                        (),
                    )
                    checklist = contract_for(kind, purpose).checklist
                except Exception:
                    checklist = ()
            return RegistrationResult(
                ok=False, error_code=error.code, message=error.message,
                missing=error.missing, issues=error.issues,
                checklist=checklist, resolved_path=error.resolved_path,
                dry_run=dry_run,
            )
        except RegistrationCancelled:
            return RegistrationResult(
                ok=False, error_code="cancelled",
                message="登记已取消，没有发布引用", missing=("登记已取消",),
                dry_run=dry_run,
            )
        except Exception as error:
            return RegistrationResult(
                ok=False, error_code="internal",
                message=f"登记内部错误：{type(error).__name__}: {error}",
                missing=(f"内部错误：{type(error).__name__}",),
            )

    def register(
        self,
        arguments: Mapping[str, Any],
        *,
        session: Any = None,
        ledger: Any = None,
        root: Path | None = None,
        cancel: threading.Event | None = None,
    ) -> RegistrationResult:
        return self.register_sync(
            arguments, session=session, ledger=ledger, root=root, cancel=cancel
        )


def _outcome_text(result: RegistrationResult) -> str:
    if not result.ok:
        detail = "；".join(result.missing) if result.missing else result.message
        head = "预检未通过" if result.dry_run else "未登记"
        line = f"{head}：{detail}"
        if result.resolved_path:
            line += f"；解析路径：{result.resolved_path}"
        if result.checklist:
            line += "；checklist：" + "；".join(result.checklist[:8])
        return line
    if result.dry_run:
        line = (
            f"预检通过（可登记为 {result.kind}，用途 {result.purpose}，状态 {result.stage}）"
            f"；解析路径：{result.resolved_path or result.path}"
        )
        if result.checklist:
            line += "；checklist：" + "；".join(result.checklist[:8])
        return line
    if result.reused:
        head = f"已复用 {result.handle}（{result.kind}，用途 {result.purpose}，状态 {result.stage}）"
    else:
        head = f"已登记为 {result.handle}（{result.kind}，用途 {result.purpose}，状态 {result.stage}）"
    parts = [head, f"内容指纹 {result.content_sha256[:16]}"]
    if result.limitations:
        parts.append("限制：" + "；".join(result.limitations[:6]))
    else:
        parts.append("验证通过，没有额外限制")
    if result.reused:
        parts.append("本次只引用已有有效对象，没有重复发布")
    return "；".join(parts)


def _failure_kind(code: str) -> FailureKind:
    if code in ("invalid_argument", "invalid_metadata"):
        return FailureKind.ARGUMENT
    if code in ("out_of_scope", "missing_identity", "denied"):
        return FailureKind.PERMISSION
    if code in ("internal",):
        return FailureKind.INTERNAL
    return FailureKind.TOOL


class RegisterProductTool(Tool):
    spec = ToolSpec(
        name=TOOL_NAME,
        description=DESCRIPTION,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "当前任务工作区里已经生成的文件或目录路径；相对路径以任务 work/ 目录为根，建议写绝对路径"},
                "kind": {"type": "string", "enum": list(KINDS), "description": "对象类型：receptor / ligandset / artifact"},
                "summary": {"type": "string", "description": "非空的内容摘要"},
                "parents": {
                    "type": "array", "items": {"type": "string"},
                    "description": "实际使用的科研来源 handle；有科研来源时必填",
                },
                "purpose": {
                    "type": "string",
                    "description": "下游用途的简短标识：receptor 用 prepared_receptor / raw_receptor；ligandset 用 prepared_ligand_set / ligand_set；artifact 用 file 等；不能写整句描述",
                },
                "metadata": {
                    "type": "object",
                    "description": "可选描述项白名单：label / title / description / notes / note / tags；不能指定 stage、状态、授权根、指纹或当前对象",
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "true 时只校验并返回解析路径、issues 与 checklist，不发布、不写登记表",
                },
            },
            "required": ["path", "kind", "summary"],
            "additionalProperties": False,
        },
    )
    primary_argument = "path"
    context_argument = "ledger"
    session_argument = "session"
    root_argument = "root"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        session = arguments.get("session")
        root = arguments.get("root")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：登记科研产物缺少会话登记表。",
                failed=True, failure_kind=FailureKind.INTERNAL,
            )
        if session is None or root is None:
            return ToolResult(
                output="内核装配问题：登记缺少当前会话或任务工作目录。",
                failed=True, failure_kind=FailureKind.INTERNAL,
            )
        extra = sorted(str(key) for key in arguments if key not in PUBLIC_KEYS | INJECTED_KEYS)
        if extra:
            result = RegistrationResult(
                ok=False, error_code="invalid_argument",
                message="登记参数包含未允许的字段：" + "、".join(extra),
                missing=("参数包含未允许字段：" + "、".join(extra),),
            )
            return ToolResult(
                output=_outcome_text(result), failed=True,
                failure_kind=FailureKind.ARGUMENT, meta=result.meta(),
            )
        public = {key: arguments[key] for key in PUBLIC_KEYS if key in arguments}
        service = RegistrationService()
        cancel = threading.Event()
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(
            None,
            lambda: service.register_sync(
                public, session=session, ledger=ledger,
                root=Path(root), cancel=cancel,
            ),
        )
        try:
            result = await asyncio.shield(future)
        except asyncio.CancelledError:
            cancel.set()
            try:
                future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            except Exception:
                pass
            raise
        return ToolResult(
            output=_outcome_text(result),
            failed=not result.ok,
            failure_kind=None if result.ok else _failure_kind(result.error_code),
            meta=result.meta(),
        )


class ProductContractTool(Tool):
    """只读契约查询：返回 kind/purpose 的目录结构、manifest 模板与 checklist。"""

    spec = ToolSpec(
        name="product_contract",
        description=(
            "查询科研产物的登记契约：规范化 kind/purpose、必需目录结构、manifest 模板、"
            "parents 要求与 checklist。只读，不访问文件、不写登记表。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": list(KINDS),
                    "description": "receptor / ligandset / artifact",
                },
                "purpose": {
                    "type": "string",
                    "description": "prepared_receptor / raw_receptor / prepared_ligand_set / ligand_set / file 或短标识符",
                },
            },
            "required": ["kind", "purpose"],
            "additionalProperties": False,
        },
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            contract = contract_for(
                str(arguments.get("kind") or ""),
                str(arguments.get("purpose") or ""),
            )
        except RegistrationError as error:
            return ToolResult(
                output=error.message,
                failed=True,
                failure_kind=FailureKind.ARGUMENT,
                meta={"error_code": error.code, "missing": list(error.missing)},
            )
        return ToolResult(
            output=json.dumps(contract_payload(contract), ensure_ascii=False, indent=2),
            meta={"kind": contract.kind, "purpose": contract.purpose},
        )


def domain_tools() -> list[Tool]:
    """本模块登记的工具。"""
    return [RegisterProductTool(), ProductContractTool()]


registration_permission_check = check_registration_path

__all__ = [
    "TOOL_NAME", "DESCRIPTION", "REGISTRATION_MANIFEST", "VALIDATOR_VERSION",
    "RegistrationLimits", "RegistrationError", "RegistrationCancelled",
    "SourceChanged", "RegistrationResult", "PreparedRegistration",
    "RegistrationService", "RegisterProductTool", "ProductContractTool", "product_root",
    "staging_root", "recovery_root", "publish_file_copy", "discard_staging",
    "check_registration_path", "registration_permission_check", "domain_tools",
]
