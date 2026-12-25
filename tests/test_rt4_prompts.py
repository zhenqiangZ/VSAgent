"""RT4-05 prompt and routing checks (S01-S07), all offline and synthetic."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt4-05-", dir=ROOT / ".probe"))
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(WORK / "workspaces"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fake_model_server import FakeModelServer, Reply, text_chunks, usage_chunk  # noqa: E402
from vsagent.core.agent.execution import dependency  # noqa: E402
from vsagent.core.agent.execution.dispatcher import AgentDispatcher  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop  # noqa: E402
from vsagent.core.agent.execution import task_grant  # noqa: E402
from vsagent.core.agent.execution.task_grant import create as create_grant  # noqa: E402
from vsagent.core.agent.execution.task_grant import request_for as grant_request  # noqa: E402
from vsagent.core.agent.roles import agents, catalog  # noqa: E402
from vsagent.core.agent.roles.contracts import AgentTask  # noqa: E402
from vsagent.core.agent.roles.prompt import (  # noqa: E402
    EXECUTION_DISCIPLINE,
    SUBAGENT_IDENTITY,
    TASK_GRANT_ACTIVE_PROMPT,
    TASK_GRANT_UNAVAILABLE_PROMPT,
    agent_rules,
    stable_prefix,
)
from vsagent.core.agent.roles.profiles import capability_directory, profile  # noqa: E402
from vsagent.core.agent.roles.templates import (  # noqa: E402
    DELEGATION_TEMPLATE,
    delegation_prompt,
    outputs_for,
)
from vsagent.core.agent.research.workspace import Workspace  # noqa: E402
from vsagent.core.agent.state.task import TaskTool  # noqa: E402
from vsagent.core.agent.tools import ReadTool, ToolRegistry  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def ask(session: Session, text: str) -> None:
    message = session.add_message(Message(role="user", session_id=session.id))
    message.add_part(Part(type=PartType.TEXT, text=text))


def root(name: str) -> Session:
    return Session(id=name, title=name, agent_role="principal")


def child(name: str, role: str) -> Session:
    return Session(id=name, title=name, parent_id="ses_parent", depth=1, agent_role=role)


def loop_for(server: FakeModelServer | None = None) -> AgentLoop:
    from vsagent.core.agent.permission import PermissionPolicy
    from vsagent.core.agent.provider import OpenAICompatProvider, ProviderConfig

    config = ProviderConfig(
        base_url=server.base_url if server else "http://127.0.0.1:1",
        api_key="offline-fixture",
        model="fake-model",
    )
    registry = ToolRegistry()
    registry.register(ReadTool(cwd=ROOT))
    registry.register(TaskTool())
    return AgentLoop(
        EventBus(),
        OpenAICompatProvider(config),
        registry,
        config,
        context_window=200_000,
        workspace_root=ROOT,
        policy=PermissionPolicy(workspace_root=ROOT),
    )


class Host:
    def __init__(self) -> None:
        self.children: list[Session] = []
        self.calls: list[dict] = []

    def spawn(self, parent: Session, **kwargs) -> Session:
        self.calls.append(kwargs)
        item = Session(
            id=f"ses_dispatch_{len(self.children) + 1}",
            parent_id=parent.id,
            depth=1,
            agent_role=str(kwargs.get("agent_role") or ""),
            task_id=str(kwargs.get("task_id") or ""),
        )
        self.children.append(item)
        return item

    def children_of(self, parent_id: str) -> list[Session]:
        return [item for item in self.children if item.parent_id == parent_id]


async def s01_existing_answer_no_forced_dispatch() -> None:
    principal = stable_prefix(Workspace("ses_s01_root", root=ROOT), root("ses_s01_root"))
    check("根据问题的复杂程度决定是否制定计划" in principal, "S01 principal can decide not to plan")
    check("必须先" not in principal and "固定流水线" not in principal, "S01 no fixed mandatory pipeline")
    check("先判断已有结论是否足以回答当前问题" in principal, "S01 direct answer is allowed")
    check("简短追问优先复用已有信息" in principal, "S01 follow-up reuses existing information")

    server = FakeModelServer()
    server.start()
    try:
        session = root("ses_s01_direct")
        ask(session, "解释已有结论，不执行。")
        server.script(Reply(chunks=[*text_chunks("这是已有结论的解释。"), usage_chunk(3, 2)]))
        loop = loop_for(server)
        message = await loop.stream_reply(session, "")
        check(len(server.requests) == 1, f"S01 simulated answer uses one model request: {len(server.requests)}")
        check(not [p for p in message.parts if p.type is PartType.TOOL], "S01 simulated answer does not force a tool")
    finally:
        server.stop()

    host = Host()
    parent = root("ses_s01_parent")
    result = AgentDispatcher(host).dispatch(
        parent,
        AgentTask(task_id="s01-task", role="research", objective="Only answer the existing question"),
        run=False,
    )
    check(result.created and len(host.children) == 1, "S01 explicit one-role dispatch creates one child")


def s02_one_role_and_real_dependencies() -> None:
    one = AgentTask(task_id="s02-a", role="pocket", objective="Explain the supplied pocket")
    host = Host()
    AgentDispatcher(host).dispatch(root("ses_s02_parent"), one, run=False)
    check(len(host.children) == 1, "S02 one capable role does not expand into a multi-role flow")

    upstream = AgentTask(task_id="s02-up", role="pocket", objective="find pocket")
    downstream = AgentTask(
        task_id="s02-down",
        role="prepare",
        objective="prepare the confirmed pocket",
        dependencies=("s02-up",),
    )
    graph = dependency.build([upstream, downstream])
    check(graph.levels == (("s02-up",), ("s02-down",)), "S02 only explicit dependency creates an edge")
    before = [task.task_id for task in dependency.ready(graph)]
    check(before == ["s02-up"], f"S02 only upstream is ready before it finishes: {before}")
    check("s02-down" not in before, "S02 downstream is not ready before upstream")
    check([task.task_id for task in dependency.ready(graph, {"s02-up"})] == ["s02-down"],
          "S02 downstream becomes ready after upstream")
    check(dependency.blocked(graph, failed={"s02-up"}) == ["s02-down"],
          "S02 failed upstream blocks downstream instead of launching it")

    check(outputs_for("pocket") == (), "S02 PocketAtlas is not a default output")
    check(outputs_for("research") == (), "S02 ResearchDossier is not a default output")


def s03_subagent_delivery_and_review() -> None:
    from vsagent.core.agent.roles.prompt import SUBAGENT_DELIVERY, return_prompt

    child_prefix = stable_prefix(Workspace("ses_s03_child", root=ROOT), child("ses_s03_child", "pocket"))
    check(SUBAGENT_IDENTITY in child_prefix, "S03 child identity is explicit")
    check(SUBAGENT_DELIVERY in child_prefix, "S03 child delivery contract is explicit")
    check("先给出对委派问题的回答" in child_prefix, "S03 returned answer is directly usable")
    check("直接整合交付" in return_prompt("completed"), "S03 completed result is consumed without forced re-read")
    principal = agent_rules(ROOT, "principal")
    check("用户明确要求审查" in principal and "补读" in principal, "S03 explicit review still permits minimal re-read")


def s04_text_vs_file_and_complete_scope() -> None:
    prompt = delegation_prompt(
        goal="Explain the existing comparison",
        constraints="Answer as plain text; do not create a file",
    )
    check("需要交付的结果" not in prompt, "S04 blank deliverable section is omitted")
    check("Explain the existing comparison" in prompt and "Answer as plain text" in prompt,
          "S04 user goal and text-only constraint survive")
    check("PocketAtlas" not in prompt and "ResearchDossier" not in prompt,
          "S04 no role-default artifact is forced into the task")

    full = delegation_prompt(
        goal="Review the complete requested set",
        constraints="Cover every item in the user's list",
        required_outputs="A complete table for the requested set",
    )
    check("需要交付的结果" in full and "complete table" in full, "S04 explicit complete delivery is preserved")
    check("do not create a file" not in full.lower(), "S04 template does not add a file ban")

    check(outputs_for("pocket", declared=("PocketAtlas",)) == ("PocketAtlas",),
          "S04 explicit PocketAtlas request is kept")
    check(profile("pocket").check_task(AgentTask(task_id="s04", role="pocket", objective="text")) == [],
          "S04 role authorization does not require a file")


def s05_prompt_uniqueness_and_capabilities() -> None:
    source = (ROOT / "docs/autonomy/RT4-05.md").read_text(encoding="utf-8")
    blocks = [item.strip() for item in re.findall(r"```text\n(.*?)```", source, re.S)]
    check(EXECUTION_DISCIPLINE.strip() in blocks, "S05 EXECUTION_DISCIPLINE matches the task source")
    root_session = root("ses_s05_root")
    root_prefix = stable_prefix(Workspace(root_session.id, root=ROOT), root_session)
    check(root_prefix.count(EXECUTION_DISCIPLINE) == 1, "S05 global execution discipline appears once")
    check(root_prefix.count(agent_rules(ROOT, "principal")) == 1, "S05 principal role rule appears once")
    check("## 1. 角色与目标" in root_prefix, "S05 principal section 1 is loaded")
    check("## 4.2 专项证据规则" in root_prefix, "S05 principal evidence section is preserved")
    supplements = [
        line[1:].strip() for line in source.splitlines() if line.startswith(">")
    ]
    principal_supplement = next(
        (text for text in supplements if text.startswith("核对本次回答对应的对象")), ""
    )
    pocket_rule = (ROOT / "dist/rules/agents/pocket.md").read_text(encoding="utf-8").strip()
    check(principal_supplement and root_prefix.count(principal_supplement) == 1,
          "S05 Principal result supplement appears once")
    child_prefix = stable_prefix(Workspace("ses_s05_child", root=ROOT), child("ses_s05_child", "pocket"))
    check(pocket_rule.startswith("# Pocket｜计算结构生物学研究员")
          and child_prefix.count(pocket_rule) == 1,
          "S05 Pocket rule appears once")
    check("用户问已有结果意味着什么" not in child_prefix,
          "S05 retired Pocket work supplement is absent")
    check(child_prefix.count(EXECUTION_DISCIPLINE) == 1, "S05 child execution discipline appears once")
    check(child_prefix.count(SUBAGENT_IDENTITY) == 1, "S05 child identity appears once")
    check(child_prefix.count(agent_rules(ROOT, "pocket")) == 1, "S05 Pocket role rule appears once")
    check("Minimum Sufficient Execution" not in child_prefix, "S05 retired fixed workflow is absent")

    module = __import__("vsagent.core.agent.roles.prompt", fromlist=["*"])
    for retired in ("WORK_DISCIPLINE", "POCKET_WORK_DISCIPLINE", "SUBAGENT_DISCIPLINE",
                    "POCKET_SUBAGENT_DISCIPLINE"):
        check(not hasattr(module, retired), f"S05 retired prompt module is absent: {retired}")

    rows = capability_directory(ROOT, available=agents.all_core(ROOT).get("worker_ro", ()))
    check(len(rows) == len(catalog.AGENTS), "S05 capability directory covers every configured role")
    for row in rows:
        check(bool(row.duties) and bool(row.deliverables), f"S05 {row.role} has duties and deliverables")
        check(row.inputs == agents.capability(row.role, ROOT).get("inputs", ()),
              f"S05 {row.role} inputs come from configuration")
        check(set(row.tools) <= set(agents.role_tools(row.role, ROOT)),
              f"S05 {row.role} tools come from the real role list")
        check("职责" in row.render() and "当前能力" in row.render(), f"S05 {row.role} directory is readable")


def s06_isolation_and_task_authorization_prompts() -> None:
    task = Session(
        id="ses_s06_task", depth=1, parent_id="ses_s06_root", agent_role="pocket",
        workspace_mode="task", task_id="s06-task",
    )
    loop = loop_for()
    check(loop._task_prompt(task) == TASK_GRANT_UNAVAILABLE_PROMPT,
          "S06 task without grant uses the unavailable prompt")
    request = grant_request(task, "write", {"path": "prompt.txt", "content": "x"})
    check(request is not None, "S06 supported file task can request a task scope")
    grant = create_grant(request)
    from vsagent.core.agent.execution.task_grant import key
    loop._task_grants[key(task, "write")] = grant
    check(loop._task_prompt(task) == TASK_GRANT_ACTIVE_PROMPT,
          "S06 active task grant changes the prompt")
    loop.remove_task_grants()
    check(loop._task_prompt(task) == TASK_GRANT_UNAVAILABLE_PROMPT,
          "S06 revoke restores the unavailable prompt")
    check(not grant_request(task, "web", {}), "S06 network/cost is not a task grant")
    other_role = Session(
        id="ses_s06_other", depth=1, parent_id="ses_s06_root",
        agent_role="research", workspace_mode="task", task_id="s06-task",
    )
    allowed_other, _ = task_grant.current(grant, other_role)
    check(not allowed_other, "S06 a grant for Pocket is not reusable by another role")
    backend = task_grant.probe
    task_grant.probe = lambda: __import__("vsagent.core.agent.execution.sandbox", fromlist=["SandboxCapabilities"]).SandboxCapabilities(reason="no backend")
    try:
        check(grant_request(task, "bash", {"command": "echo no"}) is None,
              "S06 backend downgrade removes the Bash task scope")
        check(loop_for()._task_prompt(task) == TASK_GRANT_UNAVAILABLE_PROMPT,
              "S06 no-backend prompt is unavailable, not authorized")
    finally:
        task_grant.probe = backend
    check("Pocket" not in stable_prefix(Workspace("ses_s06_research", root=ROOT), child("ses_s06_research", "research")),
          "S06 Pocket-specific rule does not leak into research")
    check(TASK_GRANT_ACTIVE_PROMPT != TASK_GRANT_UNAVAILABLE_PROMPT,
          "S06 isolated and unavailable prompt texts are distinct")
    new_loop = loop_for()
    check(not new_loop._task_grants, "S06 a new/restarted loop has no grants")


def s07_source_loaded_and_real_model_limit() -> None:
    for role in catalog.ROLES:
        source = (ROOT / "dist/rules/agents" / f"{role}.md").read_text(encoding="utf-8").strip()
        loaded = agent_rules(ROOT, role)
        check(source == loaded, f"S07 {role} source equals loaded rule")
        session = Session(
            id=f"ses_s07_{role}", depth=0 if role == "principal" else 1,
            agent_role="" if role == "principal" else role,
        )
        prefix = stable_prefix(Workspace(session.id, root=ROOT), session)
        check(prefix.count(loaded) == 1, f"S07 {role} rule is loaded once")
    rendered = delegation_prompt(goal="do one thing", confirmed_context="receptor#1")
    check("{" not in rendered and "}" not in rendered, "S07 delegation template has no unresolved placeholder")
    check("receptor#1" in rendered, "S07 confirmed input is injected")
    check("固定流程" not in rendered and "必须依次" not in rendered,
          "S07 delegation does not add a fixed workflow")
    # This test is a source/assembly comparison.  It cannot prove what a real
    # model will choose; that remains a separately listed unverified item.


async def main() -> None:
    await s01_existing_answer_no_forced_dispatch()
    s02_one_role_and_real_dependencies()
    s03_subagent_delivery_and_review()
    s04_text_vs_file_and_complete_scope()
    s05_prompt_uniqueness_and_capabilities()
    s06_isolation_and_task_authorization_prompts()
    s07_source_loaded_and_real_model_limit()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
