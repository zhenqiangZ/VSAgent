from __future__ import annotations

import json
import time
from pathlib import Path

from vsagent.core.models import PartType, ToolStatus
from vsagent.core.agent.planning.context import LAYER_ORDER

LAYERS = tuple(layer.value for layer in LAYER_ORDER)
"""上下文分层的名字，顺序与装配顺序一致。直接取枚举，避免这里另抄一份名单。"""

STEP_LIMIT = 20
"""一个主题最多走多少步。超过这个数就是走到了主题步数上限。"""

REPORT_SCHEMA_VERSION = "rt5-session-report/1.0"
"""会话分析报告的数据版本；与 facts 的来源版本分开记录。"""

REPORT_EVENTS = frozenset({"message.add", "turn.done", "agent.status", "context.metrics"})
"""分析要用的四类事件。

trace 是全集，一份长会话有十几万条；分析只关心这四类，整份留在内存里
没有用处。网页端按需取一次分析，内存占用要按会话大小算，所以这里先筛。
"""


def read_trace(path: Path, session_id: str) -> list[dict]:
    """读一份会话记录，只留分析要用的四类事件。

    文件名是根会话的编号，但一份记录由根会话与它派出的子会话共同写入，
    每条事件的 `payload.session_id` 标明是谁写的。多角色执行之后，
    「文件按会话分」这个假设不成立：以前按根会话编号过滤，会把子会话的
    步数、工具与失败整段丢掉，报告只算到父会话那一小部分。

    所以这里不再按编号丢事件。`session_id` 仍保留在签名里，由调用方保证
    读到的是这一场的那份文件；返回的每条事件都带自己的归属，交给
    `build` 分组统计。
    """
    events: list[dict] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if str(event.get("event") or "") not in REPORT_EVENTS:
                continue
            events.append(event)
    return events


def turn_windows(session, trace: list[dict]) -> tuple[list[dict], list[tuple[float, str]]]:
    """按用户消息切轮，时间取自 trace；trace 缺条目时退回消息自带的时间戳。

    trace 里混着子会话的事件。切轮与状态只看本会话写的那几条：子会话的
    `message.add` / `turn.done` 会让父会话的窗口错位，`agent.status`
    也会把子会话的「完成」算成父会话这一轮的终态。
    """
    added_at: dict[str, float] = {}
    done_at: dict[str, float] = {}
    last_at: dict[str, float] = {}
    status_at: list[tuple[float, str]] = []
    for event in trace:
        payload = event.get("payload") or {}
        owner = payload.get("session_id")
        if owner and owner != session.id:
            continue
        message_id = payload.get("message_id")
        at = event.get("at")
        if at is None:
            continue
        if event.get("event") == "agent.status":
            status_at.append((at, payload.get("status", "")))
        if not message_id:
            continue
        if event.get("event") == "message.add":
            added_at[message_id] = at
        elif event.get("event") == "turn.done":
            done_at[message_id] = at
        last_at[message_id] = max(last_at.get(message_id, 0.0), at)

    windows = []
    for index, message in enumerate(session.messages):
        if message.role != "user":
            continue
        reply = None
        if index + 1 < len(session.messages) and session.messages[index + 1].role == "assistant":
            reply = session.messages[index + 1]
        start = added_at.get(message.id) or message.created_at
        end = None
        if reply is not None:
            end = done_at.get(reply.id) or last_at.get(reply.id)
        if end is None:
            later = next((m for m in session.messages[index + 1:] if m.role == "user"), None)
            if later is not None:
                # 没有 trace 时 `added_at` 是空的，退回下一条用户消息自带的时间。
                end = added_at.get(later.id) or later.created_at
            elif trace:
                end = trace[-1]["at"]
            else:
                end = start
        windows.append(
            {
                "index": len(windows) + 1,
                "user": message,
                "reply": reply,
                "start": start,
                "end": max(end, start),
                # 这一轮有没有收到 turn.done。它是「这一轮确实结束了」的
                # 直接证据；`agent.status` 只是状态栏的最后一个值，campaign
                # 关闭时不一定补发到父会话。
                "done": reply is not None and reply.id in done_at,
            }
        )
    return windows, status_at


