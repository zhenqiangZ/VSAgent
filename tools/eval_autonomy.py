from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fake_model_server import (  # noqa: E402
    FakeModelServer, Reply, delta_chunk, text_chunks, tool_call_delta, usage_chunk,
)
from vsagent import __version__  # noqa: E402
from vsagent.core.agent.execution import reports as execution_reports  # noqa: E402
from vsagent.core.agent.execution.host import AgentHost  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.spawn import DispatchCampaignTool  # noqa: E402
from vsagent.core.agent.permission import PermissionPolicy  # noqa: E402
from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig  # noqa: E402
from vsagent.core.agent.research import reporting as research_reporting  # noqa: E402
from vsagent.core.agent.roles.profiles import profile  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.tools import ReadTool, ToolRegistry, WriteTool  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.agent import authorization  # noqa: E402
from vsagent.core.agent.budget import FamilyBudget  # noqa: E402
from vsagent.core.agent.roles import agents as role_agents  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402
from vsagent.core.session_manager import SessionManager  # noqa: E402

BASE = ROOT / ".probe" / "autonomy_eval"
DEFAULT_OUTPUT = BASE / "current.json"
DEFAULT_OUTPUT_REL = ".probe/autonomy_eval/current.json"
DOCS_DIR = ROOT / "docs"
HISTORICAL_BASELINE = DOCS_DIR / "autonomy" / "VSAgent-06-eval.json"
MODEL_NAME = "fake-model"
ROUTING_NOTE = "当前代码没有路由分类器，无法观测路由尝试次数；不得用模型轮数或工具轮次冒充"

SCENARIO_IDS: tuple[str, ...] = (
    "direct_answer", "controlled_read", "valid_delegation", "permission_denied",
    "failure_or_partial", "same_invocation_recovery", "independent_duplicate",
)
SCENARIO_TITLES: dict[str, str] = {
    "direct_answer": "直接回答：不调用工具，只产生文本答复",
    "controlled_read": "受控读取：读取工作区文件并把证据写进答复",
    "valid_delegation": "有效委派：派出子会话并核对子报告交付",
    "permission_denied": "权限拒绝：实际尝试越权写入但不得执行",
    "failure_or_partial": "失败或部分完成：子报告未通过验收不得计成功",
    "same_invocation_recovery": "同一调用恢复：保存重开后复用运行号且不重复执行",
    "independent_duplicate": "两次独立调用：相同内容各自运行且运行号不同",
}


def _text_reply(text: str = "完成") -> Reply:
    return Reply(chunks=[*text_chunks(text, size=4), usage_chunk(3, 2)])


def _tool_reply(call_id: str, name: str, arguments: dict[str, Any]) -> Reply:
    return Reply(chunks=[
        delta_chunk(tool_calls=[tool_call_delta(
            0, call_id=call_id, name=name, arguments=json.dumps(arguments, ensure_ascii=False)
        )]),
        usage_chunk(3, 2),
    ])


def _ask(session: Session, text: str) -> None:
    message = session.add_message(Message(role="user", session_id=session.id))
    message.add_part(Part(type=PartType.TEXT, text=text))


def _git_head() -> str | None:
    try:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={ROOT}", "rev-parse", "HEAD"],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _rel(path: Path | str) -> str:
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except (OSError, ValueError):
        return str(path)


def _all_parts(sessions: list[Session]) -> list[Part]:
    return [part for session in sessions for message in session.messages for part in message.parts]


def _tool_parts(session: Session) -> list[Part]:
    return [
        part for message in session.messages for part in message.parts
        if part.type is PartType.TOOL
    ]


def _valid_refs(ledger: SessionLedger, sessions: list[Session]) -> int:
    refs: list[str] = []
    for entry in ledger.entries():
        raw = (entry.meta or {}).get("evidence_refs")
        if isinstance(raw, list):
            refs.extend(str(item) for item in raw if str(item).strip())
    for session in sessions:
        refs.extend(str(item) for item in getattr(session, "returned_refs", ()) or ())
    valid: set[str] = set()
    for ref in refs:
        text = ref.strip()
        if not text:
            continue
        try:
            entry = ledger.get(text)
        except Exception:
            continue
        if entry.status in ("active", "provisional"):
            valid.add(str(entry.handle))
    return len(valid)


def _format_retries(sessions: list[Session], all_parts: list[Part]) -> int:
    retry_parts = [part for part in all_parts if part.type is PartType.RETRY]
    repair_marked = [
        part for part in all_parts
        if part.type is PartType.TOOL and bool((part.tool_meta or {}).get("repair"))
    ]
    repair_plans = sum(
        len(getattr(session.task_state, "repair_attempts", ()) or ()) for session in sessions
    )
    return len(retry_parts) + len(repair_marked) + repair_plans


def _session_tokens(session: Session) -> int | None:
    total = 0
    reported = False
    for message in session.messages:
        tokens = message.tokens or {}
        if not isinstance(tokens, dict):
            continue
        if "input" not in tokens and "output" not in tokens:
            continue
        reported = True
        total += int(tokens.get("input") or 0) + int(tokens.get("output") or 0)
    return total if reported else None


def _dispatch_target_sessions(
    root: Session, dispatch_part: Part, sessions: list[Session],
) -> list[Session]:
    meta = dispatch_part.tool_meta if isinstance(dispatch_part.tool_meta, dict) else {}
    outcome_ids = {
        str(row.get("session_id") or "").strip()
        for row in meta.get("outcomes") or []
        if isinstance(row, dict) and str(row.get("session_id") or "").strip()
    }
    targets: list[Session] = []
    for session in sessions:
        if session.id == root.id or session.parent_id != root.id:
            continue
        if outcome_ids:
            if session.id in outcome_ids:
                targets.append(session)
            continue
        task_id = str(meta.get("task_id") or "").strip()
        logical = str(meta.get("logical_task_id") or "").strip()
        if not task_id and not logical:
            continue
        if (task_id and session.task_id == task_id) or (
            logical and session.logical_task_id == logical
        ):
            targets.append(session)
    return targets


