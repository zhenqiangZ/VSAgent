"""RT4-06 E04: runtime evidence accounting, no display inflation."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt4-06-metrics-", dir=ROOT / ".probe"))
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(WORK / "workspaces"))
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution.runtime_metrics import RuntimeMetrics  # noqa: E402
from vsagent.core.agent.planning.context import TOOL_ARCHIVE_MARK  # noqa: E402
from vsagent.core.agent.permission import PermissionDecision, PermissionPolicy, Verdict  # noqa: E402
from vsagent.core.agent.provider import (  # noqa: E402
    OpenAICompatProvider,
    ProviderConfig,
    ProviderEvent,
    ProviderEventType,
)
from vsagent.core.agent.tools import ToolRegistry, WriteTool  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def make_loop(provider=None) -> tuple[AgentLoop, EventBus]:
    config = ProviderConfig(base_url="http://127.0.0.1:1", api_key="", model="offline")
    bus = EventBus()
    registry = ToolRegistry()
    registry.register(WriteTool(cwd=ROOT))
    loop = AgentLoop(
        bus, provider or OpenAICompatProvider(config), registry, config,
        workspace_root=ROOT, policy=PermissionPolicy(workspace_root=ROOT),
    )
    return loop, bus


async def check_e04() -> None:
    loop, bus = make_loop()
    loop._active_session_id = "ses_metrics_a"
    loop._displayed_request_ids.clear()
    loop.permission_metrics["displayed"] = 0
    loop._on_permission_displayed({"session_id": "ses_metrics_a", "request_id": "req-1"})
    loop._on_permission_displayed({"session_id": "ses_metrics_a", "request_id": "req-1"})
    check(loop.permission_metrics["displayed"] == 1, "E04 duplicate display event is counted once")
    loop._on_permission_displayed({"session_id": "ses_metrics_b", "request_id": "req-2"})
    check(loop.permission_metrics["displayed"] == 1, "E04 another session's display is not counted")
    loop._on_permission_displayed({"session_id": "ses_metrics_a", "request_id": "req-3"})
    check(loop.permission_metrics["displayed"] == 2, "E04 a new request display is counted")

    # permission.ask is not a display; a no-subscriber ask is denied and displayed remains unchanged.
    session = Session(id="ses_metrics_a", workspace_mode="task")
    message = session.add_message(Message(role="assistant", session_id=session.id))
    part = Part(type=PartType.TOOL, tool_name="write", tool_input={"path": "x.txt", "content": "x"})
    message.add_part(part)
    tool = loop.registry.get("write")
    assert tool is not None
    decision = await loop._ask_permission(
        session, message, part, tool, PermissionDecision(Verdict.ASK, reason="metrics test")
    )
    check(decision.verdict is Verdict.DENY, "E04 no subscriber denies instead of auto-allow")
    check(loop.permission_metrics["displayed"] == 2, "E04 permission.ask alone does not count as displayed")

    # A concurrent duplicate has one ask group, while every Part keeps its own event.
    # (The full task-authorization suite covers the execution side; this checks the
    # audit-side request ID and deduplication contract.)
    metrics = RuntimeMetrics(session_id="ses_metrics_a", task_id="task", turn_id="turn")
    check(metrics.record("tool", request_id="part-1", source="write", status="completed"), "E04 records a tool")
    check(not metrics.record("tool", request_id="part-1", source="write", status="failed"), "E04 tool request dedupes")
    metrics.record("model_request", request_id="model-1", amount=12, dedupe=False)
    metrics.record("model_request", request_id="model-1", amount=12, dedupe=False)
    metrics.record("read", request_id="read-1", source="read", status="hit")
    check(metrics.counts()["tool"] == 1, "E04 tool count")
    check(metrics.counts()["model_request"] == 2, "E04 model calls remain separate requests")
    check(metrics.counts()["read"] == 1, "E04 cache/read count is distinct")
    snapshot = json.dumps(metrics.snapshot(), ensure_ascii=False)
    check("SENSITIVE-BODY" not in snapshot, "E04 metric snapshot has no message/tool body")
    check("model_request" in snapshot and "tool" in snapshot and "read" in snapshot,
          "E04 model, tool and I/O classes are distinguishable")

    # Unknown observations are explicit, not silently zero.
    metrics.record("bash_io", request_id="bash-1", unknown=True, reason="internal command not observable")
    check(any(event.unknown for event in metrics.events), "E04 unknown Bash I/O is marked unknown")


async def check_injection_metrics() -> None:
    """E04: raw output, post-trim injection, clipping reuse and unknown values."""
    loop, _bus = make_loop()
    loop.runtime_metrics = RuntimeMetrics(
        session_id="ses_inject", task_id="task-inject", turn_id="turn-inject"
    )
    loop._injected_tool_calls.clear()
    session = Session(id="ses_inject")
    raw_text = "RAW-OUTPUT-" + "x" * 4000
    part = Part(
        id="call-large",
        type=PartType.TOOL,
        tool_name="bash",
        tool_status=ToolStatus.COMPLETED,
        tool_output=raw_text,
    )
    message = Message(role="assistant", session_id=session.id)
    message.add_part(part)
    session.add_message(message)
    loop._record_tool_output_estimate(part, "bash")
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-large",
                    "type": "function",
                    "function": {"name": "bash", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-large", "content": "SHORT-INJECTED"},
    ]
    loop._record_request_injection(session, "req-inject-1", messages, attempt=0)
    raw = next(event for event in loop.runtime_metrics.events if event.kind == "tool_output_raw")
    injected = next(
        event for event in loop.runtime_metrics.events
        if event.kind == "tool_output_injected" and event.request_id == "req-inject-1"
    )
    request_total = next(
        event for event in loop.runtime_metrics.events
        if event.kind == "request_injected" and event.request_id == "req-inject-1"
    )
    request_tool = next(
        event for event in loop.runtime_metrics.events
        if event.kind == "request_tool_injected" and event.request_id == "req-inject-1"
    )
    check(raw.call_id == "call-large" and raw.amount > 0, "E04 raw tool output is measured per call")
    check(injected.call_id == "call-large" and injected.request_id == "req-inject-1",
          "E04 injected estimate is scoped to request and call")
    check(injected.clipped and injected.amount < raw.amount,
          "E04 injected estimate is lower than raw output after trimming")
    check(request_total.amount >= injected.amount and request_tool.amount == injected.amount,
          "E04 request total and request tool total are separate")
    snapshot = json.dumps(loop.runtime_metrics.snapshot(), ensure_ascii=False)
    check("RAW-OUTPUT-" not in snapshot and "SHORT-INJECTED" not in snapshot,
          "E04 raw/injected bodies are absent from metrics")

    # The same call remains clipped when it is reused in the next request.
    archived = TOOL_ARCHIVE_MARK + " old output; read_turn step=1"
    loop._record_request_injection(
        session,
        "req-inject-2",
        [{"role": "tool", "tool_call_id": "call-large", "content": archived}],
    )
    reused = next(
        event for event in loop.runtime_metrics.events
        if event.kind == "tool_output_injected" and event.request_id == "req-inject-2"
    )
    check(reused.reused and reused.clipped and reused.status == "archived",
          "E04 clipped output reuse is marked, not counted as a new raw call")
    loop._record_tool_output_estimate(part, "bash")
    check(
        sum(1 for event in loop.runtime_metrics.events
            if event.kind == "tool_output_raw" and event.call_id == "call-large") == 1,
        "E04 repeated clipping does not duplicate the raw call estimate",
    )

    # A missing result is an explicit unknown, not a zero-token observation.
    loop._record_request_injection(
        session,
        "req-inject-3",
        [{"role": "tool", "tool_call_id": "call-missing", "content": None}],
    )
    unknown = next(
        event for event in loop.runtime_metrics.events
        if event.kind == "tool_output_injected" and event.request_id == "req-inject-3"
    )
    check(unknown.unknown and unknown.status == "unknown" and unknown.amount == 0,
          "E04 unknown tool output is explicit and not converted to zero")

    # Distinct calls in one request must both survive deduplication.
    loop.runtime_metrics.record(
        "tool_output_injected", request_id="req-many", call_id="call-a", amount=1
    )
    loop.runtime_metrics.record(
        "tool_output_injected", request_id="req-many", call_id="call-b", amount=2
    )
    check(
        sum(1 for event in loop.runtime_metrics.events
            if event.kind == "tool_output_injected" and event.request_id == "req-many") == 2,
        "E04 distinct calls under one request are not deduplicated together",
    )


async def check_request_integration() -> None:
    """E04: the provider-bound request, not just the helper, gets scoped metrics."""
    class FakeProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, messages, tools, reasoning_effort=""):
            self.calls += 1
            yield ProviderEvent(
                type=ProviderEventType.USAGE, usage={"input": 100, "output": 2}
            )
            yield ProviderEvent(
                type=ProviderEventType.TOOL_CALL,
                tool_name="write",
                tool_args={"path": "x.txt", "content": "x"},
            )

    provider = FakeProvider()
    loop, _bus = make_loop(provider)
    loop.runtime_metrics = RuntimeMetrics(
        session_id="ses_request", task_id="task-request", turn_id="turn-request"
    )
    loop._injected_tool_calls.clear()
    session = Session(id="ses_request")
    raw_text = "REQUEST-RAW-" + "y" * 4000
    part = Part(
        id="call-request",
        type=PartType.TOOL,
        tool_name="write",
        tool_status=ToolStatus.COMPLETED,
        tool_output=raw_text,
    )
    message = session.add_message(Message(role="assistant", session_id=session.id))
    source = Message(role="assistant", session_id=session.id)
    source.add_part(part)
    session.messages.insert(0, source)
    loop._record_tool_output_estimate(part, "write")
    messages = [
        {"role": "tool", "tool_call_id": "call-request", "content": "TRIMMED"},
    ]
    await loop._ask_model(
        session, message, messages, [], request_prefix="req-int"
    )
    request_id = "req-int:try-0"
    injected = next(
        event for event in loop.runtime_metrics.events
        if event.kind == "tool_output_injected" and event.request_id == request_id
    )
    request_total = next(
        event for event in loop.runtime_metrics.events
        if event.kind == "request_injected" and event.request_id == request_id
    )
    model_request = next(
        event for event in loop.runtime_metrics.events
        if event.kind == "model_request" and event.request_id == request_id
    )
    check(provider.calls == 1 and injected.request_id == request_id,
          "E04 provider request carries a unique request-scoped id")
    check(request_total.amount > 0 and injected.amount > 0,
          "E04 request total and call injection are recorded at the provider boundary")
    check(model_request.amount == 102,
          "E04 provider usage remains separate from injected estimates")
    snapshot = json.dumps(loop.runtime_metrics.snapshot(), ensure_ascii=False)
    check("REQUEST-RAW-" not in snapshot and "TRIMMED" not in snapshot,
          "E04 integration metrics contain no request or tool body")


async def main() -> None:
    await check_e04()
    await check_injection_metrics()
    await check_request_integration()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
