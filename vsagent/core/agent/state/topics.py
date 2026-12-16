"""主题视图模型：把会话原文与事件记录折成界面上的一张张主题卡。

网页端画的是同一套三层结构（主题 → 步 → 工具），边界都取 `Event.cut` 的
(消息, Part) 位置，与装配器读的是同一组数，所以卡片上的分段不会与上下文里
发出去的那一段对不上。

这里只做纯计算：不 import textual、不写盘、不改事件。封存由内核决定，
展开与折叠由界面自己记，两边互不写回。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from vsagent.core import live
from vsagent.core.models import Event, Message, PartType, Session, Step, ToolStatus

from vsagent.core.agent.state.event_log import step_from_parts, steps_from_messages

Position = tuple[int, int]


def position_key(position: Position) -> str:
    """位置当主题的键。

    用位置而不是事件 id：主题封存时 id 才会出现，而界面在封存之前就已经把它画出来了。
    位置在整个会话里不变，用户展开过的那个主题不会因为封存换一个键、把状态丢掉。
    """
    return f"{position[0]}:{position[1]}"


@dataclass
class TopicView:
    """界面要的一个主题：边界、计数器、结论，加未封存那一份的实时状态。"""

    key: str
    index: int
    title: str
    status: str
    start: Position
    end: Position
    steps: list[Step] = field(default_factory=list)
    summary: str = ""
    tools: list[str] = field(default_factory=list)
    calls: int = 0
    artifacts: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    sealed: bool = True
    degraded: bool = False
    # 只有未封存的那个有：`live.snapshot` 的 current，用来写「正在运行 dock」。
    current: dict[str, Any] | None = None
    # 只对运行中的尾部有值：这一轮的工具已经出现在原文里，但这一步还没记成步。
    # 它不放进 `steps`：步数与调用数仍按已记下的那些算，界面按键原地换数据。
    live_step: Step | None = None

    def contains(self, position: Position) -> bool:
        """这个位置属不属于本主题。位置全序，比较两个端点就够。"""
        return self.start <= position < self.end


def step_seconds(messages: list[Message], step: Step) -> float:
    """这一步从 `STEP_START` 到下一步开始（或消息末尾）的秒数。

    口径与网页端一致：含模型生成与工具执行。工具自己没有记起止时间，
    硬把模型等待算成工具耗时会让「哪个工具慢」这件事看起来有数据支撑。
    """
    if step.message_index < 0 or step.message_index >= len(messages):
        return 0.0
    message = messages[step.message_index]
    begin = 0.0
    for part in message.parts[: step.part_start + 1]:
        if part.type is PartType.STEP_START:
            begin = part.timestamp
    if not begin:
        return 0.0
    stop = 0.0
    for part in message.parts[step.part_start + 1 :]:
        if part.type is PartType.STEP_START:
            stop = part.timestamp
            break
    if not stop and message.parts:
        stop = message.parts[-1].timestamp
    return max(0.0, stop - begin)


def step_status(messages: list[Message], step: Step) -> str:
    """这一步现在是什么状态。

    失败的排在最前：一步里前面的工具失败了、后面的还在跑，这一行按失败算，
    与主题头「失败那句话放在最前面」同一个理由。等待排在执行之前：有工具卡在
    确认上时，整步对外表现为在等答复。

    只读 Part 上已经算好的 `tool_status`，不看 `Step.issues`：那一项要等这一步
    记下来才有，而运行中的那一步还没记。
    """
    if step.message_index < 0 or step.message_index >= len(messages):
        return "completed"
    parts = messages[step.message_index].parts[step.part_start : step.part_end]
    statuses = [part.tool_status for part in parts if part.type is PartType.TOOL]
    if any(status is ToolStatus.FAILED for status in statuses):
        return "failed"
    if any(status is ToolStatus.AWAITING for status in statuses):
        return "waiting"
    if any(status is ToolStatus.RUNNING for status in statuses):
        return "running"
    if any(status is ToolStatus.PENDING for status in statuses):
        return "pending"
    return "completed"


def _live_step(session: Session, start: Position, recorded: list[Step]) -> Step | None:
    """最后一条 assistant 消息里还没记成步的那一段。

    工具一开始执行，Part 就已经在原文里，而步要等这一段跑完才记下来。界面要显示
    「第 3 步正在运行」，只能从 Part 现场折一条。位置取法与 `loop._record_step`
    一致（第一个与最后一个工具的格号），记成步前后键不变，同一行原地换数据。
    """
    if not session.messages:
        return None
    index = len(session.messages) - 1
    message = session.messages[index]
    if message.role != "assistant":
        return None
    begin = None
    for position in range(len(message.parts) - 1, -1, -1):
        if message.parts[position].type is PartType.STEP_START:
            begin = position
            break
    if begin is None or (index, begin) < start:
        return None
    positions = [
        position
        for position in range(begin, len(message.parts))
        if message.parts[position].type is PartType.TOOL
        and message.parts[position].tool_name
    ]
    if not positions:
        return None
    key = (index, positions[0])
    if any((step.message_index, step.part_start) == key for step in recorded):
        return None
    return step_from_parts(
        len(recorded) + 1,
        [message.parts[position] for position in positions],
        index,
        positions[0],
        positions[-1] + 1,
    )


def sealed_topic_views(
    events: list[Event],
    start_index: int = 0,
    start: Position = (0, 0),
) -> tuple[list[TopicView], Position]:
    """只把新封存的事件折成主题视图，供增量缓存接在旧结果后面。"""
    views: list[TopicView] = []
    cursor = start
    for event in events[start_index:]:
        views.append(
            TopicView(
                key=position_key(cursor),
                index=event.topic_index,
                title=event.title,
                status=event.status,
                start=cursor,
                end=event.cut,
                steps=list(event.steps),
                summary=event.summary,
                tools=event.actions,
                calls=sum(len(step.tools) for step in event.steps),
                artifacts=event.artifacts,
                issues=event.issues,
                sealed=True,
                degraded=event.degraded,
            )
        )
        cursor = event.cut
    return views, cursor


def tail_topic_view(
    session: Session, start: Position, *, running: bool
) -> TopicView | None:
    """从最后一个切点到会话末尾的未封存主题；没有可画内容时返回 None。"""
    end: Position = (len(session.messages), 0)
    if not _has_parts(session.messages, start, end):
        return None
    return _tail_view(session, start, end, running=running)


def topic_views(session: Session, *, running: bool) -> list[TopicView]:
    """按顺序列出全部主题，末尾带上还没封存的那一个。

    已封存的直接来自 `session.events`；尾部从最后一个切点算到会话末尾。
    边界连续覆盖，所以相邻两个主题不会重叠，也不会留缝。
    """
    views, start = sealed_topic_views(session.events)
    tail = tail_topic_view(session, start, running=running)
    if tail is not None:
        views.append(tail)
    return views


def _has_parts(messages: list[Message], start: Position, end: Position) -> bool:
    """这一段里有没有可画的东西。空主题不画头，免得新会话一进来就多一行空标题。"""
    first = max(0, start[0])
    for index in range(first, min(end[0], len(messages) - 1) + 1):
        message = messages[index]
        low = start[1] if index == start[0] else 0
        high = end[1] if index == end[0] else len(message.parts)
        if high <= low:
            continue
        if message.parts[low:high]:
            return True
    return False


def _stopped_status(session: Session, steps: list[Step]) -> str:
    """一轮停下来之后这一段的结局。

    会话状态先说：用户按停的那一轮写的是 `cancelled`，它在封存之前也要画成中断，
    否则界面上只剩一个「未封存」，事后分不出这是被停下的还是进程断掉的。
    其次看最后一步：停在失败上就算这一段没有做成，与 `Event.status` 同一口径。
    """
    if session.status == "cancelled":
        return "interrupted"
    if session.status == "failed":
        return "failed"
    if steps and steps[-1].issues:
        return "failed"
    return "unsealed" if steps else "completed"


def _tail_view(session: Session, start: Position, end: Position, *, running: bool) -> TopicView:
    """还没封存的那一段。

    跑着的时候用 `pending_steps`：那是每一步当场折出来的，零请求。停下之后一律按
    原文里的 Part 回填——停下那一刻还在跑的那一步没记成步，只看 `pending_steps`
    会把它从流水里漏掉，而它下面那几张工具卡还在画面上，那一行也就一直停在最后
    一次的字形上。回填与 `record_step` 读的是同一批 Part，内容与键都一致。

    不跑的时候还要把状态写成「未封存」这类结局：画成「进行中」等于告诉用户还在跑，
    而那个循环已经不在了。
    """
    steps = (
        list(session.pending_steps)
        if running
        else steps_from_messages(session, start, end)
    )
    snapshot = live.snapshot(session, running=running)
    current = snapshot.get("current") if running else None
    if running:
        # 运行中按快照取：它把还没记成步的那一轮工具调用也数了进去。
        tools = list(snapshot.get("tools") or [])
        calls = int(snapshot.get("calls") or 0)
    else:
        # 不跑的时候按回填出来的流水数。快照里的那份来自 `pending_steps`，
        # 重启之后是空的，拿它会把「3 步」与「0 个工具」写在同一行。
        tools = []
        calls = 0
        for step in steps:
            calls += len(step.tools)
            for name in step.tools:
                if name not in tools:
                    tools.append(name)
    artifacts: list[str] = []
    issues: list[str] = []
    for step in steps:
        for item in step.artifacts:
            if item not in artifacts:
                artifacts.append(item)
        for item in step.issues:
            if item not in issues:
                issues.append(item)
    return TopicView(
        key=position_key(start),
        index=len(session.events) + 1,
        title=session.topic_title,
        # 纯聊天的一轮没有流水，轮末也不封存；它已经说完了，画成「未封存」会让人
        # 去找一个不存在的记录。有步却没在跑的，才是进程断在一轮中间。
        status="running" if running else _stopped_status(session, steps),
        start=start,
        end=end,
        steps=steps,
        tools=tools,
        calls=calls,
        artifacts=artifacts,
        issues=issues,
        sealed=False,
        current=current,
        live_step=_live_step(session, start, steps) if running else None,
    )