def tool_row(part) -> dict:
    failed = part.tool_status == ToolStatus.FAILED
    output = (part.tool_output or "").strip()
    if failed:
        # bash 的失败常常是「退出码非零但正文有用」，真正的原因在最后几行；
        # 其它工具把说明写在开头。
        if part.tool_name == "bash":
            lines = [line for line in output.splitlines() if line.strip()]
            excerpt = lines[-1] if lines else ""
        else:
            excerpt = output
    else:
        excerpt = ""
    return {
        "name": part.tool_name or "?",
        "status": part.tool_status.value if part.tool_status else "",
        "chars": len(part.tool_output or ""),
        "keys": list((part.tool_input or {}).keys()),
        "permission": part.permission or "",
        "error": excerpt[:300],
    }


def step_rows(reply, metrics: list[dict], end_at: float) -> list[dict]:
    rows: list[dict] = []
    current = None
    for part in reply.parts:
        if part.type == PartType.STEP_START:
            current = {
                "no": len(rows) + 1,
                "label": part.text or "",
                "tools": [],
                "reasoning": 0,
                "text": 0,
                "finish": "",
            }
            rows.append(current)
        elif current is not None:
            if part.type == PartType.TOOL:
                current["tools"].append(part.tool_name or "?")
            elif part.type == PartType.REASONING:
                current["reasoning"] += len(part.text or "")
            elif part.type == PartType.TEXT:
                current["text"] += len(part.text or "")
            elif part.type == PartType.STEP_FINISH:
                current["finish"] = part.text or ""
    for index, row in enumerate(rows):
        metric = metrics[index] if index < len(metrics) else None
        row["metric"] = metric
        if metric is not None:
            nxt = metrics[index + 1]["at"] if index + 1 < len(metrics) else end_at
            row["seconds"] = round(max(nxt - metric["at"], 0.0), 1)
        else:
            row["seconds"] = None
    return rows


def metric_row(payload: dict) -> dict:
    usage = payload.get("usage") or {}
    layers = {
        name: max(int(usage.get(name, 0) or 0), 0) for name in LAYERS
    }
    return {
        "at": payload.get("_at", 0.0),
        "step": payload.get("step", 0),
        "input": payload.get("input", 0),
        "cached": payload.get("cached", 0),
        "uncached": max(payload.get("input", 0) - payload.get("cached", 0), 0),
        "output": payload.get("output", 0),
        "hit": payload.get("cache_hit", 0.0),
        "total": payload.get("total", 0),
        "window": payload.get("window_used", 0.0),
        "degraded": payload.get("degraded") or [],
        "events": payload.get("events", 0),
        "evidence": payload.get("evidence_entries", 0),
        "usage": layers,
    }


