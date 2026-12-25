"""RT5-S02: single dynamic task-environment context generator (C2 v1.0.0).

This module is the single source for the task/workspace/runtime environment
block shown to the model.  It consumes C1 input objects (never re-judges
filesystem inputs itself) and the verified runtime snapshot produced by
``execution.scientific_runtime``; it does not implement a second interpreter
probe.  Stable rules only state principles and must not duplicate paths.

Public API (registered in the RT5-S02 integration note):
  build_task_environment_context(session, workspace=None, ...) -> dict
  render_task_environment_context(context, locale=...) -> str
  render_environment_for(session, workspace=None, ...) -> str
  replace_environment_block(text, new_block, ...) -> str
  strip_environment_blocks(text, ...) -> str
  normalize_input_objects(objects) -> list[dict]
  StaticInputProvider
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

CONTRACT_VERSION = "rt5-parallel-contracts/1.0.0"
ENVIRONMENT_CONTEXT_SCHEMA = "rt5-environment-context/1"
CAPABILITY_STATUSES = ("verified", "unprobed", "probe_failed", "unavailable")
WORKSPACE_MODES = ("project", "task", "maintenance")
INPUT_FIELDS = (
    "ref", "kind", "purpose", "access", "members", "entrypoint",
    "version", "readonly", "state", "reason", "impact",
)
INPUT_KINDS = ("file", "dir", "report_dir", "registered", "unavailable")
INPUT_STATES = ("ready", "missing", "changed", "denied", "unsupported")
ACCESS_MODES = ("read_only", "read_write")

_UNSET = object()


class EnvironmentContextError(ValueError):
    """Raised when a required C2 field cannot be represented safely."""


def _clean_text(value: Any, limit: int = 600) -> str:
    """Single-line safe text without braces/control formatting placeholders."""
    text = str(value if value is not None else "")
    text = " ".join(text.replace("{", "(").replace("}", ")").split())
    return text[:limit]


def _display_path(path: Any) -> str:
    """Hide the host home prefix (render as ~) while keeping the legal path."""
    if not path:
        return ""
    text = str(path)
    try:
        home = str(Path.home().resolve())
    except OSError:
        home = str(Path.home())
    if text == home:
        return "~"
    if text.startswith(home + os.sep):
        return "~" + text[len(home):]
    return text


def _token(value: Any, prefix: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return prefix + hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


def _mask(value: Any, prefix: str) -> str:
    return _token(value, prefix)


def normalize_input_objects(objects: Iterable[Any] | None) -> list[dict[str, Any]]:
    """Copy C1 input objects into the exact frozen field set.

    No filesystem inspection, no path retention, no second authorization
    decision.  Malformed or empty-ref entries are dropped so no empty
    placeholder or unauthorized object can leak into the prompt.
    """
    result: list[dict[str, Any]] = []
    for raw in objects or ():
        if isinstance(raw, Mapping):
            get = raw.get
        else:
            get = lambda key, default=None, _item=raw: getattr(_item, key, default)
        ref = _clean_text(get("ref", ""), 160)
        if not ref:
            continue
        kind = _clean_text(get("kind", "unavailable"), 40)
        if kind not in INPUT_KINDS:
            kind = "unavailable"
        state = _clean_text(get("state", "unsupported"), 40)
        if state not in INPUT_STATES:
            state = "unsupported"
        access = _clean_text(get("access", "read_only"), 40)
        if access not in ACCESS_MODES:
            access = "read_only"
        members_raw = get("members", []) or []
        members: list[str] = []
        if not isinstance(members_raw, (str, bytes)):
            for item in members_raw:
                member = _clean_text(item, 240)
                if not member or member.startswith("/") or ".." in Path(member).parts:
                    continue
                if member not in members:
                    members.append(member)
        members.sort()
        entrypoint = _clean_text(get("entrypoint", ""), 240)
        if entrypoint and (entrypoint not in members or kind != "report_dir"):
            entrypoint = ""
        if kind == "report_dir" and state == "ready" and not entrypoint:
            state, reason = "unsupported", "报告目录缺少声明入口"
        else:
            reason = _clean_text(get("reason", ""), 300)
        if not reason and state != "ready":
            reason = f"输入状态：{state}"
        impact = _clean_text(get("impact", ""), 300)
        if not impact and state != "ready":
            impact = "依赖该输入的工作受影响"
        if state != "ready":
            state_raw = state
            state = state_raw
        result.append({
            "ref": ref,
            "kind": kind,
            "purpose": _clean_text(get("purpose", ""), 160),
            "access": access,
            "members": members,
            "entrypoint": entrypoint,
            "version": _clean_text(get("version", ""), 160),
            "readonly": bool(get("readonly", False)),
            "state": state,
            "reason": reason,
            "impact": impact,
        })
    result.sort(key=lambda row: (row["ref"], row["version"]))
    return result


class StaticInputProvider:
    """P00 contract-stub input provider: returns fixed C1-shaped objects."""

    def __init__(self, objects: Iterable[Any] | None = None) -> None:
        self._objects = normalize_input_objects(objects)

    def input_objects(self) -> list[dict[str, Any]]:
        return [dict(row, members=list(row.get("members") or [])) for row in self._objects]


def _iso_time(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return ""
    return datetime.fromtimestamp(number, timezone.utc).isoformat().replace("+00:00", "Z")


def _status_entry(status: str, reason: str = "") -> dict[str, str]:
    return {"status": status if status in CAPABILITY_STATUSES else "unprobed",
            "reason": _clean_text(reason)}


def _packages_from_report(report: Mapping[str, Any] | None) -> dict[str, Any]:
    report = report or {}
    verified = {str(k): _clean_text(v, 80) for k, v in dict(report.get("verified_packages") or {}).items() if str(k).strip()}
    unprobed = sorted({_clean_text(x, 120) for x in (report.get("unprobed_packages") or []) if str(x).strip()})
    failed: list[dict[str, str]] = []
    for row in report.get("probe_failed_packages") or []:
        if isinstance(row, Mapping):
            name, reason = _clean_text(row.get("name", ""), 120), _clean_text(row.get("reason", ""), 240)
        else:
            name, reason = _clean_text(row, 120), "probe_failed"
        if name:
            failed.append({"name": name, "reason": reason or "probe_failed"})
    unavailable = {str(k): _clean_text(v, 240) for k, v in dict(report.get("unavailable_packages") or {}).items() if str(k).strip()}
    return {"verified_packages": verified, "unprobed_packages": unprobed,
            "probe_failed_packages": failed, "unavailable_packages": unavailable}


def _empty_capabilities(reason: str, status: str = "unavailable") -> dict[str, Any]:
    return {
        "interpreter": _status_entry(status, reason),
        "verified_packages": {}, "unprobed_packages": [],
        "probe_failed_packages": [], "unavailable_packages": {},
        "isolation_backend": {
            "status": status, "backend": "", "version": "",
            "directory": False, "network": False, "process": False,
            "resources": False, "home_isolated": False,
            "inputs_readable": None, "inputs_readonly": None, "reason": _clean_text(reason),
        },
        "resource_limits": {
            "cpu": "unknown", "memory": "unknown", "pids": "unknown",
            "disk_quota": "unknown", "runtime_timeout_seconds": "unknown",
        },
    }


def _capability_snapshot(
    runtime_state: Any = None,
    *,
    probe_report: Mapping[str, Any] | None = None,
    sandbox_capabilities: Any = None,
    tools_available: bool = True,
) -> dict[str, Any]:
    """Build C2.2 capabilities only from verified runtime measurements."""
    if not tools_available:
        return _empty_capabilities("当前角色未启用工具")
    report = _packages_from_report(probe_report)
    if runtime_state is None:
        if probe_report and isinstance(probe_report.get("interpreter"), Mapping):
            raw = probe_report["interpreter"]
            interp = {"status": str(raw.get("status") or "unprobed"),
                      "path": _clean_text(raw.get("path", ""), 240),
                      "version": _clean_text(raw.get("version", ""), 80),
                      "reason": _clean_text(raw.get("reason", ""), 300)}
            interp["status"] = interp["status"] if interp["status"] in CAPABILITY_STATUSES else "unprobed"
        else:
            interp = _status_entry("unprobed", "尚未探测当前受控解释器")
            interp.update({"path": "", "version": ""})
        snapshot = _empty_capabilities("尚未探测隔离后端", "unprobed")
        snapshot["interpreter"] = interp
        snapshot.update(report)
        return _merge_probe_report(snapshot, probe_report)

    code = str(getattr(runtime_state, "code", "") or "")
    reason = _clean_text(getattr(runtime_state, "reason", "") or "", 300)
    manifest = getattr(runtime_state, "manifest", None)
    declared = [str(item.name) for item in (getattr(manifest, "packages", ()) or ())]
    verified = {str(k): _clean_text(v, 80) for k, v in dict(getattr(runtime_state, "verified_packages", {}) or {}).items()}
    unavailable = {str(k): _clean_text(v, 240) or "import_failed"
                   for k, v in dict(getattr(runtime_state, "unavailable_packages", {}) or {}).items()}
    ready = bool(getattr(runtime_state, "interpreter_ready", False))
    interp_path = str(getattr(runtime_state, "interpreter", "") or "")
    if interp_path and not (interp_path.startswith("/opt/vsagent/runtime/") or "/" not in interp_path):
        interp_path = Path(interp_path).name
    version = str(getattr(runtime_state, "python_version", "") or "")
    if ready and interp_path:
        interp = {"status": "verified", "path": interp_path, "version": version, "reason": ""}
    elif code == "runtime_missing":
        interp = _status_entry("unavailable", reason or "受控解释器不可用"); interp.update({"path": "", "version": ""})
    elif code == "sandbox_unavailable":
        interp = _status_entry("unprobed", reason or "隔离后端不可用，解释器未探测"); interp.update({"path": "", "version": ""})
    elif code == "execution_failed":
        interp = _status_entry("probe_failed", reason or "受控解释器探测失败"); interp.update({"path": "", "version": ""})
    else:
        interp = _status_entry("unavailable" if not ready else "verified", reason or "受控解释器状态未确认")
        interp.update({"path": interp_path if ready else "", "version": version if ready else ""})

    unprobed = list(report["unprobed_packages"])
    failed = list(report["probe_failed_packages"])
    for name, why in unavailable.items():
        if name not in verified:
            report["unavailable_packages"][name] = why
    for name in declared:
        if name in verified or name in report["unavailable_packages"] or name in unprobed:
            continue
        if any(row["name"] == name for row in failed):
            continue
        if not ready or code in ("runtime_missing", "sandbox_unavailable"):
            unprobed.append(name)
        elif code == "execution_failed":
            failed.append({"name": name, "reason": reason or "probe_failed"})
        else:
            unprobed.append(name)

    caps = dict(getattr(runtime_state, "capabilities", {}) or {})
    backend = str(caps.get("backend") or "")
    directory, network, process = bool(caps.get("directory")), bool(caps.get("network")), bool(caps.get("process"))
    mount_ok = caps.get("inputs_readable") is not False and caps.get("inputs_readonly") is not False
    if backend and code != "sandbox_unavailable" and directory and network and process and mount_ok:
        iso_status, iso_reason = "verified", ""
    elif backend:
        iso_status, iso_reason = "probe_failed", reason or "隔离能力未全部通过实测"
    else:
        iso_status, iso_reason = "unavailable", reason or "未发现可用隔离后端"
    iso_version = ""
    if sandbox_capabilities is not None and str(getattr(sandbox_capabilities, "backend", "") or "") == backend:
        iso_version = str(getattr(sandbox_capabilities, "version", "") or "")
    isolation = {
        "status": iso_status, "backend": backend, "version": iso_version,
        "directory": directory, "network": network, "process": process,
        "resources": False, "home_isolated": bool(caps.get("home_isolated")),
        "inputs_readable": caps.get("inputs_readable"), "inputs_readonly": caps.get("inputs_readonly"),
        "reason": _clean_text(iso_reason),
    }
    raw_limits = dict(getattr(runtime_state, "limits", {}) or {})
    timeout = raw_limits.get("runtime_timeout_seconds")
    timeout_value: Any = "unknown"
    if isinstance(timeout, (int, float)) and timeout > 0:
        timeout_value = int(timeout)
    elif isinstance(timeout, str) and timeout.strip():
        timeout_value = _clean_text(timeout, 40)
    limits = {
        "cpu": _clean_text(raw_limits.get("cpu", "unknown"), 80) or "unknown",
        "memory": _clean_text(raw_limits.get("memory", "unknown"), 80) or "unknown",
        "pids": _clean_text(raw_limits.get("pids", "unknown"), 80) or "unknown",
        "disk_quota": _clean_text(raw_limits.get("disk_quota", "unknown"), 80) or "unknown",
        "runtime_timeout_seconds": timeout_value,
    }
    snapshot = {
        "interpreter": interp,
        "verified_packages": verified,
        "unprobed_packages": sorted(set(unprobed)),
        "probe_failed_packages": failed,
        "unavailable_packages": report["unavailable_packages"],
        "isolation_backend": isolation,
        "resource_limits": limits,
    }
    checked = _iso_time(getattr(runtime_state, "checked_at", 0))
    if checked:
        snapshot["verified_at"] = checked
    return _merge_probe_report(snapshot, probe_report)


def _merge_probe_report(snapshot: dict[str, Any], probe_report: Mapping[str, Any] | None) -> dict[str, Any]:
    if not probe_report:
        return snapshot
    report = _packages_from_report(probe_report)
    for key in ("verified_packages", "unprobed_packages", "probe_failed_packages", "unavailable_packages"):
        if key in probe_report:
            snapshot[key] = report[key]
    if isinstance(probe_report.get("interpreter"), Mapping):
        raw = probe_report["interpreter"]
        status = str(raw.get("status") or "unprobed")
        snapshot["interpreter"] = {"status": status if status in CAPABILITY_STATUSES else "unprobed",
            "path": _clean_text(raw.get("path", ""), 240), "version": _clean_text(raw.get("version", ""), 80),
            "reason": _clean_text(raw.get("reason", ""), 300)}
    if isinstance(probe_report.get("isolation_backend"), Mapping):
        snapshot["isolation_backend"].update(dict(probe_report["isolation_backend"]))
    if isinstance(probe_report.get("resource_limits"), Mapping):
        limits = dict(probe_report["resource_limits"])
        snapshot["resource_limits"].update(limits)
        if probe_report.get("resources_verified") is True:
            snapshot["isolation_backend"]["resources"] = True
    if "verified_at" in probe_report:
        if probe_report["verified_at"]:
            snapshot["verified_at"] = str(probe_report["verified_at"])
        else:
            snapshot.pop("verified_at", None)
    return snapshot


def _access_capabilities(session, workspace, mode, inputs, tools_available, explicit=None, capabilities=None):
    if not tools_available:
        return {
            "reference_resolution": _status_entry("unavailable", "当前角色未启用工具"),
            "file_read": _status_entry("unavailable", "当前角色未启用工具"),
            "shared_state_write": _status_entry("unavailable", "未授予共享状态修改能力"),
        }
    ready_inputs = [row for row in inputs if row.get("state") == "ready"]
    iso = (capabilities or {}).get("isolation_backend") or {}
    if iso.get("inputs_readable") is False:
        file_read = _status_entry("probe_failed", "输入在隔离环境中不可读")
    elif iso.get("inputs_readonly") is False:
        file_read = _status_entry("probe_failed", "输入只读性核验失败")
    elif ready_inputs or workspace is not None:
        file_read = _status_entry("verified", "按本次获准输入与受控读取范围")
    else:
        file_read = _status_entry("unprobed", "尚未确认可读文件范围")
    reference_resolution = (_status_entry("verified", "仅解析本次已声明引用")
                            if (ready_inputs or getattr(session, "input_refs", None))
                            else _status_entry("unprobed", "当前未核验引用解析能力"))
    access = {
        "reference_resolution": reference_resolution,
        "file_read": file_read,
        "shared_state_write": _status_entry("unavailable", "未授予共享状态修改能力"),
    }
    if explicit:
        for key in access:
            row = explicit.get(key)
            if isinstance(row, Mapping):
                status = str(row.get("status") or "")
                if status in CAPABILITY_STATUSES:
                    access[key] = _status_entry(status, str(row.get("reason") or ""))
            elif isinstance(row, str) and row in CAPABILITY_STATUSES:
                access[key] = _status_entry(row, "")
    return access


def _resolve_inputs(inputs, input_provider, session, workspace):
    raw = None
    if input_provider is not None:
        try:
            if hasattr(input_provider, "input_objects"):
                raw = input_provider.input_objects()
            elif hasattr(input_provider, "environment_inputs"):
                raw = input_provider.environment_inputs()
            elif callable(input_provider):
                raw = input_provider()
        except Exception:
            raw = []
    elif inputs is not None:
        raw = inputs
    elif hasattr(session, "input_objects"):
        try:
            raw = session.input_objects() if callable(session.input_objects) else session.input_objects
        except Exception:
            raw = []
    elif workspace is not None and hasattr(workspace, "input_objects"):
        try:
            raw = workspace.input_objects() if callable(workspace.input_objects) else workspace.input_objects
        except Exception:
            raw = []
    return normalize_input_objects(raw)


def _workspace_mode(session, workspace=None):
    raw = str(getattr(session, "workspace_mode", "") or "").strip()
    if raw in WORKSPACE_MODES:
        return raw
    if getattr(session, "depth", 0) > 0 or str(getattr(session, "parent_id", "") or ""):
        return "task"
    return "project"


def _resolve_workspace(session, mode, workspace, workspace_root):
    if workspace is not None:
        return workspace
    if mode == "task":
        try:
            from vsagent.core.agent.execution.workspace import workspace_for
            return workspace_for(session, workspace_root)
        except Exception:
            return None
    return None


def _paths_for(mode, session, workspace, workspace_root):
    work = None
    outputs = None
    topics = []
    if workspace is not None:
        work = (getattr(workspace, "work", None) or getattr(workspace, "writable", None)
                or getattr(workspace, "root", None))
        outputs = getattr(workspace, "outputs", None)
        names = getattr(workspace, "reference_names", None)
        if callable(names):
            try:
                topics = [str(x) for x in names() if str(x)]
            except Exception:
                topics = []
    if work is None:
        root = workspace_root
        if root is None:
            try:
                from vsagent.core.paths import project_root
                root = project_root()
            except Exception:
                root = None
        if root is not None:
            base = Path(root)
            work = base
            outputs = base / "outputs"
    return _display_path(work), (_display_path(outputs) if outputs else ""), sorted(set(topics))


def compute_dynamic_lines_version(context):
    payload = {key: value for key, value in context.items()
               if key not in ("dynamic_lines_version", "rendered")}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return "env-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_task_environment_context(
    session,
    workspace=None,
    *,
    inputs=None,
    input_provider=None,
    runtime_state=_UNSET,
    sandbox_capabilities=None,
    probe_report=None,
    tool_names=None,
    tools_available=None,
    access=None,
    workspace_root=None,
    locale="zh",
):
    """Produce the single C2 environment context for a session/workspace."""
    mode = _workspace_mode(session, workspace)
    resolved = _resolve_workspace(session, mode, workspace, workspace_root)
    if tools_available is None:
        tools_available = bool(list(tool_names)) if tool_names is not None else True
    work_directory, output_directory, topics = _paths_for(mode, session, resolved, workspace_root)
    input_objects = _resolve_inputs(inputs, input_provider, session, resolved)

    state = runtime_state
    computed = False
    sandbox_caps = sandbox_capabilities
    effective_report = probe_report
    if state is _UNSET:
        if tools_available:
            try:
                from vsagent.core.agent.execution import scientific_runtime as _rt
                state = _rt.runtime_state(resolved) if resolved is not None else _rt.runtime_state(None)
                computed = True
            except Exception as error:
                state = None
                effective_report = dict(probe_report or {})
                effective_report.setdefault("interpreter", {"status": "probe_failed", "reason": str(error)})
        else:
            state = None
    if computed and sandbox_caps is None:
        try:
            from vsagent.core.agent.execution import sandbox as _sandbox
            sandbox_caps = _sandbox.probe()
        except Exception:
            sandbox_caps = None
    capabilities = _capability_snapshot(
        state, probe_report=effective_report, sandbox_capabilities=sandbox_caps,
        tools_available=tools_available,
    )
    access_caps = _access_capabilities(session, resolved, mode, input_objects, tools_available, access, capabilities)
    backend = str(capabilities.get("isolation_backend", {}).get("backend") or "")
    isolated_home = "/home/worker" if (
        mode == "task" and capabilities.get("isolation_backend", {}).get("status") == "verified"
    ) else ""
    user = str(os.environ.get("USER") or os.environ.get("LOGNAME") or "")
    identity = {
        "user": _clean_text(user, 80),
        "home": isolated_home,
        "workspace_mode": mode,
        "sandbox_backend": _clean_text(backend, 80),
        "session": _mask(getattr(session, "id", ""), "ses_"),
        "task": _mask(getattr(session, "logical_task_id", "") or getattr(session, "task_id", ""), "task_"),
        "attempt": max(0, int(getattr(session, "task_attempt", 0) or 0)),
        "tools_available": bool(tools_available),
        "reference_topics": topics,
        "reference_directory": "references/" if topics else "",
    }
    context = {
        "work_directory": work_directory,
        "output_directory": output_directory,
        "available_inputs": input_objects,
        "runtime_identity": identity,
        "capabilities": capabilities,
        "access_capabilities": access_caps,
        "contract_version": CONTRACT_VERSION,
        "schema": ENVIRONMENT_CONTEXT_SCHEMA,
        "locale": locale if locale in ("zh", "en") else "zh",
    }
    context["dynamic_lines_version"] = compute_dynamic_lines_version(context)
    return context


_STATUS_ZH = {"verified": "已验证", "unprobed": "未探测", "probe_failed": "探测失败", "unavailable": "不可用"}
_STATUS_EN = {"verified": "verified", "unprobed": "unprobed", "probe_failed": "probe failed", "unavailable": "unavailable"}
_FINAL_LINE_ZH = "环境说明以本次运行时的动态状态为准；引用只用于定位，访问以本次授权为准。"
_FINAL_LINE_EN = "This environment statement reflects current runtime state; references locate objects and access follows this authorization."
_START_ZH = (
    "你正在独立的任务工作空间中执行当前委派。",
    "当前为主会话。",
    "当前为维护模式，工作范围以本次授权为准。",
    "当前角色未启用工具，仅根据对话中已提供的内容回答。",
)
_START_EN = (
    "You are working in an isolated task workspace for this delegation.",
    "You are in the main session.",
    "Maintenance mode is active; the working scope is limited to this authorization.",
    "Tools are disabled for this role; answer only from the context provided in conversation.",
)


def _status_label(status, locale):
    return (_STATUS_ZH if locale == "zh" else _STATUS_EN).get(status, status)


def _format_input(row, locale, no_tools=False):
    ref = _clean_text(row.get("ref", ""), 160)
    kind = _clean_text(row.get("kind", ""), 40) or "object"
    state = str(row.get("state") or "unsupported")
    read_only = row.get("access") == "read_only" or bool(row.get("readonly"))
    access = ("只读" if read_only else "读写") if locale == "zh" else ("read only" if read_only else "read/write")
    bits = [kind, access]
    if state != "ready":
        if state == "denied":
            bits.append("已拒绝" if locale == "zh" else "denied")
        else:
            bits.append(f"状态 {state}" if locale == "zh" else f"state {state}")
    else:
        entrypoint = _clean_text(row.get("entrypoint", ""), 200)
        if entrypoint:
            bits.append(f"入口 {entrypoint}" if locale == "zh" else f"entrypoint {entrypoint}")
        members = row.get("members") or []
        if members:
            joined = "、".join(members) if locale == "zh" else ", ".join(members)
            bits.append(f"成员 {joined}" if locale == "zh" else f"members {joined}")
    if no_tools:
        bits.append("仅作为对话上下文引用" if locale == "zh" else "conversation context only")
    sep = "，" if locale == "zh" else ", "
    text = f"{ref}（" + "，".join(bits) + "）" if locale == "zh" else f"{ref} (" + ", ".join(bits) + ")"
    if state != "ready":
        reason = _clean_text(row.get("reason", ""), 200)
        impact = _clean_text(row.get("impact", ""), 200)
        if reason:
            text += f"；原因：{reason}" if locale == "zh" else f"; reason: {reason}"
        if impact:
            text += f"；影响：{impact}" if locale == "zh" else f"; impact: {impact}"
    return text


def _runtime_summary(caps, locale):
    parts = []
    interp = caps.get("interpreter") or {}
    ist = str(interp.get("status") or "unprobed")
    iver = _clean_text(interp.get("version", ""), 80)
    ipath = _clean_text(interp.get("path", ""), 240)
    ireason = _clean_text(interp.get("reason", ""), 240)
    if ist == "verified":
        if locale == "zh":
            parts.append(f"受控 Python {iver}（已验证" + (f"；解释器 {ipath}" if ipath else "") + "）")
        else:
            parts.append(f"controlled Python {iver} (verified" + (f"; interpreter {ipath}" if ipath else "") + ")")
    else:
        label = _status_label(ist, locale)
        parts.append(("Python " if locale == "en" else "Python ") + label + (f"（{ireason}）" if locale == "zh" and ireason else (f" ({ireason})" if ireason else "")))
    verified = caps.get("verified_packages") or {}
    if verified:
        listing = "、".join(f"{n} {verified[n]}" for n in sorted(verified)) if locale == "zh" else ", ".join(f"{n} {verified[n]}" for n in sorted(verified))
        parts.append(("已验证库：" if locale == "zh" else "verified packages: ") + listing)
    unprobed = caps.get("unprobed_packages") or []
    if unprobed:
        parts.append(("未探测库：" if locale == "zh" else "unprobed packages: ") + ("、".join(sorted(unprobed)) if locale == "zh" else ", ".join(sorted(unprobed))))
    failed = caps.get("probe_failed_packages") or []
    if failed:
        listing = "、".join(f"{r.get('name')}（{r.get('reason')}）" for r in failed) if locale == "zh" else ", ".join(f"{r.get('name')} ({r.get('reason')})" for r in failed)
        parts.append(("探测失败库：" if locale == "zh" else "probe-failed packages: ") + listing)
    unavailable = caps.get("unavailable_packages") or {}
    if unavailable:
        listing = "、".join(f"{n}（{unavailable[n]}）" for n in sorted(unavailable)) if locale == "zh" else ", ".join(f"{n} ({unavailable[n]})" for n in sorted(unavailable))
        parts.append(("不可用库：" if locale == "zh" else "unavailable packages: ") + listing)
    iso = caps.get("isolation_backend") or {}
    iso_status = str(iso.get("status") or "unprobed")
    iso_reason = _clean_text(iso.get("reason", ""), 240)
    if iso_status == "verified":
        if locale == "zh":
            detail = "目录、网络、进程隔离已验证"
            if iso.get("home_isolated"):
                detail += "、HOME 隔离已验证"
            if iso.get("version"):
                detail += f"（{iso.get('backend')} {iso.get('version')}）"
            if iso.get("inputs_readable") is False:
                detail += "；输入可读校验未通过"
            if iso.get("inputs_readonly") is False:
                detail += "；输入只读校验未通过"
        else:
            detail = "directory, network and process isolation verified"
            if iso.get("home_isolated"):
                detail += ", HOME isolation verified"
            if iso.get("version"):
                detail += f" ({iso.get('backend')} {iso.get('version')})"
        parts.append(detail)
    else:
        prefix = {"probe_failed": "隔离探测未通过", "unavailable": "无可用隔离后端"}.get(iso_status, "隔离能力未探测") if locale == "zh" else {
            "probe_failed": "isolation probe failed", "unavailable": "no isolation backend available"}.get(iso_status, "isolation not probed")
        parts.append(prefix + (f"（{iso_reason}）" if locale == "zh" and iso_reason else (f" ({iso_reason})" if iso_reason else "")))
    if iso.get("resources") is True:
        limits = caps.get("resource_limits") or {}
        if locale == "zh":
            parts.append("资源限制：" + "、".join(f"{k}={limits.get(k)}" for k in ("cpu", "memory", "pids", "disk_quota")))
        else:
            parts.append("resource limits: " + ", ".join(f"{k}={limits.get(k)}" for k in ("cpu", "memory", "pids", "disk_quota")))
    else:
        parts.append("资源限制未验证" if locale == "zh" else "resource limits unverified")
    return ("；" if locale == "zh" else "; ").join(part for part in parts if part)


def _access_line(context, locale):
    access = context.get("access_capabilities") or {}
    labels = (("reference_resolution", "引用解析", "reference resolution"),
              ("file_read", "文件读取", "file read"),
              ("shared_state_write", "共享状态修改", "shared state write"))
    bits = []
    for key, zh, en in labels:
        row = access.get(key) or {}
        status = _status_label(str(row.get("status") or "unprobed"), locale)
        reason = _clean_text(row.get("reason", ""), 160)
        label = zh if locale == "zh" else en
        suffix = (f"（{reason}）" if locale == "zh" else f" ({reason})") if reason else ""
        bits.append(f"{label}={status}{suffix}")
    return ("操作权限：" if locale == "zh" else "Operation permissions: ") + ("；" if locale == "zh" else "; ").join(bits)


def render_task_environment_context(context, *, locale=None, mode=None, tools_available=None):
    """Render the single environment block; empty values are omitted."""
    locale = locale if locale in ("zh", "en") else str(context.get("locale") or "zh")
    if locale not in ("zh", "en"):
        locale = "zh"
    identity = context.get("runtime_identity") or {}
    mode = mode or str(identity.get("workspace_mode") or "project")
    if tools_available is None:
        tools_available = bool(identity.get("tools_available", True))
    inputs = context.get("available_inputs") or []
    lines = []
    if not tools_available:
        lines.append("当前角色未启用工具，仅根据对话中已提供的内容回答。" if locale == "zh"
                     else "Tools are disabled for this role; answer only from the context provided in conversation.")
        if inputs:
            sep = "；" if locale == "zh" else "; "
            rendered = sep.join(_format_input(row, locale, no_tools=True) for row in inputs)
            lines.append(("本次获准输入：" if locale == "zh" else "Authorized inputs: ") + rendered + ("。" if locale == "zh" else "."))
        lines.append("不得声称可访问未提供的位置或执行命令。" if locale == "zh"
                     else "Do not claim access to unprovided locations or command execution.")
        lines.append(_FINAL_LINE_ZH if locale == "zh" else _FINAL_LINE_EN)
        return "\n".join(lines)

    if mode == "task":
        lines.append("你正在独立的任务工作空间中执行当前委派。" if locale == "zh"
                     else "You are working in an isolated task workspace for this delegation.")
        lines.append("父任务通过已授权的输入引用向你提供资料；你可以使用本次任务明确列出的对象、文件和目录。" if locale == "zh"
                     else "The parent task supplies materials through authorized input references; use only the objects, files and directories listed for this task.")
    elif mode == "maintenance":
        lines.append("当前为维护模式，工作范围以本次授权为准。" if locale == "zh"
                     else "Maintenance mode is active; the working scope is limited to this authorization.")
    else:
        lines.append("当前为主会话。" if locale == "zh" else "You are in the main session.")

    work = _clean_text(context.get("work_directory", ""), 400)
    if work:
        lines.append(f"当前工作目录：{work}" if locale == "zh" else f"Work directory: {work}")
    if inputs:
        joined = ("；" if locale == "zh" else "; ").join(_format_input(row, locale) for row in inputs)
        lines.append(("本次获准输入：" if locale == "zh" else "Authorized inputs: ") + joined + ("。" if locale == "zh" else "."))
    outputs = _clean_text(context.get("output_directory", ""), 400)
    if outputs:
        lines.append(f"交付目录：{outputs}" if locale == "zh" else f"Output directory: {outputs}")
    runtime = _runtime_summary(context.get("capabilities") or {}, locale)
    if runtime:
        lines.append(("可用运行环境：" if locale == "zh" else "Runtime: ") + runtime + ("。" if locale == "zh" else "."))
    topics = [str(x) for x in (identity.get("reference_topics") or []) if str(x)]
    if topics:
        joined = "、".join(topics) if locale == "zh" else ", ".join(topics)
        lines.append(("可按需读取的参考资料：references/（仅限已声明主题：" if locale == "zh"
                      else "Optional references under references/ (declared topics only: ") + joined + ("）。" if locale == "zh" else ")."))
    lines.append(_access_line(context, locale) + ("。" if locale == "zh" else "."))
    if mode == "task":
        if locale == "zh":
            lines.append("请根据输入对象的实际类型进行访问。目录形式的报告优先使用已声明的入口文件。")
            lines.append("临时程序、中间数据和调试文件保存在当前工作空间。如果必要输入缺失或不可访问，说明具体缺口及影响。")
            lines.append("不要根据历史路径、本地安装位置或文件名称猜测输入位置。")
        else:
            lines.append("Access inputs according to their declared type; read directory reports from the declared entrypoint first.")
            lines.append("Keep temporary programs, intermediate data and debug files in the current workspace; explain missing or inaccessible inputs and their impact.")
            lines.append("Do not guess input locations from historical paths, local installations or file names.")
    elif mode == "maintenance":
        lines.append("未验证的能力不声明为已启用；维护范围以本次授权为准。" if locale == "zh"
                     else "Do not claim unverified capabilities are enabled; maintenance scope follows this authorization.")
    else:
        lines.append("只使用本次确认可用的对象和位置；原件保持只读；不要推断未授权目录。" if locale == "zh"
                     else "Use only the objects and locations confirmed for this task; originals remain read-only; do not infer unauthorized directories.")
    lines.append(_FINAL_LINE_ZH if locale == "zh" else _FINAL_LINE_EN)
    return "\n".join(lines)


def render_environment_for(session, workspace=None, *, locale="zh", **kwargs):
    context = build_task_environment_context(session, workspace, locale=locale, **kwargs)
    return render_task_environment_context(context, locale=locale)


def _is_block_start(line):
    text = line.strip()
    return any(text == start or text.startswith(start) for start in (*_START_ZH, *_START_EN))


def _is_block_end(line):
    text = line.strip()
    return text in (_FINAL_LINE_ZH, _FINAL_LINE_EN)


def _block_spans(lines):
    spans = []
    index = 0
    while index < len(lines):
        if _is_block_start(lines[index]):
            end = index
            while end < len(lines) and not _is_block_end(lines[end]):
                end += 1
            if end < len(lines):
                spans.append((index, end))
                index = end + 1
                continue
        index += 1
    return spans


def strip_environment_blocks(text):
    """Remove every generated environment block from text (all locales)."""
    lines = str(text or "").splitlines()
    spans = _block_spans(lines)
    if not spans:
        return str(text or "").strip("\n")
    removed = set()
    for start, end in spans:
        removed.update(range(start, end + 1))
    kept = [line for index, line in enumerate(lines) if index not in removed]
    result = "\n".join(kept)
    while "\n\n\n" in result:
        result = result.replace("\n\n\n", "\n\n")
    return result.strip("\n")


def replace_environment_block(text, new_block):
    """Replace old environment blocks with exactly one new block (never append old)."""
    new_block = str(new_block or "").strip()
    source = str(text or "")
    lines = source.splitlines()
    spans = _block_spans(lines)
    if not new_block:
        return strip_environment_blocks(source)
    if not spans:
        return (source.rstrip() + "\n\n" + new_block) if source.strip() else new_block
    start, end = spans[0]
    prefix = lines[:start]
    suffix_lines = lines[end + 1:]
    suffix = strip_environment_blocks("\n".join(suffix_lines))
    pieces = []
    if prefix and "\n".join(prefix).strip():
        pieces.append("\n".join(prefix).strip("\n"))
    pieces.append(new_block)
    if suffix and suffix.strip():
        pieces.append(suffix.strip("\n"))
    return "\n\n".join(pieces)


__all__ = [
    "CONTRACT_VERSION",
    "ENVIRONMENT_CONTEXT_SCHEMA",
    "CAPABILITY_STATUSES",
    "EnvironmentContextError",
    "StaticInputProvider",
    "build_task_environment_context",
    "compute_dynamic_lines_version",
    "normalize_input_objects",
    "render_environment_for",
    "render_task_environment_context",
    "replace_environment_block",
    "strip_environment_blocks",
]