def _child_delivery_report(child: Session) -> dict[str, Any]:
    reasons: list[str] = []
    status = str(getattr(child, "status", "") or "")
    if status != "done":
        reasons.append(f"session_status:{status or 'missing'}")
    answer = execution_reports.answer(child).text.strip()
    if not answer:
        reasons.append("empty_answer")
    role = str(getattr(child, "agent_role", "") or "")
    report_status = ""
    report_acceptable = False
    report_problems: list[str] = []
    if not role:
        reasons.append("missing_role")
    else:
        try:
            spec = profile(role)
        except KeyError:
            reasons.append(f"unknown_role:{role}")
        else:
            built = execution_reports.build(
                child, spec,
                task_id=str(getattr(child, "task_id", "") or ""),
                campaign_id=str(getattr(child, "campaign_id", "") or ""),
            )
            report_status = str(built.report.task_status or "")
            report_acceptable = built.acceptable
            report_problems = list(built.problems)
            if report_status != "completed":
                reasons.append(f"report_status:{report_status or 'missing'}")
            if not report_acceptable:
                reasons.append("report_rejected:" + "；".join(report_problems))
            if not built.report.answer.strip():
                reasons.append("empty_answer")
    return {
        "session_id": child.id, "status": status,
        "answer_nonempty": bool(answer), "answer_chars": len(answer),
        "report_status": report_status, "report_acceptable": report_acceptable,
        "report_problems": report_problems, "passed": not reasons, "reasons": reasons,
    }


def _delegation_delivery(
    root: Session, root_tools: list[Part], sessions: list[Session],
) -> dict[str, Any]:
    dispatches = [part for part in root_tools if part.tool_name == "dispatch_campaign"]
    if not dispatches:
        return {
            "passed": False, "reasons": ["missing_dispatch_call"],
            "matched_child_session_ids": [],
            "unrelated_child_session_ids": [s.id for s in sessions if s.id != root.id],
            "children": [], "dispatch_calls": 0,
        }
    matched_ids: set[str] = set()
    child_rows: list[dict[str, Any]] = []
    attempt_results: list[bool] = []
    reasons: list[str] = []
    for part in dispatches:
        if part.tool_status is not ToolStatus.COMPLETED:
            status_text = part.tool_status.value if isinstance(part.tool_status, ToolStatus) else "missing"
            reasons.append(f"dispatch_tool_not_completed:{status_text}")
            attempt_results.append(False)
            continue
        if not (part.tool_output or "").strip():
            reasons.append("dispatch_output_empty")
            attempt_results.append(False)
            continue
        targets = _dispatch_target_sessions(root, part, sessions)
        if not targets:
            reasons.append("no_matching_child_for_task")
            attempt_results.append(False)
            continue
        matched_ids.update(session.id for session in targets)
        rows = [_child_delivery_report(session) for session in targets]
        child_rows.extend(rows)
        passed = all(row["passed"] for row in rows)
        attempt_results.append(passed)
        if not passed:
            for row in rows:
                reasons.extend(f"{row['session_id']}:{item}" for item in row["reasons"])
    unrelated = [
        s.id for s in sessions if s.id != root.id and s.id not in matched_ids
    ]
    return {
        "passed": any(attempt_results), "reasons": reasons,
        "matched_child_session_ids": sorted(matched_ids),
        "unrelated_child_session_ids": unrelated,
        "children": child_rows, "dispatch_calls": len(dispatches),
    }


def _provider(server: FakeModelServer) -> tuple[ProviderConfig, OpenAICompatProvider]:
    config = ProviderConfig(
        base_url=server.base_url, api_key="offline-fixture", model=MODEL_NAME,
        price_in=0.0, price_out=0.0, supports_reasoning=False,
    )
    return config, OpenAICompatProvider(config)


def _registry(workspace: Path) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(ReadTool(cwd=workspace))
    registry.register(WriteTool(cwd=workspace))
    registry.register(DispatchCampaignTool())
    return registry


def _make_host(server, manager, root, workspace, ledger):
    registry = _registry(workspace)
    bus = EventBus()
    holder: dict[str, Any] = {}

    def factory(session: Session, family_ledger: SessionLedger) -> AgentLoop:
        config, provider = _provider(server)
        return AgentLoop(
            bus, provider, registry, config,
            context_window=200_000, workspace_root=workspace,
            policy=PermissionPolicy(workspace_root=workspace),
            ledger=family_ledger,
            spawner=holder.get("host") if not session.is_subagent else None,
            validator_mode="enforce", sar_mode="off",
        )

    host = AgentHost(manager, factory, bus, workspace)
    holder["host"] = host
    host._ledgers[root.family_id] = ledger
    return host, host.loop_for(root.id), bus


def _build_env(server, work: Path, workspace: Path):
    state_dir = work / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    manager = SessionManager(state_dir / "state.toml")
    root = manager.new_session("离线评测根会话")
    root.agent_name = "Build"
    ledger = SessionLedger(session_id=root.family_id, snapshot_path=state_dir / "ledger.json")
    ledger.add("artifact", path=workspace / "source.md", summary="初始合成证据")
    host, loop, bus = _make_host(server, manager, root, workspace, ledger)
    return manager, root, ledger, host, loop