def session_row(session) -> dict:
    """一条子会话的汇总：步、工具、失败、正文与用量。

    读的是子会话自己的消息，不读父会话 trace：子会话的步与工具调用都在
    它自己的 `Session.messages` 里，父会话只拿得到一份短报告。按消息里的
    `STEP_START` 与 `TOOL` 计数，与父会话轮次用的是同一套口径。
    """
    steps = 0
    tools = 0
    failed = 0
    denied = 0
    failed_tools: list[str] = []
    reasoning = 0
    text_chars = 0
    for message in session.messages:
        for part in message.parts:
            if part.type is PartType.STEP_START:
                steps += 1
            elif part.type is PartType.TOOL:
                tools += 1
                if part.tool_status is ToolStatus.FAILED:
                    if str(getattr(part, "tool_failure", "") or "") == "permission":
                        denied += 1
                        continue
                    failed += 1
                    if part.tool_name and len(failed_tools) < 8:
                        failed_tools.append(part.tool_name)
            elif part.type is PartType.REASONING:
                reasoning += len(part.text or "")
            elif part.type is PartType.TEXT:
                text_chars += len(part.text or "")
    start = session.spawned_at or session.created_at
    end = session.updated_at or start
    return {
        "id": session.id,
        "title": session.title,
        "role": session.agent_role,
        "status": session.status,
        "depth": session.depth,
        "parent_id": session.parent_id,
        "topics": len(session.events),
        "messages": len(session.messages),
        "steps": steps,
        "tools": tools,
        "failed": failed,
        "denied": denied,
        "failed_tools": failed_tools,
        "reasoning_chars": reasoning,
        "text_chars": text_chars,
        "seconds": round(max(end - start, 0.0), 1),
        "tokens": {
            "input": session.total_uncached() + session.total_cached(),
            "cached": session.total_cached(),
            "uncached": session.total_uncached(),
            "output": session.total_output(),
        },
        "cost": round(session.total_cost(), 6),
    }


def validate_report_data(data: dict) -> dict:
    """核对报告里的汇总数与明细一致（程序可验证部分，不替代人工复核）。"""
    session = data.get("session") or {}
    turns = data.get("turns") or []
    children = data.get("children") or []
    issues: list[dict] = []
    checked = 0

    def add(code: str, message: str) -> None:
        issues.append({"code": code, "message": message})

    def child_sum(key: str) -> int:
        return sum(int(child.get(key) or 0) for child in children)

    def turn_sum(key: str) -> int:
        return sum(int(turn.get(key) or 0) for turn in turns)

    checked += 1
    if int(session.get("messages") or 0) != int(session.get("root_messages") or 0) + child_sum("messages"):
        add(
            "messages_total_mismatch",
            f"会话消息数 {session.get('messages')} != 根会话 {session.get('root_messages')} + 子会话",
        )
    checked += 1
    if int(session.get("turns") or 0) != len(turns):
        add("turns_total_mismatch", f"会话轮数 {session.get('turns')} != 明细 {len(turns)}")
    checked += 1
    if int(session.get("topics") or 0) != len(data.get("events") or []) + child_sum("topics"):
        add("topics_total_mismatch", f"会话主题数 {session.get('topics')} 与事件/子会话不一致")
    checked += 1
    expected_steps = sum(len(turn.get("steps") or []) for turn in turns) + child_sum("steps")
    if int(session.get("steps") or 0) != expected_steps:
        add("steps_total_mismatch", f"会话步数 {session.get('steps')} != 明细合计 {expected_steps}")
    checked += 1
    expected_tools = sum(len(turn.get("tools") or []) for turn in turns) + child_sum("tools")
    if int(session.get("tools") or 0) != expected_tools:
        add("tools_total_mismatch", f"会话工具数 {session.get('tools')} != 明细合计 {expected_tools}")
    checked += 1
    expected_failed = sum(int(turn.get("failed") or 0) for turn in turns) + child_sum("failed")
    if int(session.get("failed") or 0) != expected_failed:
        add("failed_total_mismatch", f"失败工具数 {session.get('failed')} != 明细合计 {expected_failed}")
    tokens = session.get("tokens") or {}
    for key in ("input", "cached", "uncached", "output"):
        checked += 1
        expected = sum(
            int((turn.get("tokens") or {}).get(key) or 0) for turn in turns
        ) + sum(
            int((child.get("tokens") or {}).get(key) or 0) for child in children
        )
        if int(tokens.get(key) or 0) != expected:
            add(
                f"tokens_{key}_mismatch",
                f"token.{key} 合计 {tokens.get(key)} != 明细合计 {expected}",
            )
    checked += 1
    expected_cost = sum(float(turn.get("cost") or 0.0) for turn in turns) + sum(
        float(child.get("cost") or 0.0) for child in children
    )
    if round(abs(expected_cost - float(session.get("cost") or 0.0)), 6) > 1e-6:
        add("cost_total_mismatch", f"会话成本 {session.get('cost')} != 明细合计 {expected_cost}")
    for index, turn in enumerate(turns):
        checked += 1
        failed_tools = sum(
            1 for tool in (turn.get("tools") or []) if tool.get("status") == "failed"
        )
        if int(turn.get("failed") or 0) != failed_tools:
            add(
                "turn_failed_mismatch",
                f"第 {turn.get('index', index + 1)} 轮失败数 {turn.get('failed')} != 工具明细 {failed_tools}",
            )
        for key in ("input", "cached", "uncached", "output"):
            if int((turn.get("tokens") or {}).get(key) or 0) < 0:
                add(
                    "negative_tokens",
                    f"第 {turn.get('index', index + 1)} 轮 token.{key} 为负",
                )
    return {
        "schema": "passed" if all(issue["code"] not in {
            "messages_total_mismatch", "turns_total_mismatch", "topics_total_mismatch",
            "steps_total_mismatch", "tools_total_mismatch", "failed_total_mismatch",
            "tokens_input_mismatch", "tokens_cached_mismatch", "tokens_uncached_mismatch",
            "tokens_output_mismatch", "cost_total_mismatch",
        } for issue in issues) else "failed",
        "consistency": "passed" if not issues else "failed",
        "missing_values": 0,
        "checked": checked,
        "issues": issues,
    }


