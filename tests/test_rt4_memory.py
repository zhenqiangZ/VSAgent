"""RT4-02：历史回读、上下文复用与读取缓存。

覆盖 H01–H07：新主题不自动恢复旧任务、当前追问保留有效结果、明确恢复可精确
访问、同范围同版本只取一次、不同步骤/会话不串用、压缩后能重放、撤权/淘汰/
失败/并发取消不泄漏。全部使用合成会话与临时对象，不读写真实会话。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import read_cache
from vsagent.core.agent.execution.loop import AgentLoop
from vsagent.core.agent.execution.read_cache import (
    ReadCache,
    event_version,
    events_version,
    range_part_ids,
    request_key,
    step_version,
)
from vsagent.core.agent.execution.reports import previous_answer
from vsagent.core.agent.execution.turn_record import ReadRecord, TurnRecord
from vsagent.core.agent.planning.context import ContextAssembler, split_turns
from vsagent.core.agent.roles.prompt import (
    EVENT_DISCIPLINE,
    EVENT_TAIL,
    MEMORY_DISCIPLINE,
    stable_prefix,
)
from vsagent.core.agent.state.event_log import RecallEventTool
from vsagent.core.agent.state.history import SearchHistoryTool
from vsagent.core.agent.state.memory import RecallTool
from vsagent.core.agent.tools import ReadTurnTool
from vsagent.core.agent.research.workspace import Workspace
from vsagent.core.models import Event, Message, Part, PartRole, PartType, Session, Step, ToolStatus
from vsagent.core.agent.roles.prompt import estimate_tokens

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def _session(
    sid: str,
    *,
    event_id: str = "evt_0001",
    marker: str = "ALPHA",
    answer: str = "口袋中心 (12.3, 4.5, 6.7)，体积 812 Å³。",
) -> Session:
    """两轮会话：一轮带工具原文与结论，一步事件封存到第二轮之前。"""
    session = Session(id=sid)
    user = Message(role="user", session_id=sid)
    user.add_part(Part(type=PartType.TEXT, text=f"整理 {marker} 的口袋"))
    session.add_message(user)
    assistant = Message(role="assistant", session_id=sid)
    assistant.add_part(Part(type=PartType.STEP_START, text="1 · model"))
    assistant.add_part(
        Part(
            type=PartType.TOOL,
            tool_name="detect_pockets",
            tool_status=ToolStatus.COMPLETED,
            tool_output=(
                f"{marker} 口袋集合 artifact#1\n"
                + (f"{marker} 中心坐标与残基组成 " * 80)
                + "\n尾行：限制为 3 个候选。"
            ),
        )
    )
    assistant.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text=answer))
    session.add_message(assistant)
    second_user = Message(role="user", session_id=sid)
    second_user.add_part(Part(type=PartType.TEXT, text="继续看这个结果"))
    session.add_message(second_user)
    event = Event(
        id=event_id,
        title=f"{marker} 口袋",
        summary=f"{marker} 找到一个正构口袋，体积 812 Å³。",
        handoff="下一步看 3IKA",
        limits="只测了 3 个候选",
        cut_message=2,
        cut_part=0,
        topic_index=1,
        steps=[
            Step(
                seq=1,
                intent=f"{marker} detect_pockets 检测口袋",
                tools=["detect_pockets"],
                result="成功，artifact#1",
                message_index=1,
                part_start=1,
                part_end=2,
            ),
            Step(
                seq=2,
                intent=f"{marker} 汇总结果",
                tools=[],
                result="812 Å³",
                message_index=1,
                part_start=2,
                part_end=3,
            ),
        ],
        step_start=1,
        step_end=3,
    )
    session.events = [event]
    return session


def _blockquote_after(raw: str, header: str) -> str:
    part = raw.split(header, 1)[1]
    lines: list[str] = []
    for line in part.splitlines():
        text = line.strip()
        if text.startswith(">"):
            lines.append(text[1:].strip())
        elif text.startswith("**") or text.startswith("## ") or text.startswith("### "):
            if lines:
                break
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines).strip()


def check_prompt_and_tools() -> None:
    """提示词逐字使用任务书原文，工具描述不再强制先查。"""
    raw = (ROOT / "docs/autonomy/RT4-02.md").read_text(encoding="utf-8")
    blocks = [item.strip() for item in re.findall(r"```text\n(.*?)```", raw, re.S)]
    check(len(blocks) >= 3, f"任务书有运行时原文：{len(blocks)}")
    memory, event, tail = blocks[0], blocks[1], blocks[2]
    memory_append = _blockquote_after(raw, "**MEMORY_DISCIPLINE 追加**")
    event_append = _blockquote_after(raw, "**EVENT_DISCIPLINE 追加**")
    check(bool(memory_append) and bool(event_append), "两段追加原文都能读到")
    check(
        MEMORY_DISCIPLINE.strip() == f"{memory}\n\n{memory_append}".strip(),
        "MEMORY_DISCIPLINE 与原文及追加段完全一致",
    )
    check(
        EVENT_DISCIPLINE.strip() == f"{event}\n\n{event_append}".strip(),
        "EVENT_DISCIPLINE 与原文及追加段完全一致",
    )
    check(EVENT_TAIL.strip() == tail, "事件层尾注与原文一致")

    root = Session(id="ses_rt4_02_root")
    prefix = stable_prefix(Workspace(root.id, root=ROOT), root)
    check(prefix.count(MEMORY_DISCIPLINE) == 1, "记忆纪律只注入一次")
    check(prefix.count(EVENT_DISCIPLINE) == 1, "事件纪律只注入一次")
    check(EVENT_TAIL not in prefix, "尾注只在事件层出现，不常驻前缀")
    child = Session(id="ses_rt4_02_child", parent_id=root.id, root_id=root.id, depth=1)
    child_prefix = stable_prefix(Workspace(child.id, root=ROOT), child)
    check(MEMORY_DISCIPLINE in child_prefix and EVENT_DISCIPLINE not in child_prefix, "子角色不注入事件纪律")

    old_phrases = ("先检索相关记忆或历史记录", "在向用户追问")
    for text in (MEMORY_DISCIPLINE, RecallTool.spec.description, SearchHistoryTool.spec.description):
        check(all(item not in text for item in old_phrases), "旧强制检索提示已移除")
    check("关键细节缺失" in RecallTool.spec.description, "记忆检索改为按需")
    check("关键细节确实缺失" in SearchHistoryTool.spec.description, "历史检索改为按需")
    for tool in (RecallEventTool, ReadTurnTool):
        check(
            "refresh" in tool.spec.parameters["properties"],
            f"{tool.spec.name} 暴露显式刷新",
        )


def check_event_block() -> None:
    """事件层只留一次统一说明；折叠步骤保留步号范围；无事件不加尾注。"""
    assembler = ContextAssembler(128_000)
    event = _session("ses_block").events[0]
    block = assembler._event_block([event])
    check(block.count(EVENT_TAIL) == 1, "有事件时尾注只出现一次")
    check(assembler._event_block([]) == "", "无事件时不加尾注")

    long_event = Event(
        id="evt_0099",
        title="长主题",
        summary="三十步",
        cut_message=1,
        topic_index=9,
        steps=[Step(seq=index, intent=f"调用 {index}", result="成功") for index in range(1, 31)],
    )
    long_block = assembler._event_block([long_event])
    check("中间省略第 4–27 步" in long_block, f"折叠步骤保留范围：{long_block[:200]}")
    check("recall_event evt_0099" not in long_block, "逐条重复提示已移除")
    check(long_block.count(EVENT_TAIL) == 1, "折叠后仍只有一次尾注")
    check("evt_0099" in long_block, "事件号仍保留")


def check_prior_answer() -> None:
    """上一轮只取正式回答；中断/进度不借更早答案；长结论保留尾部。"""
    session = _session("ses_prior", answer="正文：812 Å³。")
    current = Message(role="assistant", session_id=session.id)
    current.add_part(Part(type=PartType.TEXT, text="当前轮的过程"))
    session.add_message(current)
    prior = previous_answer(session, before=current)
    check(prior.text == "正文：812 Å³。", f"只取上一轮正式回答：{prior.text!r}")

    # 上一轮中断：只有过程、没有 final_answer，不能继续往前借。
    broken = _session("ses_broken", answer="更早的完整答案。")
    broken.messages[1].parts = [
        part for part in broken.messages[1].parts if part.role is not PartRole.FINAL_ANSWER
    ]
    current = Message(role="assistant", session_id=broken.id)
    broken.add_message(current)
    check(previous_answer(broken, before=current).text == "", "上一轮中断时不借更早答案")

    # 重试/换尝试：不属于同一 invocation / attempt 的正文不认。
    check(
        previous_answer(session, before=current, invocation_id="other", attempt=2).text == "",
        "别的 invocation/attempt 取不到",
    )

    # 长结论末尾的单位与限制必须保留。
    long_text = "开头。" + ("中间内容。" * 300) + "结尾：812 Å³；限制：只测了 3 个口袋。"
    long_session = _session("ses_long", answer=long_text)
    current = Message(role="assistant", session_id=long_session.id)
    long_session.add_message(current)
    clipped = AgentLoop._prior_answer_text(long_session, current)
    check(len(clipped) <= 800, f"先验背景不超过 800 字：{len(clipped)}")
    check("812 Å³" in clipped and "只测了 3 个口袋" in clipped, "尾部单位与限制保留")
    check("中间省略" in clipped, "中间省略有标记")


def check_new_topic_and_followup() -> None:
    """H01 新主题不自动恢复旧任务；H02 当前追问保留有效结果与指代。"""
    old = _session("ses_old", marker="OLD")
    old_bundle = ContextAssembler(128_000).build(old, "前缀")
    old_flat = json.dumps(old_bundle.messages, ensure_ascii=False)
    check("OLD 口袋" in old_flat and "812 Å³" in old_flat, "旧会话自己的上下文含旧结论")
    check(old_flat.count(EVENT_TAIL) == 1, "最终组装里尾注只出现一次")
    check("细节见 recall_event" not in old_flat, "最终组装没有逐条重复提示")

    fresh = Session(id="ses_fresh")
    fresh.add_message(
        Message(role="user", parts=[Part(type=PartType.TEXT, text="EGFR 的口袋有哪些？")])
    )
    fresh_bundle = ContextAssembler(128_000).build(fresh, "前缀")
    flat = json.dumps(fresh_bundle.messages, ensure_ascii=False)
    check("OLD" not in flat and "812 Å³" not in flat, "新会话不自动带入旧任务")
    check(
        "能够直接回答或继续工作时，使用现有内容" in MEMORY_DISCIPLINE,
        "提示词要求先用现有内容",
    )

    follow = _session("ses_follow", marker="EGFR")
    bundle = ContextAssembler(128_000).build(follow, "前缀")
    text = json.dumps(bundle.messages, ensure_ascii=False)
    check("812 Å³" in text, "当前追问保留上一轮结论")
    check("artifact#1" in text or "EGFR 中心坐标" in text, "当前追问保留已确认对象")
    check("先检索" not in "".join(str(item) for item in bundle.messages), "没有强制检索提示")


async def _recall(
    session: Session,
    *,
    cache: ReadCache | None = None,
    invocation: str = "ses/m/prt_1",
    tool: RecallEventTool | None = None,
    **params: Any,
):
    return await (tool or RecallEventTool()).execute(
        {"event": "evt_0001", "step": 1, **params},
        session=session,
        cache=cache,
        invocation=invocation,
    )


def check_visible_parts() -> None:
    """装配器只把真正发出的原文 Part 标为可见；封存的不算。"""
    plain = Session(id="ses_visible")
    plain.add_message(
        Message(role="user", parts=[Part(type=PartType.TEXT, text="问一句")])
    )
    reply = Message(role="assistant", session_id=plain.id)
    reply.add_part(Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text="答一句"))
    plain.add_message(reply)
    bundle = ContextAssembler(128_000).build(plain, "前缀")
    ids = {part.id for message in plain.messages for part in message.parts}
    check(ids <= bundle.visible_parts, "RECENT 里的原文标为可见")

    sealed = _session("ses_sealed", marker="SEALED")
    sealed_bundle = ContextAssembler(128_000).build(sealed, "前缀")
    sealed_part = sealed.messages[1].parts[1].id
    check(sealed_part not in sealed_bundle.visible_parts, "封存原文不在可见集")
    check(sealed.messages[-1].parts[0].id in sealed_bundle.visible_parts, "当前用户消息仍可见")


async def check_five_reads() -> None:
    """H04：同范围同版本五次读取，底层只取一次，不重复注入大段原文。"""
    session = _session("ses_five", marker="FIVE")
    before_full = 0
    before_tokens = 0
    for index in range(5):
        result = await _recall(session, invocation=f"ses/m/prt_b{index}", limit=120)
        check(not result.failed, f"基线第 {index + 1} 次读取成功：{result.output}")
        before_full += 1 if "FIVE 中心坐标与残基组成" in result.output else 0
        before_tokens += estimate_tokens(result.output)
    check(before_full == 5, "无缓存时五次都整段返回")

    cache = ReadCache()
    after_full = 0
    after_tokens = 0
    locators = 0
    for index in range(5):
        if index == 1:
            cache.set_visible({"prt_a0"})
        result = await _recall(
            session, cache=cache, invocation=f"ses/m/prt_a{index}", limit=120
        )
        check(not result.failed, f"缓存第 {index + 1} 次读取成功：{result.output}")
        full = "FIVE 中心坐标与残基组成" in result.output
        after_full += 1 if full else 0
        locators += 1 if result.meta.get("replay") == "locator" else 0
        after_tokens += estimate_tokens(result.output)
    stats = cache.stats()
    check(stats["loads"] == 1, f"五次只访问底层一次：{stats}")
    check(after_full == 1, f"只有第一次整段返回：{after_full}")
    check(locators == 4, f"后四次只给定位与摘要：{locators}")
    check(after_tokens < before_tokens // 2, f"重复注入显著减少：{before_tokens} → {after_tokens}")

    # 缺省与显式默认值等价：limit 省略 == 120，offset 省略 == 0，reasoning 省略 == false。
    cache2 = ReadCache()
    first = await _recall(session, cache=cache2, invocation="ses/m/prt_d1")
    second = await _recall(
        session,
        cache=cache2,
        invocation="ses/m/prt_d2",
        limit=120,
        offset=0,
        reasoning=False,
    )
    check(not first.failed and not second.failed, "缺省与显式调用都成功")
    check(cache2.stats()["loads"] == 1, f"等价参数共用一条缓存：{cache2.stats()}")


async def check_steps_and_sessions() -> None:
    """H05：同事件不同步骤分别读，跨会话同编号不串用。"""
    session = _session("ses_steps", marker="STEP")
    cache = ReadCache()
    one = await _recall(session, cache=cache, invocation="ses/m/prt_s1", step=1)
    two = await _recall(session, cache=cache, invocation="ses/m/prt_s2", step=2)
    check(not one.failed and not two.failed, "两步都读得到")
    check(one.output != two.output, "不同步骤内容不同")
    check("第 1 步" in one.output and "第 2 步" in two.output, "步骤标识正确")
    check(cache.stats()["loads"] == 2, f"不同步骤各取一次：{cache.stats()}")

    page0 = await _recall(
        session, cache=cache, invocation="ses/m/prt_p0", step=1, offset=0, limit=1
    )
    page1 = await _recall(
        session, cache=cache, invocation="ses/m/prt_p1", step=1, offset=1, limit=1
    )
    check(not page0.failed and not page1.failed, "分页两页都读得到")
    check(page0.output != page1.output, "换页结果不同")
    check(cache.stats()["loads"] == 4, f"换页各自取一次：{cache.stats()}")

    one_session = _session("ses_one", marker="ONE")
    two_session = _session("ses_two", marker="TWO")
    shared = ReadCache()
    one_result = await _recall(one_session, cache=shared, invocation="ses/one/prt")
    two_result = await _recall(two_session, cache=shared, invocation="ses/two/prt")
    check("ONE 中心坐标" in one_result.output, "第一个会话读到自己的原文")
    check("TWO 中心坐标" in two_result.output, "第二个会话读到自己的原文")
    check("TWO 中心坐标" not in one_result.output, "同编号不同会话不串用")
    check(shared.stats()["loads"] == 2, f"两个会话各取一次：{shared.stats()}")

    class _Manager:
        def __init__(self, target: Session) -> None:
            self.target = target

        def get_session(self, session_id: str) -> Session | None:
            return self.target if session_id == self.target.id else None

    explicit = await RecallEventTool(_Manager(two_session)).execute(
        {"event": "evt_0001", "step": 1, "session_id": "ses_two"},
        session=one_session,
        cache=shared,
        invocation="ses/one/prt_x",
    )
    check(not explicit.failed and "TWO 中心坐标" in explicit.output, "显式跨会话按指定会话读")
    implicit = await _recall(one_session, cache=shared, invocation="ses/one/prt_i")
    check("ONE 中心坐标" in implicit.output and "TWO" not in implicit.output, "不带 session_id 不隐式跨会话")


async def check_replay_and_refresh() -> None:
    """H06：压缩后从缓存重放正文；强制刷新重新取数；版本变化不复用。"""
    session = _session("ses_replay", marker="REPLAY")
    cache = ReadCache()
    first = await _recall(session, cache=cache, invocation="ses/m/prt_r1")
    check(not first.failed and "REPLAY 中心坐标" in first.output, "首次取回整段")

    cache.set_visible(frozenset())  # 模拟上下文压缩后原文不在上下文里
    replay = await _recall(session, cache=cache, invocation="ses/m/prt_r2")
    check(not replay.failed and "REPLAY 中心坐标" in replay.output, "压缩后仍能重放正文")
    check(replay.meta.get("replay") == "full", f"重放标记：{replay.meta}")
    check(cache.stats()["loads"] == 1, "重放不重新读底层")

    refreshed = await _recall(
        session, cache=cache, invocation="ses/m/prt_r3", refresh=True
    )
    check(not refreshed.failed and "REPLAY 中心坐标" in refreshed.output, "刷新重新取数")
    check(cache.stats()["loads"] == 2, f"刷新后底层再取一次：{cache.stats()}")

    session.events[0].summary += "（已更新）"
    updated = await _recall(
        session, cache=cache, invocation="ses/m/prt_r4", step=0
    )
    check(not updated.failed and "已更新" in updated.output, "版本变化后取到新内容")
    check(cache.stats()["loads"] == 3, f"换版本重新取数：{cache.stats()}")


async def check_permissions_and_failures() -> None:
    """H07：撤权、执行中撤权、淘汰、失败重试、并发取消、旧请求晚到。"""
    session = _session("ses_guard", marker="GUARD")
    cache = ReadCache()
    first = await _recall(session, cache=cache, invocation="ses/m/prt_g1")
    check(not first.failed, "撤权前正常读取")

    original = read_cache.tool_allowed
    read_cache.tool_allowed = lambda _session, _tool: False  # type: ignore[assignment]
    try:
        denied = await _recall(session, cache=cache, invocation="ses/m/prt_g2")
        check(denied.failed and "权限" in denied.output, f"撤权后不返还缓存：{denied.output}")
        check("GUARD 中心坐标" not in denied.output, "撤权结果不带正文")
    finally:
        read_cache.tool_allowed = original  # type: ignore[assignment]
    again = await _recall(session, cache=cache, invocation="ses/m/prt_g3")
    check(not again.failed and "GUARD 中心坐标" in again.output, "恢复权限后重新取数")
    check(cache.stats()["loads"] == 2, f"撤权后那次没有复用旧缓存：{cache.stats()}")

    # 执行中撤权：loader 返回时 valid 已为假，不写缓存、不返回正文。
    allowed = {"ok": True}
    released = ReadCache()
    async def slow() -> str:
        await asyncio.sleep(0.02)
        allowed["ok"] = False
        return "SECRET" * 50
    answer = await released.fetch(
        "k",
        version="v",
        loader=slow,
        valid=lambda: allowed["ok"],
        version_now=lambda: "v",
        where="demo",
        summary="s",
    )
    check(answer.denied and not answer.output, "执行中撤权不返回正文")
    check(released.stats()["stores"] == 0, "执行中撤权不写缓存")

    # 容量淘汰：只留一条，旧的那条下次必须重新取。
    small = ReadCache(limit=1)
    await _recall(session, cache=small, invocation="ses/m/prt_e1", step=1)
    await _recall(session, cache=small, invocation="ses/m/prt_e2", step=2)
    check(small.stats()["evictions"] >= 1, f"容量淘汰发生：{small.stats()}")
    await _recall(session, cache=small, invocation="ses/m/prt_e3", step=1)
    check(small.stats()["loads"] == 3, f"淘汰后重新取数：{small.stats()}")

    # 失败不缓存，下一次重试成功。
    failure = ReadCache()
    calls = {"n": 0}
    async def flaky() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("第一次失败")
        return "retry-ok" * 20
    try:
        await failure.fetch(
            "k",
            version="v",
            loader=flaky,
            valid=lambda: True,
            version_now=lambda: "v",
            where="demo",
            summary="s",
        )
    except RuntimeError:
        pass
    else:
        raise AssertionError("第一次失败应当抛出")
    check(failure.stats()["errors"] == 1 and failure.stats()["stores"] == 0, "失败不缓存")
    retried = await failure.fetch(
        "k",
        version="v",
        loader=flaky,
        valid=lambda: True,
        version_now=lambda: "v",
        where="demo",
        summary="s",
    )
    check(retried.output.startswith("retry-ok") and failure.stats()["loads"] == 1, "重试成功并缓存")

    # 单个等待者取消：另一个照常拿到结果。
    concurrent = ReadCache()
    started = asyncio.Event()
    async def wait_load() -> str:
        started.set()
        await asyncio.sleep(0.05)
        return "shared" * 20
    async def one():
        return await concurrent.fetch(
            "k",
            version="v",
            loader=wait_load,
            valid=lambda: True,
            version_now=lambda: "v",
            where="demo",
            summary="s",
        )
    first_task = asyncio.create_task(one())
    second_task = asyncio.create_task(one())
    await started.wait()
    first_task.cancel()
    try:
        await first_task
    except asyncio.CancelledError:
        pass
    other = await second_task
    check(other.output.startswith("shared") and concurrent.stats()["loads"] == 1, "单等待者取消不影响另一个")

    # 全部取消：加载任务停掉，不留下缓存。
    cancelled_cache = ReadCache()
    started = asyncio.Event()
    async def forever() -> str:
        started.set()
        await asyncio.sleep(1)
        return "never"
    async def wait_forever():
        return await cancelled_cache.fetch(
            "k",
            version="v",
            loader=forever,
            valid=lambda: True,
            version_now=lambda: "v",
            where="demo",
            summary="s",
        )
    t1 = asyncio.create_task(wait_forever())
    t2 = asyncio.create_task(wait_forever())
    await started.wait()
    t1.cancel(); t2.cancel()
    for task in (t1, t2):
        try:
            await task
        except asyncio.CancelledError:
            pass
    await asyncio.sleep(0.05)
    check(cancelled_cache.stats()["cancelled"] == 1, "全部取消会停掉加载任务")
    check(not cancelled_cache._entries, "全部取消不留下缓存")

    # 旧请求晚到：加载期间版本变了，旧结果不写缓存、不冒充新版本。
    late = ReadCache()
    current = {"v": "v1"}
    async def old_load() -> str:
        await asyncio.sleep(0.03)
        current["v"] = "v2"
        return "old" * 20
    stale = await late.fetch(
        "k",
        version="v1",
        loader=old_load,
        valid=lambda: True,
        version_now=lambda: current["v"],
        where="demo",
        summary="s",
    )
    check(stale.stale, "旧请求晚到标为过期")
    check(not late._entries, "旧请求不写缓存")
    current["v"] = "v2"
    fresh = await late.fetch(
        "k",
        version="v2",
        loader=lambda: asyncio.sleep(0, result="new" * 20),
        valid=lambda: True,
        version_now=lambda: current["v"],
        where="demo",
        summary="s",
    )
    check(fresh.output.startswith("new") and late.stats()["loads"] == 1, "新版本正常取数")


async def check_read_turn() -> None:
    """read_turn 与 recall_event 共享同一套缓存语义：步骤、分页、刷新、撤权。"""
    session = _session("ses_turn", marker="TURN")
    cache = ReadCache()
    first = await ReadTurnTool().execute(
        {"step": 2}, session=session, cache=cache, invocation="ses/m/prt_t1"
    )
    check(not first.failed and "TURN 中心坐标" in first.output, "read_turn 取回整步原文")
    cache.set_visible({"prt_t1"})
    second = await ReadTurnTool().execute(
        {"step": 2}, session=session, cache=cache, invocation="ses/m/prt_t2"
    )
    check(second.meta.get("replay") == "locator" and "TURN 中心坐标" not in second.output, "同一步只给定位")
    check(cache.stats()["loads"] == 1, f"read_turn 同一步只取一次：{cache.stats()}")

    other = await ReadTurnTool().execute(
        {"step": 1}, session=session, cache=cache, invocation="ses/m/prt_t3"
    )
    check(not other.failed and "TURN 中心坐标" not in other.output, "换一步不串内容")
    check(cache.stats()["loads"] == 2, "不同步骤各取一次")

    refreshed = await ReadTurnTool().execute(
        {"step": 2, "refresh": True}, session=session, cache=cache, invocation="ses/m/prt_t4"
    )
    check(refreshed.meta.get("replay") == "full" and cache.stats()["loads"] == 3, "read_turn 刷新重新取数")

    original = read_cache.tool_allowed
    read_cache.tool_allowed = lambda _session, _tool: False  # type: ignore[assignment]
    try:
        denied = await ReadTurnTool().execute(
            {"step": 2}, session=session, cache=cache, invocation="ses/m/prt_t5"
        )
    finally:
        read_cache.tool_allowed = original  # type: ignore[assignment]
    check(denied.failed and "权限" in denied.output, "read_turn 撤权不返还缓存")


def check_versions_and_keys() -> None:
    """版本只算元数据；请求键把调用方、目标、任务、权限、工具与参数分开。"""
    session = _session("ses_version", marker="VER")
    event = session.events[0]
    before = event_version(event)
    event.summary += "（更新）"
    after = event_version(event)
    check(before != after, "事件摘要变化改变版本")

    events_before = events_version(session)
    session.events.append(
        Event(id="evt_0002", title="第二个", summary="s", cut_message=3, topic_index=2)
    )
    check(events_before != events_version(session), "追加事件改变事件层版本")

    step_before = step_version(session, 1, 1, 2)
    session.add_message(Message(role="user", session_id=session.id))
    check(step_before == step_version(session, 1, 1, 2), "追加消息不改变旧步骤版本")
    ids = range_part_ids(session, (1, 1), (1, 3))
    check(len(ids) == 2, f"区间覆盖两个 Part：{ids}")

    base = dict(
        caller_id="ses_a",
        target_id="ses_b",
        task_id="task",
        attempt=1,
        auth=("read_turn",),
        tool="read_turn",
        params={"step": 1, "offset": 0, "limit": 10},
    )
    key = request_key(**base)
    for changed in (
        {**base, "caller_id": "ses_c"},
        {**base, "target_id": "ses_c"},
        {**base, "task_id": "task2"},
        {**base, "attempt": 2},
        {**base, "auth": ("read_turn", "recall_event")},
        {**base, "tool": "recall_event"},
        {**base, "params": {"step": 2, "offset": 0, "limit": 10}},
    ):
        check(request_key(**changed) != key, f"不同隔离维度不共用键：{changed}")


def check_turn_record() -> None:
    """回读事实只记来源、范围与命中，不写历史正文。"""
    record = TurnRecord(turn_id="t", message_id="m", started_at=0, user_text="q")
    record.add_read(
        ReadRecord(
            tool="recall_event",
            scope="evt_0001 第 1 步",
            version="v1",
            outcome="hit",
            replay="locator",
        )
    )
    facts = record.render_facts()
    check("回读：1 次，命中 1 次，定位 1 次" in facts, f"回读事实进清单：{facts}")
    check("evt_0001 第 1 步" not in facts, "回读清单不抄范围外的正文")
    check(record.reads[0].tool == "recall_event", "来源可追溯")

    class _Holder:
        turn_record = record

    AgentLoop._record_read(
        _Holder(),
        {
            "scope": "read_turn step 2（第 0 行起）",
            "version": "v2",
            "outcome": "miss",
            "replay": "full",
            "reason": "",
        },
    )
    check(len(record.reads) == 2 and record.reads[1].tool == "read_turn", "循环层把回执写进本轮事实")


async def main() -> None:
    check_prompt_and_tools()
    check_event_block()
    check_prior_answer()
    check_new_topic_and_followup()
    check_visible_parts()
    await check_five_reads()
    await check_steps_and_sessions()
    await check_replay_and_refresh()
    await check_permissions_and_failures()
    await check_read_turn()
    check_versions_and_keys()
    check_turn_record()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"- {label}")