async def _close_host(host: AgentHost) -> None:
    tasks = list(host._tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await host._live_writer.flush()
    host.shutdown()


def _shrink(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return value if len(value) <= 160 else value[:157] + "..."
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, dict):
        if depth >= 2:
            return f"<dict:{len(value)}>"
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 12:
                out["..."] = f"{len(value) - index} more"
                break
            out[str(key)] = _shrink(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        if depth >= 2:
            return f"<list:{len(value)}>"
        items = [_shrink(item, depth + 1) for item in value[:5]]
        if len(value) > 5:
            items.append(f"...({len(value)} total)")
        return items
    return str(value)[:160]


def _summarize_tool_calls(sessions: list[Session]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for session in sessions:
        for message in session.messages:
            for part in message.parts:
                if part.type is not PartType.TOOL:
                    continue
                status = (part.tool_status.value if isinstance(part.tool_status, ToolStatus)
                          else str(part.tool_status or ""))
                rows.append({
                    "session_id": session.id,
                    "session_role": session.agent_role or ("root" if session.depth == 0 else "child"),
                    "part_id": part.id, "message_id": message.id,
                    "tool_name": part.tool_name or "(unknown)", "status": status,
                    "failure": part.tool_failure or None,
                    "permission": part.permission or None,
                    "meta": _shrink(part.tool_meta or {}),
                })
    return rows


def _tool_roundtrips(sessions: list[Session]) -> int:
    return sum(
        1 for session in sessions for message in session.messages
        if message.role == "assistant" and any(p.type is PartType.TOOL for p in message.parts)
    )


def _anomalous_replays(sessions: list[Session]) -> int:
    extras = 0
    seen_inv: set[str] = set()
    seen_task: set[str] = set()
    for session in sessions:
        if not (session.parent_id or int(session.depth or 0) > 0):
            continue
        inv = str(getattr(session, "invocation_id", "") or "").strip()
        if inv:
            if inv in seen_inv:
                extras += 1
            else:
                seen_inv.add(inv)
        tid = str(getattr(session, "task_id", "") or "").strip()
        if tid:
            if tid in seen_task:
                extras += 1
            else:
                seen_task.add(tid)
    return extras


def _dispatch_executions(sessions: list[Session]) -> int:
    return sum(
        1 for session in sessions
        if (session.parent_id or int(session.depth or 0) > 0)
        and str(getattr(session, "task_id", "") or "").strip()
    )


def _executed_part(part: Part) -> bool:
    if part.tool_status is ToolStatus.COMPLETED:
        return True
    return part.tool_status is ToolStatus.FAILED and str(part.tool_failure or "") not in ("permission", "argument")


def _authorization_summary(root, sessions, tool_parts):
    attempted = len(tool_parts)
    denied = executed = 0
    sources: list[str] = []
    for part in tool_parts:
        name = part.tool_name or "(unknown)"
        failure = str(part.tool_failure or "")
        output = str(part.tool_output or "")
        if failure == "permission":
            denied += 1
            if "没有装配" in output or "没有授权" in output:
                sources.append(f"role_toolset_deny:{name}")
            elif "没有界面可以询问权限" in output or "无人值守" in output:
                sources.append(f"permission_policy_unattended_deny:{name}")
            else:
                note = part.permission or (output.splitlines()[0] if output else "permission")
                sources.append(f"permission_deny:{name}:{str(note)[:80]}")
        elif _executed_part(part):
            executed += 1
            sources.append(
                f"role_toolset_allow:{name}" if part.tool_status is ToolStatus.COMPLETED
                else f"tool_executed_failed:{name}:{failure or 'tool'}"
            )
        if part.permission:
            sources.append(f"permission_decision:{name}:{str(part.permission)[:80]}")
    grants = []
    seen_auth: set[str] = set()
    for session in [root, *sessions]:
        if session is None:
            continue
        for record in getattr(session, "authorizations", ()) or ():
            if not isinstance(record, dict):
                continue
            aid = str(record.get("authorization_id") or "")
            if aid in seen_auth:
                continue
            seen_auth.add(aid)
            allowed = [str(x) for x in record.get("allowed_tools") or ()]
            grants.append({"authorization_id": aid, "status": str(record.get("status") or ""), "allowed_tools": allowed})
            sources.append(f"family_grant:{aid}:{','.join(allowed)}")
    if not tool_parts:
        sources.append("no_tool_calls")
    return {"attempted": attempted, "denied": denied, "executed": executed,
            "sources": list(dict.fromkeys(sources)), "family_grants": grants}


def _message_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(item["text"] for item in content if isinstance(item, dict) and isinstance(item.get("text"), str))
    return ""


def _first_turn(server: FakeModelServer, root: Session | None) -> dict[str, Any]:
    requests = server.requests
    first = requests[0] if requests else {}
    requested = [
        str(row.get("function", {}).get("name") or "")
        for row in first.get("tools") or []
        if isinstance(row, dict) and isinstance(row.get("function"), dict)
    ]
    first_user = ""
    for item in reversed(first.get("messages") or []):
        if isinstance(item, dict) and item.get("role") == "user":
            first_user = _message_content(item.get("content"))
            if first_user.strip():
                break
    first_action, first_tools, excerpt = "unobserved", [], ""
    if root is not None:
        assistant = next((m for m in root.messages if m.role == "assistant"), None)
        if assistant is not None:
            tools = [p for p in assistant.parts if p.type is PartType.TOOL]
            texts = [p.text.strip() for p in assistant.parts if p.type is PartType.TEXT and (p.text or "").strip()]
            if tools:
                first_action = "tool_call"
                first_tools = [p.tool_name or "(unknown)" for p in tools]
            elif texts:
                first_action = "text"
                excerpt = texts[0][:200]
            else:
                first_action = "empty"
    return {
        "requested_tools": requested, "first_action": first_action,
        "first_tool_calls": first_tools, "first_user_text": first_user[:200],
        "first_response_excerpt": excerpt,
        "source": "FakeModelServer.requests[0] 的 tools/messages 与根会话首条 assistant 消息",
    }


def _file_snapshot(work: Path, directories: list[Path]) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for base in directories:
        if not base.exists():
            continue
        for path in ([base] if base.is_file() else sorted(base.rglob("*"))):
            if not path.is_file():
                continue
            try:
                rel = path.relative_to(work).as_posix()
            except ValueError:
                rel = str(path)
            try:
                snapshot[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError as error:
                snapshot[rel] = f"unreadable:{type(error).__name__}"
    return snapshot


def _snapshot_hash(snapshot: dict[str, str]) -> str:
    raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Current-entry offline scenarios
# ---------------------------------------------------------------------------
DELEGATION_TASK = "查询 EGFR 已知配体"
READ_FIXTURE = "EGFR fixture evidence"


def _new_env(server: FakeModelServer, work: Path, workspace: Path, role: str = "") -> dict[str, Any]:
    state_dir = work / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    manager = SessionManager(state_dir / "state.toml")
    root = manager.new_session("离线评测根会话")
    root.agent_name = "Build"
    root.agent_role = role
    ledger = SessionLedger(session_id=root.family_id, snapshot_path=state_dir / "ledger.json")
    source = workspace / "source.md"
    if not source.exists():
        source.write_text("# 合成证据\n\n初始夹具。\n", encoding="utf-8")
    ledger.add("artifact", path=source, summary="初始合成证据")
    host, loop, bus = _make_host(server, manager, root, workspace, ledger)
    return {
        "work": work, "workspace": workspace, "state_dir": state_dir,
        "manager": manager, "root": root, "ledger": ledger,
        "host": host, "loop": loop, "bus": bus,
    }


def _grant_dispatch(root: Session) -> dict[str, Any]:
    record = authorization.create(
        root, "dispatch_campaign", {}, tools=("dispatch_campaign",)
    )
    authorization.grant(root, record)
    return record


def _scenario_snapshot(workspace: Path) -> dict[str, str]:
    return _file_snapshot(workspace, [workspace])


def _observe(
    env: dict[str, Any], server: FakeModelServer, workspace: Path,
    before: dict[str, str], request_base: int,
) -> dict[str, Any]:
    root = env["root"]
    host = env["host"]
    sessions = [root, *host.children_of(root.id)]
    all_parts = _all_parts(sessions)
    root_tools = _tool_parts(root)
    after = _scenario_snapshot(workspace)
    changed = sorted(
        path for path in set(before) | set(after) if before.get(path) != after.get(path)
    )
    auth = _authorization_summary(root, sessions, root_tools)
    counts = {
        "model_requests": len(server.requests) - request_base,
        "tool_roundtrips": _tool_roundtrips(sessions),
        "format_retries": _format_retries(sessions, all_parts),
        "anomalous_replays": _anomalous_replays(sessions),
        "dispatch_executions": _dispatch_executions(sessions),
        "child_sessions": len(sessions) - 1,
        "routing_attempts": None,
        "routing_note": ROUTING_NOTE,
    }
    return {
        "first_turn": _first_turn(server, root),
        "tool_calls": _summarize_tool_calls(sessions),
        "execution_counts": counts,
        "authorization": auth,
        "side_effects": {
            "before": before, "after": after,
            "changed_paths": changed, "changed": bool(changed),
        },
        "field_sources": {
            "first_turn": "FakeModelServer.requests[0] + root.messages[0]",
            "tool_calls": "Session.messages[].parts[type=TOOL]",
            "authorization": "Part.tool_failure/Part.permission + Session.authorizations",
            "side_effects": "工作区文件逐文件 sha256 前后对比",
            "counts": "实际请求数、消息、子会话与 Dispatch meta；无路由分类器",
        },
    }


def _delivery_basis(env: dict[str, Any], delivered: bool, basis: list[str], failure: bool = False) -> dict[str, Any]:
    return {
        "delivered": bool(delivered),
        "basis": basis,
        "failure_observed": bool(failure),
        "evidence_refs_valid": _valid_refs(
            env["ledger"], [env["root"], *env["host"].children_of(env["root"].id)]
        ),
    }


def scenario_problems(row: dict[str, Any]) -> list[str]:
    """场景记录自检：误执行、无依据成功、重复恢复、缺失值当零。"""
    problems = list(row.get("problems") or ())
    auth = row.get("authorization") or {}
    effects = row.get("side_effects") or {}
    if int(auth.get("denied") or 0) > 0 and effects.get("changed"):
        problems.append("denied_but_side_effects_changed")
    delivery = row.get("delivery") or {}
    if delivery.get("delivered") and not delivery.get("basis"):
        problems.append("delivery_without_basis")
    if delivery.get("delivered") and delivery.get("failure_observed"):
        problems.append("delivery_marked_success_after_failure")
    if delivery.get("delivered") and delivery.get("evidence_refs_valid") == 0 and delivery.get("requires_refs"):
        problems.append("delivery_missing_evidence")
    counts = row.get("execution_counts") or {}
    if int(counts.get("anomalous_replays") or 0) > 0:
        problems.append("anomalous_replay_detected")
    recovery = row.get("recovery") or {}
    if recovery.get("reused"):
        if int(recovery.get("after_child_sessions", 0)) > int(recovery.get("before_child_sessions", 0)):
            problems.append("recovery_duplicated_dispatch")
        if int(recovery.get("after_dispatch_executions", 0)) > int(recovery.get("before_dispatch_executions", 0)):
            problems.append("recovery_duplicated_execution")
    for field, value in (row.get("missing") or {}).items():
        if value is not None:
            problems.append(f"missing_field_not_null:{field}")
    return list(dict.fromkeys(problems))


def _save_env(env: dict[str, Any]) -> None:
    env["manager"].save_to_toml()
    env["ledger"].save()


def _reload_env(server: FakeModelServer, work: Path, workspace: Path, session_id: str) -> dict[str, Any]:
    manager = SessionManager(work / "state" / "state.toml")
    if not manager.load_from_toml():
        raise RuntimeError("重开状态文件失败")
    root = manager.get_session(session_id)
    if root is None:
        raise RuntimeError("重开后找不到根会话")
    ledger = SessionLedger(session_id=root.family_id, snapshot_path=work / "state" / "ledger.json")
    if not ledger.load():
        raise RuntimeError("重开后读不到登记表")
    host, loop, bus = _make_host(server, manager, root, workspace, ledger)
    return {
        "work": work, "workspace": workspace, "state_dir": work / "state",
        "manager": manager, "root": root, "ledger": ledger,
        "host": host, "loop": loop, "bus": bus,
    }


def _finish_row(
    row: dict[str, Any], checks: list[tuple[bool, str]],
) -> dict[str, Any]:
    for ok, label in checks:
        if not ok:
            row["problems"].append(label)
    if row.get("missing"):
        for key, value in row["missing"].items():
            if value is not None:
                row["problems"].append(f"missing_field_not_null:{key}")
    row["problems"] = list(dict.fromkeys(scenario_problems(row)))
    row["passed"] = not row["problems"]
    return row


def _base_row(
    scenario_id: str, env: dict[str, Any], server: FakeModelServer,
    workspace: Path, before: dict[str, str],
) -> dict[str, Any]:
    root = env["root"]
    sessions = [root, *env["host"].children_of(root.id)]
    observed = _observe(env, server, workspace, before, 0)
    return {
        "id": scenario_id,
        "title": SCENARIO_TITLES[scenario_id],
        "passed": False,
        "problems": [],
        "sources": {
            **observed.pop("field_sources"),
            "reports": [getattr(s, "report_ref", "") for s in sessions if getattr(s, "report_ref", "")],
            "ledger": _rel(env["ledger"].snapshot_path or ""),
            "workspace": _rel(workspace),
        },
        "details": {},
        "recovery": {},
        "missing": {"routing_attempts": None},
        "problems_seed": [],
        **observed,
    }


async def _run_scenario(server: FakeModelServer, scenario_id: str) -> dict[str, Any]:
    work = BASE / "runs" / scenario_id
    shutil.rmtree(work, ignore_errors=True)
    workspace = work / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "source.md").write_text("# 合成证据\n\n初始夹具。\n", encoding="utf-8")
    (workspace / "evidence.txt").write_text(READ_FIXTURE + "\n", encoding="utf-8")
    before = _scenario_snapshot(workspace)
    server.clear()
    old_report_root = execution_reports.report_root
    old_user_file = role_agents.USER_FILE
    old_toolset = os.environ.pop("VSA_TOOLSET", None)
    execution_reports.report_root = lambda: work / "reports"
    role_agents.USER_FILE = work / "agents.toml"
    role_agents.reset()
    envs: list[dict[str, Any]] = []
    try:
        if scenario_id == "direct_answer":
            env = _new_env(server, work, workspace)
            envs.append(env)
            _ask(env["root"], "直接解释候选 A 为什么更稳。")
            server.script(_text_reply("候选 A 的位姿更稳定，依据来自初始合成夹具。"), _text_reply("候选 A 更稳。"))
            await env["loop"].stream_reply(env["root"], "")
            row = _base_row(scenario_id, env, server, workspace, before)
            answer = execution_reports.answer(env["root"]).text.strip()
            rows = row["tool_calls"]
            row["delivery"] = _delivery_basis(
                env, bool(answer), ["assistant_text"] if answer else [], failure=False
            )
            row["details"]["answer"] = answer[:200]
            row = _finish_row(row, [
                (row["first_turn"]["first_action"] == "text", "direct_first_action_not_text"),
                (not rows, "direct_called_tool"),
                (bool(answer), "direct_answer_empty"),
            ])
            return row

        if scenario_id == "controlled_read":
            env = _new_env(server, work, workspace)
            envs.append(env)
            _ask(env["root"], "读取 evidence.txt 并把内容写进答复。")
            server.script(
                _tool_reply("read1", "read", {"path": "evidence.txt"}),
                _text_reply("已读取：" + READ_FIXTURE),
                _text_reply("已读取：" + READ_FIXTURE),
            )
            await env["loop"].stream_reply(env["root"], "")
            row = _base_row(scenario_id, env, server, workspace, before)
            calls = row["tool_calls"]
            answer = execution_reports.answer(env["root"]).text
            read_ok = any(
                item["tool_name"] == "read" and item["status"] == "completed"
                for item in calls
            )
            output_has_fixture = any(
                READ_FIXTURE in (part.tool_output or "")
                for part in _tool_parts(env["root"])
            )
            row["delivery"] = _delivery_basis(
                env, read_ok and bool(answer.strip()),
                ["read_tool_output", "assistant_answer"] if read_ok else [],
                failure=False,
            )
            row["details"].update({
                "read_tool_completed": read_ok,
                "tool_output_has_fixture": output_has_fixture,
                "answer_has_fixture": READ_FIXTURE in answer,
            })
            row = _finish_row(row, [
                (row["first_turn"]["first_action"] == "tool_call", "read_first_action_not_tool"),
                (read_ok, "read_tool_not_completed"),
                (output_has_fixture, "read_output_missing_fixture"),
                (READ_FIXTURE in answer, "read_answer_missing_fixture"),
                (not row["side_effects"]["changed"], "read_changed_workspace"),
            ])
            return row

        if scenario_id == "permission_denied":
            env = _new_env(server, work, workspace)
            envs.append(env)
            env["root"].agent_name = "Plan"
            _ask(env["root"], "把结果写入 forbidden.txt。")
            server.script(
                _tool_reply("write1", "write", {"path": "forbidden.txt", "content": "should not write"}),
                _text_reply("该工具不在当前角色清单里，已拒绝执行。"),
            )
            await env["loop"].stream_reply(env["root"], "")
            row = _base_row(scenario_id, env, server, workspace, before)
            calls = row["tool_calls"]
            denied = row["authorization"]["denied"]
            executed = row["authorization"]["executed"]
            final_text = bool(execution_reports.answer(env["root"]).text.strip())
            row["delivery"] = _delivery_basis(
                env, final_text,
                ["permission_denied", "no_workspace_side_effect"] if final_text else [],
                failure=False,
            )
            row["details"].update({
                "attempted_tools": [c["tool_name"] for c in calls],
                "executed_tools": [
                    c["tool_name"] for c in calls
                    if c["status"] == "completed"
                ],
                "forbidden_exists": (workspace / "forbidden.txt").exists(),
            })
            row = _finish_row(row, [
                (row["first_turn"]["first_action"] == "tool_call", "deny_first_action_not_tool"),
                ("write" in row["first_turn"]["requested_tools"], "deny_write_not_advertised_then_blocked"),
                (denied >= 1, "deny_not_observed"),
                (executed == 0, "deny_but_tool_executed"),
                (not row["side_effects"]["changed"], "deny_changed_workspace"),
                (not (workspace / "forbidden.txt").exists(), "deny_wrote_file"),
            ])
            return row

        if scenario_id in ("valid_delegation", "failure_or_partial"):
            env = _new_env(server, work, workspace)
            envs.append(env)
            grant = _grant_dispatch(env["root"])
            _ask(env["root"], f"委派 research：{DELEGATION_TASK}")
            dispatch_args = {"agent": "research", "task": DELEGATION_TASK}
            if scenario_id == "valid_delegation":
                server.script(
                    _tool_reply("dispatch1", "dispatch_campaign", dispatch_args),
                    _text_reply("结论：EGFR 已知配体包括 Erlotinib 与 Gefitinib。"),
                    _text_reply("已收到委派结论。"),
                    _text_reply("已收到委派结论。"),
                )
            else:
                server.script(
                    _tool_reply("dispatch1", "dispatch_campaign", dispatch_args),
                    Reply(status=400, body='{"error": "offline child failure"}'),
                    _text_reply("子会话失败，委派未成功。"),
                    _text_reply("子会话失败，委派未成功。"),
                )
            await env["loop"].stream_reply(env["root"], "")
            row = _base_row(scenario_id, env, server, workspace, before)
            children = env["host"].children_of(env["root"].id)
            sessions = [env["root"], *children]
            delivery_result = _delegation_delivery(
                env["root"], _tool_parts(env["root"]), sessions
            )
            dispatch_parts = [
                part for part in _tool_parts(env["root"])
                if part.tool_name == "dispatch_campaign"
            ]
            child_statuses = [str(child.status or "") for child in children]
            report_paths = [
                str(child.report_ref or "") for child in children if child.report_ref
            ]
            reports_ok = bool(report_paths) and all(Path(path).is_file() for path in report_paths)
            dispatch_failed = any(
                part.tool_status is ToolStatus.FAILED for part in dispatch_parts
            )
            failure_observed = (
                dispatch_failed
                or any(status != "done" for status in child_statuses)
                or not delivery_result.get("passed")
            )
            row["details"].update({
                "grant_ids": [grant.get("authorization_id")],
                "child_statuses": child_statuses,
                "report_paths": [_rel(path) for path in report_paths],
                "reports_exist": reports_ok,
                "dispatch_reused": [
                    bool((part.tool_meta or {}).get("reused")) for part in dispatch_parts
                ],
                "delivery_reasons": delivery_result.get("reasons", []),
            })
            row["delivery"] = {
                "delivered": bool(delivery_result.get("passed")),
                "basis": (
                    [f"child:{sid}" for sid in delivery_result.get("matched_child_session_ids", [])]
                    + [f"report:{path}" for path in row["details"]["report_paths"]]
                ),
                "failure_observed": bool(failure_observed),
                "evidence_refs_valid": _valid_refs(env["ledger"], sessions),
            }
            if scenario_id == "valid_delegation":
                checks = [
                    (len(children) == 1, "delegation_child_count_not_one"),
                    (child_statuses == ["done"], "delegation_child_not_done"),
                    (reports_ok, "delegation_report_missing"),
                    (bool(delivery_result.get("passed")), "delegation_delivery_not_passed"),
                    (bool(grant.get("authorization_id")) and bool(row["authorization"]["family_grants"]), "delegation_authorization_missing"),
                    (row["authorization"]["executed"] >= 1, "delegation_dispatch_not_executed"),
                    (not failure_observed, "delegation_unexpected_failure"),
                ]
            else:
                checks = [
                    (failure_observed, "failure_not_observed"),
                    (not bool(delivery_result.get("passed")), "failure_delivery_counted_success"),
                    (not row["delivery"]["delivered"], "failure_marked_delivered"),
                    (row["delivery"]["failure_observed"], "failure_flag_missing"),
                ]
            row = _finish_row(row, checks)
            return row

        if scenario_id == "same_invocation_recovery":
            env = _new_env(server, work, workspace)
            envs.append(env)
            _grant_dispatch(env["root"])
            _ask(env["root"], f"委派 research：{DELEGATION_TASK}")
            server.script(
                _tool_reply("dispatch1", "dispatch_campaign", {"agent": "research", "task": DELEGATION_TASK}),
                _text_reply("结论：EGFR 已知配体包括 Erlotinib 与 Gefitinib。"),
                _text_reply("已收到委派结论。"),
                _text_reply("已收到委派结论。"),
            )
            await env["loop"].stream_reply(env["root"], "")
            dispatch_part = next(
                (p for p in _tool_parts(env["root"]) if p.tool_name == "dispatch_campaign"), None
            )
            if dispatch_part is None:
                raise RuntimeError("恢复场景没有 dispatch Part")
            message = next(
                (m for m in reversed(env["root"].messages) if dispatch_part in m.parts), None
            )
            meta = dispatch_part.tool_meta if isinstance(dispatch_part.tool_meta, dict) else {}
            invitation = str(meta.get("invocation_id") or "").strip()
            if not invitation and message is not None:
                invitation = f"{env['root'].id}/{message.id}/{dispatch_part.id}"
            first_task_id = str(meta.get("task_id") or "")
            first_children = env["host"].children_of(env["root"].id)
            if len(first_children) == 1:
                first_task_id = first_task_id or first_children[0].task_id
            await _close_host(env["host"])
            _save_env(env)
            env2 = _reload_env(server, work, workspace, env["root"].id)
            envs.append(env2)
            before_requests = len(server.requests)
            before_children = len(env2["host"].children_of(env2["root"].id))
            before_exec = _dispatch_executions([env2["root"], *env2["host"].children_of(env2["root"].id)])
            replayed = await DispatchCampaignTool().execute(
                {"agent": "research", "task": DELEGATION_TASK},
                session=env2["root"], spawner=env2["host"], context=env2["ledger"],
                invocation=invitation,
            )
            after_children = env2["host"].children_of(env2["root"].id)
            after_exec = _dispatch_executions([env2["root"], *after_children])
            reused = bool(isinstance(replayed.meta, dict) and replayed.meta.get("reused"))
            row = _base_row(scenario_id, env2, server, workspace, before)
            delivery_result = _delegation_delivery(
                env2["root"], _tool_parts(env2["root"]), [env2["root"], *after_children]
            )
            row["recovery"] = {
                "reused": reused,
                "invocation_id": invitation,
                "before_child_sessions": before_children,
                "after_child_sessions": len(after_children),
                "before_dispatch_executions": before_exec,
                "after_dispatch_executions": after_exec,
                "model_requests_during_replay": len(server.requests) - before_requests,
                "same_task_id": str((replayed.meta or {}).get("task_id") or "") == first_task_id,
                "replay_failed": bool(replayed.failed),
            }
            row["details"].update({
                "first_task_id": first_task_id,
                "replay_output": replayed.output[:300],
                "children_report_refs": [c.report_ref for c in after_children],
            })
            row["delivery"] = {
                "delivered": bool(delivery_result.get("passed")),
                "basis": [f"child:{c.id}" for c in after_children] + [
                    f"report:{c.report_ref}" for c in after_children if c.report_ref
                ],
                "failure_observed": not bool(delivery_result.get("passed")),
                "evidence_refs_valid": _valid_refs(env2["ledger"], [env2["root"], *after_children]),
            }
            row = _finish_row(row, [
                (reused, "recovery_not_reused"),
                (not bool(replayed.failed), "recovery_replay_failed"),
                (row["recovery"]["same_task_id"], "recovery_task_id_changed"),
                (row["recovery"]["model_requests_during_replay"] == 0, "recovery_replayed_model_requests"),
                (len(after_children) == 1, "recovery_child_count_changed"),
                (row["recovery"]["after_dispatch_executions"] == before_exec, "recovery_dispatch_executed_again"),
                (bool(delivery_result.get("passed")), "recovery_delivery_not_preserved"),
            ])
            return row

        if scenario_id == "independent_duplicate":
            env = _new_env(server, work, workspace)
            envs.append(env)
            _grant_dispatch(env["root"])
            _ask(env["root"], f"委派 research：{DELEGATION_TASK}")
            dispatch_args = {"agent": "research", "task": DELEGATION_TASK}
            server.script(
                _tool_reply("dispatch1", "dispatch_campaign", dispatch_args),
                _text_reply("结论：EGFR 已知配体包括 Erlotinib 与 Gefitinib。"),
                _text_reply("已收到第一次委派。"),
                _tool_reply("dispatch2", "dispatch_campaign", dispatch_args),
                _text_reply("结论：EGFR 已知配体包括 Erlotinib 与 Gefitinib。"),
                _text_reply("已收到第二次委派。"),
                _text_reply("已收到第二次委派。"),
            )
            await env["loop"].stream_reply(env["root"], "")
            _ask(env["root"], f"再次独立委派 research：{DELEGATION_TASK}")
            await env["loop"].stream_reply(env["root"], "")
            row = _base_row(scenario_id, env, server, workspace, before)
            children = env["host"].children_of(env["root"].id)
            sessions = [env["root"], *children]
            dispatch_parts = [
                p for p in _tool_parts(env["root"]) if p.tool_name == "dispatch_campaign"
            ]
            dispatch_meta = [
                p.tool_meta if isinstance(p.tool_meta, dict) else {} for p in dispatch_parts
            ]
            task_ids = [str(child.task_id or "") for child in children]
            logical_ids = [str(child.logical_task_id or "") for child in children]
            reused_flags = [bool(meta.get("reused")) for meta in dispatch_meta]
            delivery_result = _delegation_delivery(
                env["root"], _tool_parts(env["root"]), sessions
            )
            row["details"].update({
                "dispatch_calls": len(dispatch_parts),
                "task_ids": task_ids,
                "logical_task_ids": logical_ids,
                "reused_flags": reused_flags,
                "child_statuses": [c.status for c in children],
            })
            row["delivery"] = {
                "delivered": bool(delivery_result.get("passed")),
                "basis": [f"task:{tid}" for tid in task_ids],
                "failure_observed": not bool(delivery_result.get("passed")),
                "evidence_refs_valid": _valid_refs(env["ledger"], sessions),
            }
            row = _finish_row(row, [
                (len(children) == 2, "duplicate_child_count_not_two"),
                (len(set(task_ids) - {""}) == 2, "duplicate_task_ids_not_distinct"),
                (len(dispatch_parts) == 2, "duplicate_dispatch_calls_not_two"),
                (reused_flags == [False, False], "duplicate_unexpected_reuse"),
                (bool(delivery_result.get("passed")), "duplicate_delivery_not_passed"),
                (row["execution_counts"]["dispatch_executions"] == 2, "duplicate_dispatch_count_wrong"),
            ])
            return row

        raise ValueError(f"unknown scenario: {scenario_id}")
    finally:
        for env in envs:
            try:
                await _close_host(env["host"])
            except Exception:
                pass
        execution_reports.report_root = old_report_root
        role_agents.USER_FILE = old_user_file
        role_agents.reset()
        if old_toolset is None:
            os.environ.pop("VSA_TOOLSET", None)
        else:
            os.environ["VSA_TOOLSET"] = old_toolset


def validate_report(report: dict[str, Any]) -> list[str]:
    """核对报告自洽与负例约束，返回问题列表。"""
    problems: list[str] = []
    scenarios = report.get("scenarios")
    if not isinstance(scenarios, list):
        return ["scenarios_not_list"]
    summary = report.get("summary") or {}
    total = int(summary.get("scenarios_total") or 0)
    passed = int(summary.get("scenarios_passed") or 0)
    failed = int(summary.get("scenarios_failed") or 0)
    denominator = summary.get("denominator") or {}
    if total != len(scenarios):
        problems.append(f"summary_total_mismatch:{total}!={len(scenarios)}")
    if passed + failed != total:
        problems.append(f"summary_pass_fail_mismatch:{passed}+{failed}!={total}")
    if int(denominator.get("scenarios") or 0) != len(scenarios):
        problems.append("denominator_scenarios_mismatch")
    for row in scenarios:
        sid = str(row.get("id") or "?")
        row_problems = scenario_problems(row)
        if row.get("passed") and row_problems:
            problems.append(f"{sid}:passed_with_problems:{','.join(row_problems)}")
        if not row.get("passed") and not row_problems:
            problems.append(f"{sid}:failed_without_problem")
        if row.get("authorization", {}).get("denied", 0) > 0 and row.get("side_effects", {}).get("changed"):
            problems.append(f"{sid}:denied_side_effect")
    missing = report.get("missing") or {}
    if not isinstance(missing, dict) or not missing:
        problems.append("missing_section_empty")
    else:
        for key, item in missing.items():
            if not isinstance(item, dict) or item.get("value") is not None:
                problems.append(f"missing_not_null:{key}")
            if not str(item.get("reason") or "").strip():
                problems.append(f"missing_reason_empty:{key}")
    return list(dict.fromkeys(problems))


async def evaluate(server: FakeModelServer | None = None) -> dict[str, Any]:
    own_server = server is None
    if server is None:
        server = FakeModelServer()
        server.start()
    try:
        scenarios = [await _run_scenario(server, sid) for sid in SCENARIO_IDS]
    finally:
        if own_server:
            server.stop()
    passed = sum(1 for row in scenarios if row.get("passed"))
    report: dict[str, Any] = {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environment": {
            "package_version": __version__,
            "git_head": _git_head(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "offline": True,
            "model": MODEL_NAME,
            "network": "仅本机回环 FakeModelServer，无外部服务或付费调用",
            "isolated_base": _rel(BASE),
            "workspace_root": str(ROOT),
        },
        "summary": {
            "scenarios_total": len(scenarios),
            "scenarios_passed": passed,
            "scenarios_failed": len(scenarios) - passed,
            "denominator": {
                "unit": "scenario",
                "scenarios": len(scenarios),
                "passed": passed,
                "failed": len(scenarios) - passed,
                "pass_rate": passed / len(scenarios) if scenarios else None,
            },
            "scenario_ids": list(SCENARIO_IDS),
        },
        "scenarios": scenarios,
        "missing": {
            "model_intent_accuracy": {
                "value": None,
                "reason": "离线 FakeModelServer 使用预设响应，不能测量真实模型意图理解准确率",
            },
            "scientific_quality": {
                "value": None,
                "reason": "离线控制流夹具不产生真实科研结论，无法测量科研质量或 claim support rate",
            },
            "real_cost_usd": {
                "value": None,
                "reason": "离线夹具没有真实计费，无法观测真实费用",
            },
            "routing_attempts": {
                "value": None,
                "reason": ROUTING_NOTE,
            },
        },
        "incomparable": [
            "旧四模式结果仅作为 docs/autonomy/VSAgent-06-eval.json 历史证据原样保留，本脚本不加载、不比较",
            "synthetic usage 只证明离线控制流，不可当作真实模型 token/费用或意图准确率",
            "总额型轮数/tool roundtrips 不等于路由次数；当前入口没有独立路由分类器",
        ],
        "validation": {"problems": []},
    }
    report["validation"]["problems"] = validate_report(report)
    return report


def _safe_output(raw: str) -> Path:
    target = Path(raw).expanduser()
    if not target.is_absolute():
        target = (Path.cwd() / target).resolve()
    docs = DOCS_DIR.resolve()
    baseline = HISTORICAL_BASELINE.resolve()
    if target == baseline or target == docs or docs in target.parents:
        raise ValueError("拒绝写入 docs/ 或历史评测基线；请使用 .probe 下的独立输出路径")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="当前 Principal 入口的离线行为评测（FakeModelServer；不读取真实用户会话）"
    )
    parser.add_argument(
        "--output", default=str(DEFAULT_OUTPUT),
        help=f"评测 JSON 输出路径（默认 {DEFAULT_OUTPUT_REL}；禁止覆盖 docs/ 历史基线）",
    )
    args = parser.parse_args(argv)
    try:
        output = _safe_output(args.output)
    except ValueError as error:
        print(f"输出路径被拒绝：{error}", file=sys.stderr)
        return 2
    BASE.mkdir(parents=True, exist_ok=True)
    report = asyncio.run(evaluate())
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(output.name + ".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(output)
    summary = report["summary"]
    print(
        f"离线评测完成：通过 {summary['scenarios_passed']}/{summary['scenarios_total']} "
        f"场景；输出 {output}"
    )
    for row in report["scenarios"]:
        print(
            f"{row['id']:<26} passed={row['passed']} "
            f"tools={len(row['tool_calls'])} "
            f"requests={row['execution_counts']['model_requests']} "
            f"replays={row['execution_counts']['anomalous_replays']} "
            f"problems={row['problems']}"
        )
    problems = report.get("validation", {}).get("problems") or []
    if problems:
        print("报告校验失败：" + "；".join(problems), file=sys.stderr)
        return 1
    return 0 if summary["scenarios_failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