def build(session, trace: list[dict], *, text_limit: int = 0, children: list | None = None) -> dict:
    """把一个会话汇成分析数据。

    `text_limit` 大于 0 时截断用户原话与助手正文。网页端只要一段引子，
    整份正文动辄几十万字；静态报告要原文，所以默认不截。

    `hasTrace` 说明这份数据里有没有逐步读数。没有 trace 时 token 只取
    消息自带的数，缓存命中与分层占用是空的，页面上要说明这一点。

    `children` 是这个根会话派出的子会话。它们与根会话共写一份 trace，
    报告要把两边的步、工具与用量合起来算，单看根会话会少一大半。
    """
    from vsagent.core.agent.execution.loop import CLOSING_REFUSAL_PREFIXES

    windows, status_at = turn_windows(session, trace)
    child_rows = [session_row(child) for child in (children or [])]

    metrics_all = []
    for event in trace:
        if event.get("event") != "context.metrics":
            continue
        payload = dict(event.get("payload") or {})
        owner = payload.get("session_id")
        if owner and owner != session.id:
            # 子会话的装配读数属于子会话，混进父会话的轮次会让步数对不上。
            continue
        payload["_at"] = event.get("at", 0.0)
        metrics_all.append(payload)

    turns = []
    for window in windows:
        user = window["user"]
        reply = window["reply"]
        start, end = window["start"], window["end"]
        metrics = [
            metric_row(p)
            for p in metrics_all
            if start - 0.5 <= p["_at"] <= end + 0.5
        ]
        tools = [tool_row(p) for p in (reply.parts if reply else []) if p.type == PartType.TOOL]
        reasoning = sum(
            len(p.text or "") for p in (reply.parts if reply else []) if p.type == PartType.REASONING
        )
        text_chars = sum(
            len(p.text or "") for p in (reply.parts if reply else []) if p.type is PartType.TEXT
        )
        tokens = dict(reply.tokens) if reply is not None and reply.tokens else {}
        if not tokens:
            tokens = {
                "input": sum(m["input"] for m in metrics),
                "cached": sum(m["cached"] for m in metrics),
                "uncached": sum(m["uncached"] for m in metrics),
                "output": sum(m["output"] for m in metrics),
            }
        cached = int(tokens.get("cached", 0))
        total_in = int(tokens.get("input", 0))
        # agent.status 的 done / failed 写在 turn.done 之后，窗口要往后放一点才收得到
        statuses = [status for at, status in status_at if start <= at <= end + 2.0]
        answer = ""
        if reply is not None:
            answer = "".join(p.text or "" for p in reply.parts if p.type is PartType.TEXT)
        user_text = "".join(p.text or "" for p in user.parts if p.type == PartType.TEXT)
        if text_limit:
            user_text = user_text[:text_limit]
            answer = answer[:text_limit]
        # 没有助手回复的用户消息不是一轮：把它算到下一个用户消息为止，
        # 会把两次输入之间的空闲（可能隔夜）记成这一轮的耗时。
        seconds = round(end - start, 1) if reply is not None else 0.0
        turns.append(
            {
                "index": window["index"],
                "user_text": user_text,
                "answer_text": answer,
                "started_at": start,
                "ended_at": end,
                "seconds": seconds,
                "has_reply": reply is not None,
                # 终态先看 turn.done：它是这一轮真的写完的直接证据。
                # 没有时才退回窗口内最后一个 agent.status。campaign 关闭
                # 只发 campaign.done，父会话可能停在 running 上不再更新。
                "status": (
                    "done" if window["done"] else (statuses[-1] if statuses else "done")
                ) if reply is not None else "no-reply",
                "steps": step_rows(reply, metrics, end) if reply is not None else [],
                "tools": tools,
                "failed": sum(1 for t in tools if t["status"] == "failed"),
                "reasoning_chars": reasoning,
                "text_chars": text_chars,
                "tokens": {
                    "input": total_in,
                    "cached": cached,
                    "uncached": max(int(tokens.get("uncached", total_in - cached)), 0),
                    "output": int(tokens.get("output", 0)),
                },
                "cost": float(reply.cost) if reply is not None else 0.0,
                "metrics": metrics,
                "cache_hit": round(
                    sum(m["hit"] for m in metrics) / len(metrics), 3
                ) if metrics else 0.0,
            }
        )

    events = []
    for event in session.events:
        events.append(
            {
                "id": event.id,
                "topic_index": event.topic_index,
                "title": event.title,
                "summary": event.summary,
                "status": event.status,
                "steps": len(event.steps),
                "step_start": event.step_start,
                "step_end": event.step_end,
                "degraded": event.degraded,
                "exit_reason": event.exit_reason,
                "answer_id": event.answer_id,
                "artifacts": event.artifacts,
                "issues": event.issues,
                "actions": event.actions,
                "created_at": event.created_at,
            }
        )

    total_tokens = {
        "input": sum(t["tokens"]["input"] for t in turns)
        + sum(c["tokens"]["input"] for c in child_rows),
        "cached": sum(t["tokens"]["cached"] for t in turns)
        + sum(c["tokens"]["cached"] for c in child_rows),
        "uncached": sum(t["tokens"]["uncached"] for t in turns)
        + sum(c["tokens"]["uncached"] for c in child_rows),
        "output": sum(t["tokens"]["output"] for t in turns)
        + sum(c["tokens"]["output"] for c in child_rows),
    }
    model = ""
    for window in reversed(windows):
        if window["reply"] is not None and window["reply"].model_id:
            model = window["reply"].model_id
            break

    issues: list[dict] = []
    seen: set[str] = set()

    def add(level: str, turn_index: int | None, text: str, key: str) -> None:
        # 同一件事会在轮和主题两边各出现一次：工具调用记在轮上，事件的问题从步里聚合。
        # 按正文去重，保留先到的那条（轮上的带轮号，更好定位）。
        if key in seen:
            return
        seen.add(key)
        issues.append({"level": level, "turn": turn_index, "text": text})

    for turn in turns:
        if not turn["has_reply"]:
            add("info", turn["index"],
                f"第 {turn['index']} 轮没有助手回复：{turn['user_text'][:40] or '（空消息）'}",
                f"no-reply-{turn['index']}")
        for tool in turn["tools"]:
            if tool["status"] != "failed":
                continue
            error = tool["error"]
            body = error[:120]
            if error.startswith(CLOSING_REFUSAL_PREFIXES):
                # 收束阶段按设计拒绝新工具，这不是工具本身的失败。
                add("info", turn["index"], f"第 {turn['index']} 轮收束阶段拒绝了 {tool['name']}", body[:60])
            else:
                add("error", turn["index"], f"第 {turn['index']} 轮 {tool['name']} 失败：{body}", body[:60])
        # 整份 trace 都没有时，每一轮都会命中这一条；那是「没有记录」，
        # 不是「这一轮缺了记录」，逐轮重复一遍只会把真正的问题淹掉。
        if trace and not turn["metrics"] and turn["has_reply"]:
            add("warn", turn["index"],
                f"第 {turn['index']} 轮没有 trace 装配记录，token 取自消息本身",
                f"no-metrics-{turn['index']}")
        low = [m for m in turn["metrics"] if m["hit"] and m["hit"] < 0.5]
        if low:
            steps = "、".join(str(m["step"]) for m in low)
            add("warn", turn["index"],
                f"第 {turn['index']} 轮缓存命中低于 0.5：第 {steps} 步",
                f"low-hit-{turn['index']}")
        if turn["metrics"] and all("event_layer" in m["degraded"] for m in turn["metrics"]):
            add("info", turn["index"],
                f"第 {turn['index']} 轮 {len(turn['metrics'])} 次装配全部裁过事件层",
                f"event-layer-{turn['index']}")
        if len(turn["steps"]) >= STEP_LIMIT:
            add("warn", turn["index"],
                f"第 {turn['index']} 轮走了 {len(turn['steps'])} 步，达到主题步数上限",
                f"step-limit-{turn['index']}")
    # 子会话的收束失败与步数上限也要进异常表：它们以前随着 session_id 过滤
    # 一起消失了，而「两个 worker 都跑满步数」恰恰是最该看见的那一条。
    for child in child_rows:
        if child["steps"] >= STEP_LIMIT:
            add("warn", None,
                f"子会话 {child['id']}（{child['title']}）走了 {child['steps']} 步，"
                "达到主题步数上限",
                f"child-steps-{child['id']}")
        if child["failed"]:
            names = "、".join(child["failed_tools"]) or "未记工具名"
            add("error", None,
                f"子会话 {child['id']}（{child['title']}）有 {child['failed']} 次工具失败：{names}",
                f"child-failed-{child['id']}")
    for event in events:
        if event["exit_reason"]:
            add("error", None, f"{event['id']} 停在 {event['exit_reason']}：{event['title']}",
                f"exit-{event['id']}")
        if event["degraded"]:
            add("info", None, f"{event['id']} 的标题与结论由本地拼出：{event['title']}",
                f"degraded-{event['id']}")
        for issue in event["issues"]:
            add("warn", None, f"{event['id']}：{issue}", issue[:60])

    payload = {
        "session": {
            "id": session.id,
            "title": session.title,
            "model": model,
            "status": session.status,
            "last_exit_reason": session.last_exit_reason,
            "messages": len(session.messages) + sum(c["messages"] for c in child_rows),
            "root_messages": len(session.messages),
            "topics": len(events) + sum(c["topics"] for c in child_rows),
            "turns": len(turns),
            "children": len(child_rows),
            "steps": sum(len(t["steps"]) for t in turns)
            + sum(c["steps"] for c in child_rows),
            "tools": sum(len(t["tools"]) for t in turns)
            + sum(c["tools"] for c in child_rows),
            "failed": sum(t["failed"] for t in turns)
            + sum(c["failed"] for c in child_rows),
            "refused": sum(
                1
                for t in turns
                for tool in t["tools"]
                if tool["status"] == "failed" and tool["error"].startswith(CLOSING_REFUSAL_PREFIXES)
            ),
            "tokens": total_tokens,
            "cost": round(
                sum(t["cost"] for t in turns) + sum(c["cost"] for c in child_rows), 6
            ),
            "cache_reuse": round(total_tokens["cached"] / total_tokens["input"], 4)
            if total_tokens["input"]
            else 0.0,
            "active_seconds": round(sum(t["seconds"] for t in turns), 1),
            # 子会话与父会话并行跑，时长不能直接相加；单列一份供对照。
            "child_seconds": round(sum(c["seconds"] for c in child_rows), 1),
            "created_at": session.created_at,
        },
        "turns": turns,
        "children": child_rows,
        "events": events,
        "issues": issues,
        "hasTrace": bool(trace),
        "generated_at": time.time(),
    }
    payload["reportVersion"] = REPORT_SCHEMA_VERSION
    payload["validation"] = validate_report_data(payload)
    return payload


def aggregate_step_metrics(records) -> dict:
    """从 TurnRecord 列表聚合执行循环验收指标（以 steps 为准，旧记录退回 tools）。

    返回计数与比例；没有记录时明确给出 0，不猜提示文本。
    """
    record_list = list(records or [])
    kind_counts = {key: 0 for key in ("progress", "denied", "read_only", "blocked", "failed")}
    call_counts = dict(kind_counts)
    closing_counts = {"budget": 0, "idle": 0}
    exit_counts: dict[str, int] = {}
    step_total = 0
    turns_with_answer = 0
    idle_closing_turns = 0
    for record in record_list:
        get = record.get if isinstance(record, dict) else lambda name, default=None, r=record: getattr(r, name, default)
        exit_reason = str(get("exit_reason", "") or "")
        if exit_reason:
            exit_counts[exit_reason] = exit_counts.get(exit_reason, 0) + 1
        reason = str(get("closing_reason", "") or "")
        if reason in closing_counts:
            closing_counts[reason] += 1
            if reason == "idle":
                idle_closing_turns += 1
        steps = get("steps", []) or []
        if steps:
            for step in steps:
                step_total += 1
                kind = getattr(step, "kind", None) or (
                    step.get("kind") if isinstance(step, dict) else step
                )
                kind_value = str(getattr(kind, "value", kind) or "")
                if kind_value in kind_counts:
                    kind_counts[kind_value] += 1
                counts = getattr(step, "counts", None)
                if counts is None and isinstance(step, dict):
                    counts = step.get("counts")
                if isinstance(counts, dict):
                    for key, value in counts.items():
                        call_counts[key] = call_counts.get(key, 0) + int(value or 0)
        else:
            tools = get("tools", []) or []
            for tool in tools:
                status = str(
                    (tool.get("status") if isinstance(tool, dict) else getattr(tool, "status", "")) or ""
                )
                failure = str(
                    (tool.get("failure_kind") if isinstance(tool, dict) else getattr(tool, "failure_kind", "")) or ""
                )
                step_total += 1
                if status != "failed":
                    kind_counts["progress"] += 1
                    call_counts["progress"] += 1
                elif failure == "permission":
                    kind_counts["denied"] += 1
                    call_counts["denied"] += 1
                else:
                    kind_counts["failed"] += 1
                    call_counts["failed"] += 1
        answer = str(get("answer_text", "") or "")
        if answer.strip():
            turns_with_answer += 1
    return {
        "turns": len(record_list),
        "steps": step_total,
        "step_kinds": kind_counts,
        "call_kinds": call_counts,
        "denied_ratio": round(kind_counts["denied"] / step_total, 4) if step_total else 0.0,
        "closing_reasons": closing_counts,
        "idle_closing_count": idle_closing_turns,
        "exit_reasons": exit_counts,
        "turns_with_answer": turns_with_answer,
        "answer_marked": turns_with_answer,
        "denied_step_ratio": round(kind_counts["denied"] / step_total, 4) if step_total else 0.0,
    }


aggregate_metrics = aggregate_step_metrics
turn_metrics = aggregate_step_metrics
