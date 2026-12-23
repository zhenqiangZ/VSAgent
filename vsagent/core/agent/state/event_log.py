"""事件层：把工作记成「一个主题的 Step 流水」，原文按位置让位。

三层组织：

    Topic  —— 一个独立主题，运行中持续累积 Step
    Step   —— 一次模型往返加它的工具调用，内核每步自动记
    Event  —— 一个主题封存后的记录：标题、结论、交接、流水

**关键约定**：封存的边界是**位置** `(message_index, part_index)`，不是消息下标。
一条 assistant 消息装着一整轮的所有往返，按消息切不出轮中途的主题边界；
按位置切既切得动，也不会把一次工具调用与它的结果分到两边。

封存之后，这条位置之前的原文不再随请求发出，只留摘要。原文一条不删：
`Step` 上的 `message_index` / `part_start` / `part_end` 就是取回它的地址。

三条规则，写在这里也写在文档里（`docs/design.md` §4.3）：

1. **连续覆盖**。后一条事件的切点接着前一条，中间没有缝——有缝就意味着那一段
   原文既不在事件里也不在 RECENT 里，内容无声消失，而上下文看起来完全正常。
2. **边界不切正在写的步**。封存只收已经记下来的步；正在执行的那一步留在 RECENT。
3. **记录不花请求**。Step 全部由本地从 Part 拼装（工具名、参数、状态、handle），
   不读 reasoning、不请模型写 intent。主题的标题与结论模型顺手给
   （`close_topic`），不给就本地拼一份，标 `degraded=True`。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from vsagent.core.models import (EVENT_KINDS, STEP_INTENT_MAX, STEP_RESULT_MAX, Event, Part,
                      PartType, Session, Step, ToolStatus)
from vsagent.core.agent.roles.prompt import estimate_tokens
from vsagent.core.agent.tools import Tool, ToolResult, ToolSpec
from vsagent.core.text import one_line as _short

# 标题、结论、交接的长度上限。**代码里截**，不只写在提示词里：
# 模型不会每次都照做，而这几段进的是每步都要发的索引。
EVENT_TITLE_MAX = 40
EVENT_SUMMARY_MAX = 1000
EVENT_HANDOFF_MAX = 200
EVENT_LIMITS_MAX = 400
EVENT_OPEN_ISSUES_MAX = 8
EVENT_METRIC_MAX = 6
_EVENT_METRIC = re.compile(
    r"(?:[A-Za-z_][\w-]{0,20}\s*[=:：]\s*-?\d+(?:\.\d+)?%?)"
    r"|(?:\d+(?:\.\d+)?\s*(?:kcal/mol|%|个|条|项|步))"
)
_PATH_SUFFIXES = (
    ".md", ".json", ".csv", ".pdb", ".sdf", ".mol2", ".pkl", ".pt",
    ".toml", ".txt", ".html", ".png", ".jpg", ".svg", ".yaml", ".yml",
)
# 答复承接块的长度上限（字符）。封存后下一段只能看到这一段，
# 太长会把每一步的 TASK 层撑大；太短则开头结论或结尾待决事项会被截掉，
# 所以超限时保留头尾、丢掉中段。
REPLY_CARRY_MAX = 1200
# 会话标题比主题标题短：它要挤进左栏与状态栏，写成长句两边都会被截。
SESSION_TITLE_MAX = 20
# 本地标题里最多拼几段用户诉求。两段够看出「从哪做到哪」，再多就把标题
# 变成一份清单；超出的用「等 N 段」交代，不假装没发生。
TITLE_ASKS = 2
# `recall_event` 一次最多铺多少行原文。
EVENT_RECALL_LIMIT = 120
# 一次召回的 token 预算。行数只是分页手段：中文一行几十个字，
# 120 行能有上万 token，按行限制挡不住。
EVENT_RECALL_MAX_TOKENS = 4000
# 单个主题的原文估算上限。一轮跑了三十步的情况靠它切开：
# 不切的话一个主题会一直长到把 RECENT 撑满，而流水是「一个主题」的粒度，
# 太长就退化成第二份逐条列表。120K 是 §4.8 的成本表里定下的。
TOPIC_SOFT_LIMIT = 120_000
# 记账工具的名字。它不进流水，也不该算成一步：写进去只会让「第 3 步」
# 那一行变成「close_topic」，而它封的正是它前面那几步。
ACCOUNTING_TOOLS = ("close_topic",)


@dataclass
class EventRuntime:
    """记录事件时要用到的运行时。

    与登记表、任务状态一样由内核注入，工具自己不持有会话：
    事件是**当前会话**的一部分，会话一换，工具手上的那份就该跟着换。

    **没有 `summarize`**：标题与结论由模型随调用一起给。封存的位置是模型自己
    选的，那一段的内容它刚刚看过，另起一次请求让它「再读一遍原文写摘要」
    只是把同一份上下文发两遍，还多等一个往返。
    """

    session: Session


def event_boundary(session: Session, index: int) -> int:
    """事件能封存到哪条消息（不含）。

    排掉当前位置之后，再往前跳过连续的 user 消息：那些是「用户刚说的话」，
    是下一步的输入，收进事件就等于把这一步的题目收走了。
    """
    end = max(0, min(index, len(session.messages)))
    while end > 0 and session.messages[end - 1].role == "user":
        end -= 1
    return end


def turn_has_text(session: Session) -> bool:
    """本轮是否已经给用户写过正文。

    一轮的所有步都追加在最后一条 assistant 消息上，上一轮的正文不在这条里。
    `close_topic` 用它区分「答复前记账」与「答复后封存」：答复前封存会把
    依据从下一步的上下文里拿走，答案就只剩摘要里的几个字。
    """
    if not session.messages:
        return False
    message = session.messages[-1]
    if message.role != "assistant":
        return False
    return any(
        part.type is PartType.TEXT and (part.text or "").strip()
        for part in message.parts
    )


def _clamp(session: Session, position: tuple[int, int]) -> tuple[int, int]:
    """把位置夹到「消息范围内」。越界的部分按末尾处理。"""
    limit = len(session.messages)
    if position[0] < 0:
        return (0, 0)
    if position[0] > limit:
        return (limit, 0)
    if position[0] == limit:
        return (limit, 0)
    return (position[0], max(0, position[1]))


def _user_texts(session: Session, start: tuple[int, int], end: tuple[int, int]) -> list[str]:
    """这一段里每一句用户原话，按顺序。

    标题要描述**整段**，不是只描述开头。事件一合并就会跨过好几句诉求，
    只取第一句的话，后几句做的事在索引里一个字都不留（实测：合并到 12 条
    消息、10 个工具时，标题还写着第 1 句）。

    逐字重复的句子只算一句：用户连着说三次「继续」时，标题里出现三个「继续」
    既占地方又不提供信息。
    """
    texts: list[str] = []
    first = max(0, start[0])
    last = min(end[0], len(session.messages) - 1)
    for index in range(first, last + 1):
        message = session.messages[index]
        if message.role != "user":
            continue
        low = start[1] if index == start[0] else 0
        high = end[1] if index == end[0] else len(message.parts)
        for part in message.parts[low:high]:
            if part.type is PartType.TEXT and part.text.strip():
                flat = " ".join(part.text.split())
                if flat and flat not in texts:
                    texts.append(flat)
    return texts


def _fit_title(text: str, suffix: str = "") -> str:
    """按标题上限裁 `text`，`suffix`（「等 N 段」）优先保住。

    先拼再截会把后缀截掉，读者就看不出这条事件到底覆盖了几段。
    """
    room = EVENT_TITLE_MAX - len(suffix)
    if len(text) > room:
        text = text[: max(1, room - 1)] + "…"
    return text + suffix


# 工具返回的读数里，这三个键装的是产物引用。步的流水与工具卡上的产物行
# 都从这里取：各写一份的话，一处认 `run_id`、另一处只认 `handle`，
# 同一张卡与它那一步会给出不同的产物。
ARTIFACT_META_KEYS = ("handle", "ref", "run_id")


def artifact_refs(meta: Any) -> list[str]:
    """工具返回的结构化读数里的产物引用，去重且保序。"""
    if not isinstance(meta, dict):
        return []
    refs: list[str] = []
    for key in ARTIFACT_META_KEYS:
        value = meta.get(key)
        text = value.strip() if isinstance(value, str) else ""
        if text and text not in refs:
            refs.append(text)
    return refs


def _arg_text(value: Any) -> str:
    """把一个参数压成一句可读的短文本。

    只取前几项：`tool_input` 里偶尔会有几十个键的字典（`write_run` 的 meta），
    全铺出来这一行就没法看了。取前三个已经够认出「这一步在做什么」。
    """
    if isinstance(value, str):
        text = value
    elif isinstance(value, bool) or isinstance(value, (int, float)):
        text = str(value)
    elif isinstance(value, dict):
        text = "、".join(f"{key}={_arg_text(item)}" for key, item in list(value.items())[:3])
    elif isinstance(value, (list, tuple)):
        text = "、".join(_arg_text(item) for item in list(value)[:3])
    else:
        text = str(value)
    return _short(text, STEP_RESULT_MAX)


def task_tags(session: Session) -> tuple[str, str]:
    """这一步属于哪次任务：`(战役号, 这个 Agent 的运行号)`。

    战役号取会话上的 `campaign_id`；没有战役时退回运行号。子 Agent 的运行号
    写在 `task_id` 上，根会话为空。读不到就返回空串，不猜。
    """
    campaign = str(getattr(session, "campaign_id", "") or "")
    own = str(getattr(session, "task_id", "") or "")
    return (campaign or own, own)


def step_from_parts(
    seq: int,
    parts: list[Part],
    message_index: int,
    part_start: int = 0,
    part_end: int = 0,
    *,
    task_id: str = "",
    agent_task_id: str = "",
) -> Step | None:
    """把一次模型往返里的工具 Part 折成一条 Step。不调模型、不读 reasoning。

    这些都是**已经算好的**：`tool_name` / `tool_input` / `tool_status` /
    `tool_meta` 都在 Part 上，纯本地拼装。失败项留在流水里而不是单独一个
    `issues` 列表——「第 1 步失败了，所以第 2 步换了个做法」这个因果只有并排
    才看得出来（§4.5 第 2 条）。
    """
    tools: list[str] = []
    args: list[str] = []
    artifacts: list[str] = []
    issues: list[str] = []
    results: list[str] = []

    def remember(item: str) -> None:
        if item and item not in artifacts:
            artifacts.append(item)

    for part in parts:
        if part.type is PartType.FILE and part.file_path:
            remember(part.file_path)
            continue
        if part.type is PartType.PATCH and part.text:
            remember(part.text)
            continue
        if part.type is not PartType.TOOL or not part.tool_name:
            continue
        if part.tool_name in ACCOUNTING_TOOLS:
            continue
        tools.append(part.tool_name)
        given = part.tool_input if isinstance(part.tool_input, dict) else {}
        rendered = "、".join(f"{key}={_arg_text(item)}" for key, item in list(given.items())[:3])
        args.append(f"{part.tool_name}({rendered})" if rendered else part.tool_name)
        meta = part.tool_meta if isinstance(part.tool_meta, dict) else {}
        for value in artifact_refs(meta):
            remember(value)
        head = _short(part.tool_output, STEP_RESULT_MAX)
        if part.tool_status is ToolStatus.FAILED:
            issues.append(head or "没有写明原因")
            results.append(f"失败：{head or '没有写明原因'}")
        else:
            results.append(f"成功：{head or '（没有输出）'}")

    if not tools:
        return None
    intent = _short(" + ".join(args), STEP_INTENT_MAX)
    result = _short("；".join(dict.fromkeys(results)), STEP_RESULT_MAX)
    if artifacts:
        result = _short(f"{result} → {'、'.join(artifacts[:3])}", STEP_RESULT_MAX + 60)
    return Step(
        seq=seq,
        intent=intent,
        tools=tools,
        args=args,
        result=result,
        artifacts=artifacts,
        issues=issues,
        message_index=message_index,
        part_start=part_start,
        part_end=part_end,
        task_id=task_id,
        agent_task_id=agent_task_id,
    )


def _segment_calls(message: Any, begin: int, stop: int) -> tuple[list[Part], list[int]]:
    """一段里的工具 Part 与它们在消息里的位置。"""
    calls: list[Part] = []
    positions: list[int] = []
    for offset, part in enumerate(message.parts[begin:stop]):
        if part.type is PartType.TOOL and part.tool_name:
            calls.append(part)
            positions.append(begin + offset)
    return calls, positions


def steps_from_messages(
    session: Session, start: tuple[int, int], end: tuple[int, int]
) -> list[Step]:
    """从会话原文里回填流水：这一段里**每一次模型往返**折成一步。

    什么时候用：这一段的 Step 没记下来（进程重启、或者这段没有逐步记账）。
    读的就是 Part，所以回填出来的流水与当场记的那份形状一致。

    **必须按 `STEP_START` 分段**：一条 assistant 消息装着一整轮的所有往返，
    整条折成一步会把「第 1 步读了文件、第 2 步才改它」压成一行。
    """
    from vsagent.core.agent.planning.context import step_segments

    steps: list[Step] = []
    task_id, agent_task_id = task_tags(session)
    first = max(0, start[0])
    last = min(end[0], len(session.messages) - 1)
    for index in range(first, last + 1):
        message = session.messages[index]
        if message.role != "assistant":
            continue
        for begin, stop in step_segments(message):
            if (index, begin) < start or (index, begin) >= end:
                continue
            calls, positions = _segment_calls(message, begin, stop)
            if not calls:
                continue
            step = step_from_parts(
                len(steps) + 1,
                calls,
                index,
                min(positions),
                max(positions) + 1,
                task_id=task_id,
                agent_task_id=agent_task_id,
            )
            if step is not None:
                steps.append(step)
    return steps


def record_step(
    session: Session,
    *,
    step_no: int,
    parts: list[Part],
    message_index: int,
    part_start: int = 0,
    part_end: int = 0,
) -> Step | None:
    """把这一步的 Part 折成一条 Step，挂到当前主题上。零请求。

    只在内存里累积：每步都重写整份 `state.toml` 不值（一次会话几十步），
    而丢几步可以接受——原文还在 RECENT 里，最坏是这一主题少几行流水。
    """
    task_id, agent_task_id = task_tags(session)
    step = step_from_parts(
        step_no,
        parts,
        message_index,
        part_start,
        part_end,
        task_id=task_id,
        agent_task_id=agent_task_id,
    )
    if step is None:
        return None
    session.pending_steps.append(step)
    session.touch()
    return step


def topic_start(session: Session) -> tuple[int, int]:
    """当前主题从哪个位置开始。

    有事件时接着上一条的切点；还没有事件时从摘要覆盖到的地方起——
    摘要替代的那一段同样不再进 RECENT。
    """
    if session.events:
        return session.event_cut
    return (session.summary_upto, 0)


def _position_tokens(session: Session, start: tuple[int, int], end: tuple[int, int]) -> int:
    """一段原文的估算 token。软预算与「已归档多少」都读它。"""
    total = 0
    first = max(0, start[0])
    last = min(end[0], len(session.messages) - 1)
    for index in range(first, last + 1):
        message = session.messages[index]
        low = start[1] if index == start[0] else 0
        high = end[1] if index == end[0] else len(message.parts)
        for part in message.parts[low:high]:
            total += estimate_tokens(part.text or "")
            if part.tool_output:
                total += estimate_tokens(part.tool_output)
    return total


def open_tokens(session: Session) -> int:
    """当前这个还没封存的主题已经有多长（估算）。"""
    return _position_tokens(session, topic_start(session), (len(session.messages), 0))


def _usable_ask(text: str) -> bool:
    """用户原话能不能当标题。

    「A」「继续」「ok」这类回复没有信息量，拿来当标题等于没起名字。
    判据是长度与内容：至少四个字符，并且含汉字或由两个以上的词组成。
    """
    value = " ".join(text.split())
    if value.startswith("[子 agent 任务]"):
        return False
    if len(value) < 4:
        return False
    if any("\u4e00" <= char <= "\u9fff" for char in value):
        return True
    return len(value.split()) >= 2


# 本地标题里给工具用的中文名。表里没有的保留原名：宁可露出一个陌生英文名，
# 也不要把「调用了什么」写成一句猜出来的中文。
_TOOL_LABELS = {
    "open_viewer": "查看结构",
    "survey_structures": "结构全景",
    "fetch_structure": "取回结构",
    "target_lookup": "查靶点",
    "detect_pockets": "找口袋",
    "define_pocket": "定口袋",
    "prepare_receptor": "准备受体",
    "prepare_ligands": "准备配体",
    "dock": "对接",
    "score_affinity": "亲和力打分",
    "rank_candidates": "候选排名",
    "hypothesis": "记录假设",
    "task": "更新任务",
    "write_run": "写运行目录",
    "record_view_page": "登记视图页",
    "write": "写文件",
    "read": "读文件",
    "bash": "运行命令",
    "search_literature": "检索文献",
    "search_web": "检索网页",
    "search_corpus": "检索语料",
    "target_profile": "查靶点档案",
    "search_pocket_information": "查口袋情报",
    "literature": "文献检索与阅读",
    "web": "网页检索与抓取",
    "corpus": "本地语料",
    "chembl": "ChEMBL 检索",
    "pubchem": "PubChem 检索",
    "load_structure": "装载结构",
    "compare_pockets": "比较口袋",
    "screen": "筛选与排序",
    "sar": "构效关系",
    "pose": "位姿分析",
    "submit_dossier": "提交调研档案",
}

# 产物名尾部的随机编号，例如 `P03452-survey-565a0ec1` 的 `-565a0ec1`。
_HANDLE_SUFFIX = re.compile(r"-[0-9a-f]{8}$")
# 这些是内部 handle，不是给人看的名字。
_HANDLE_PREFIXES = ("artifact#", "receptor#", "ligandset#", "pocket#", "run#")


def _artifact_label(name: str) -> str:
    """产物名能不能当标题：去掉尾部编号，handle 一律不要。"""
    value = name.strip()
    if not value or value.startswith(_HANDLE_PREFIXES):
        return ""
    value = _HANDLE_SUFFIX.sub("", value)
    if not value or re.fullmatch(r"[0-9a-f]{8}", value):
        return ""
    return value


def _local_title(session: Session, start: tuple[int, int], end: tuple[int, int], steps: list[Step]) -> str:
    """本地拼标题：有可用的用户原话就用原话，否则用工具的中文名，再否则报步数。

    「用户要什么」比「用了什么工具」更能说明这一段在干什么，但只在这一句
    真的有内容时成立。实测单字回复会把三条主题都起成「A」，所以先过
    `_usable_ask`。

    没有原话时**不再优先用产物名**：`ses_0028` 的主题被起成
    「P03452-survey-565a0ec1、open_viewer」，把内部编号与英文工具名端给了用户。
    工具名有一张中文标签表；产物只在去掉尾部编号、且不是 `artifact#` 这类
    handle 时才用。
    """
    asks = [text for text in _user_texts(session, start, end) if _usable_ask(text)]
    if asks:
        return _fit_title(
            "／".join(asks[:TITLE_ASKS]),
            f" 等 {len(asks)} 段" if len(asks) > TITLE_ASKS else "",
        )
    goal = session.task_state.goal.strip()
    if session.parent_id and _usable_ask(goal):
        return _fit_title(goal)
    actions: list[str] = []
    for step in steps:
        for name in step.tools:
            if name not in actions:
                actions.append(name)
    if actions:
        labels = [_TOOL_LABELS.get(name, name) for name in actions]
        suffix = "" if len(labels) <= 2 else f" 等 {len(labels)} 个"
        return _fit_title("、".join(labels[:2]), suffix)
    artifacts: list[str] = []
    for step in steps:
        for item in step.artifacts:
            if item not in artifacts:
                artifacts.append(item)
    readable = [label for label in (_artifact_label(item) for item in artifacts) if label]
    if readable:
        return _fit_title(readable[0], "")
    return f"过程记录（{len(steps)} 步）"


def _local_summary(steps: list[Step], start: tuple[int, int], end: tuple[int, int]) -> str:
    """本地拼结论：「N 步，产物 K 个，未决 J 项」。

    顺序是「最不能丢的在前」：产物与未决是下一步真的要用到的东西。
    工具名不进结论——流水里本来就有，结论的位置留给产物、数字与失败原因。
    """
    if not steps:
        return f"覆盖第 {start[0] + 1}–{end[0]} 条消息"
    artifacts: list[str] = []
    issues: list[str] = []
    for step in steps:
        for item in step.artifacts:
            if item not in artifacts:
                artifacts.append(item)
        for item in step.issues:
            if item not in issues:
                issues.append(item)
    pieces = [f"{len(steps)} 步"]
    if artifacts:
        pieces.append("产物 " + "、".join(artifacts[:5]))
    if issues:
        pieces.append("未决 " + "；".join(issues[:3]))
    if not artifacts and not issues and steps[-1].result:
        pieces.append(steps[-1].result[:STEP_RESULT_MAX])
    return "；".join(pieces)[:EVENT_SUMMARY_MAX]


def _carry_text(text: str) -> str:
    """把答复压到承接块上限：保留开头结论与结尾待决事项，丢掉中段。"""
    text = text.strip()
    if len(text) <= REPLY_CARRY_MAX:
        return text
    half = REPLY_CARRY_MAX // 2
    return text[:half].rstrip() + "\n……\n" + text[-half:].lstrip()


def _string_items(value: Any, limit: int = EVENT_OPEN_ISSUES_MAX) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = [str(item).strip() for item in value]
    else:
        text = str(value or "").strip()
        raw = [text] if text else []
        if text and ("\n" in text or "；" in text or ";" in text):
            raw = re.split(r"[\n；;]+", text)
    out: list[str] = []
    for item in raw:
        clean = item.strip()
        if clean and clean not in out:
            out.append(clean)
        if len(out) >= limit:
            break
    return out


def _is_path(value: str) -> bool:
    lowered = value.lower()
    return (
        "/" in value
        or "\\" in value
        or value.startswith(".")
        or lowered.endswith(_PATH_SUFFIXES)
    )


def _step_facts(
    steps: list[Step],
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    """从流水聚合产物、路径、关键数字、失败工具与未决项，零模型请求。"""
    handles: list[str] = []
    paths: list[str] = []
    metrics: list[str] = []
    failed_tools: list[str] = []
    issues: list[str] = []
    for step in steps:
        for item in step.artifacts:
            target = paths if _is_path(item) else handles
            if item not in target:
                target.append(item)
        for match in _EVENT_METRIC.finditer(step.result or ""):
            found = " ".join(match.group(0).split())
            if found and found not in metrics:
                metrics.append(found)
        if step.issues:
            for name in step.tools:
                if name not in failed_tools:
                    failed_tools.append(name)
        for item in step.issues:
            if item not in issues:
                issues.append(item)
    return (
        handles[:8],
        paths[:8],
        metrics[:EVENT_METRIC_MAX],
        failed_tools,
        issues[:EVENT_OPEN_ISSUES_MAX],
    )


def _augment_conclusion(
    summary: str,
    *,
    handles: list[str],
    paths: list[str],
    metrics: list[str],
    open_issues: list[str],
) -> str:
    """模型结论漏掉产物、数字或未决项时由内核补齐，保留原文在前。"""
    extra: list[str] = []
    missing_handles = [item for item in handles if item not in summary]
    if missing_handles:
        extra.append("产物 " + "、".join(missing_handles[:5]))
    missing_paths = [item for item in paths if item not in summary]
    if missing_paths:
        extra.append("路径 " + "、".join(missing_paths[:4]))
    missing_metrics = [item for item in metrics if item not in summary]
    if missing_metrics:
        extra.append("数字 " + "、".join(missing_metrics[:4]))
    missing_issues = [item for item in open_issues if item not in summary]
    if missing_issues:
        extra.append("未决 " + "；".join(missing_issues[:3]))
    if not extra:
        return summary
    joined = "；".join(extra)
    return f"{summary}；{joined}" if summary else joined


def _last_reply_text(
    session: Session, start: tuple[int, int], end: tuple[int, int]
) -> tuple[str, tuple[int, int]]:
    """封存区间 `[start, end)` 里最后一条非空助手答复与它的位置。

    从后往前找：一段里可能有多条正文（叙述、结论、追加说明），
    最后一条才是用户刚看到的那一句。找不到时返回空串与 `(0, 0)`。
    """
    first = max(0, start[0])
    last = min(end[0], len(session.messages) - 1)
    for message_index in range(last, first - 1, -1):
        message = session.messages[message_index]
        # 只要助手正文：这一段里也会有用户消息，它的文本不是「已答复」。
        if message.role != "assistant":
            continue
        limit = len(message.parts)
        if message_index == end[0]:
            limit = min(limit, end[1])
        for part_index in range(limit - 1, -1, -1):
            part = message.parts[part_index]
            if part.type is PartType.TEXT and part.text.strip():
                return part.text.strip(), (message_index, part_index)
    return "", (0, 0)


def seal_topic(
    session: Session,
    *,
    cut: tuple[int, int],
    kind: str = "auto",
    title: str = "",
    summary: str = "",
    handoff: str = "",
    force: bool = False,
    exit_reason: str = "",
) -> Event | None:
    """把 `[上一条事件的切点, cut)` 封成一个主题，零模型请求。

    切点是**位置**：`cut` 之前的原文从此不再进 RECENT。封的是什么都在
    `Step` 上，原文一条不删，`recall_event` 按步取回。

    `title` 为空表示「模型没写」——那一条会被标成 `degraded=True`，
    读的人一眼看出这份标题是本地拼的。

    `force` 决定「一段里一步都没有」时封不封：
    - 轮末自动封存（`force=False`）：纯聊天的一轮没有流水可记，跳过，
      否则事件层会被一堆空主题占满；
    - 溢出 / `/compact` / 强行腾地方（`force=True`）：**必须封**。不封的话
      那一段原文既不在事件里也不在 RECENT 里，内容无声消失，
      而上下文看起来完全正常——这正是连续覆盖那条不变式要防的。
    """
    start = topic_start(session)
    end = _clamp(session, cut)
    if end <= start:
        return None
    # 流水合并：回填的那一份保证「这一段里每一次模型往返都有一行」，
    # 当场记下来的那一份覆盖上去。只用其中一份的话，中途接手的历史
    # （重启、子 agent fork）会少掉几步，而流水看着完整。
    pending = [
        step
        for step in session.pending_steps
        if start <= (step.message_index, step.part_start) < end
    ]
    recorded = {(step.message_index, step.part_start) for step in pending}
    merged = {
        (step.message_index, step.part_start): step
        for step in steps_from_messages(session, start, end)
        if (step.message_index, step.part_start) not in recorded
    }
    for step in pending:
        merged[(step.message_index, step.part_start)] = step
    steps = [merged[key] for key in sorted(merged)]
    # 模型给的名字排第一：`close_topic` 只负责记下这一份（见 `CloseTopicTool`），
    # 封存发生在真正的边界上。名字用过一次就清掉——下一个主题是另一件事，
    # 不清的话它会顶着上一个主题的名字被封。
    title = title.strip() or session.topic_title.strip()
    summary = summary.strip() or session.topic_summary.strip()
    handoff = handoff.strip() or session.topic_handoff.strip()
    limits = str(getattr(session, "topic_limits", "") or "").strip()[:EVENT_LIMITS_MAX]
    model_issues = list(getattr(session, "topic_open_issues", ()) or ())
    session.topic_title = ""
    session.topic_summary = ""
    session.topic_handoff = ""
    session.topic_limits = ""
    session.topic_open_issues = []
    session_title = session.pending_session_title.strip()
    session.pending_session_title = ""
    written = bool(title)
    if not steps and not written:
        if not force:
            return None
        title = f"第 {start[0] + 1}–{end[0]} 条"
    if not written:
        title = _local_title(session, start, end, steps)
    handles, paths, metrics, failed_tools, step_issues = _step_facts(steps)
    open_issues = list(dict.fromkeys([*model_issues, *step_issues]))[:EVENT_OPEN_ISSUES_MAX]
    if not summary.strip():
        summary = _local_summary(steps, start, end)
    summary = _augment_conclusion(
        summary,
        handles=handles,
        paths=paths,
        metrics=metrics,
        open_issues=open_issues,
    )
    # 封存会把这一段的原文从 RECENT 里拿走。把最后一条正文记在会话上，
    # 装配器在本段还没有新用户消息时把它带回去，模型就不会把同一件事重写。
    # 位置按 (消息, 部件) 记：只靠「新用户消息清空字段」不够，
    # `stream_reply` 开头补封上一轮时新消息已经写进会话，会被这次封存重新写回。
    reply_text, reply_at = _last_reply_text(session, start, end)
    session.topic_reply = _carry_text(reply_text)
    session.topic_reply_at = reply_at if reply_text else (0, 0)
    # 步号在会话内连号：主题内那一个（`Step.seq`）封存时重排，跨主题的编号
    # 另存在事件上，供召回时指路。
    step_start = session.step_seq + 1
    session.step_seq += len(steps)
    event = Event(
        title=_short(title, EVENT_TITLE_MAX),
        summary=summary.strip()[:EVENT_SUMMARY_MAX],
        handoff=handoff.strip()[:EVENT_HANDOFF_MAX],
        limits=limits,
        open_issues=open_issues,
        handles=handles,
        paths=paths,
        metrics=metrics,
        failed_tools=failed_tools,
        topic_index=session.next_topic_index,
        steps=steps,
        cut_message=end[0],
        cut_part=end[1],
        step_start=step_start if steps else session.step_seq,
        step_end=step_start + len(steps) if steps else session.step_seq,
        tokens=_position_tokens(session, start, end),
        kind=kind if kind in EVENT_KINDS else "auto",
        degraded=not written,
        # 只有轮末那一次封存知道这一轮为什么停下；轮中途换主题与预算切段传空串。
        exit_reason=exit_reason,
    )
    # 步号在主题内连号，1 起。软预算会把一个主题切成两段，
    # 不重排的话下一段的步号会从 9 开始，读起来像漏了前八步。
    for position, item in enumerate(steps, 1):
        item.seq = position
    # 已经封进去的步不能再被下一个主题收一次。
    session.pending_steps = [
        step
        for step in session.pending_steps
        if (step.message_index, step.part_start) >= end
    ]
    for position, item in enumerate(session.pending_steps, 1):
        item.seq = position
    # 会话名只在第一条事件封存时定：模型给了就用它的，没给就用这一个主题的标题。
    # 之后不再改——会话名回答的是「这件事是什么」，换主题不该换名字。
    if not session_title and not session.events:
        session_title = event.title
    if session_title and session.title_source in ("default", "placeholder"):
        session.title = _short(session_title, SESSION_TITLE_MAX)
        session.title_source = "auto"
    session.add_event(event)
    session.sanitize_events()
    return event


def seal_range(
    session: Session,
    *,
    kind: str = "auto",
    upto: int | None = None,
    title: str = "",
    summary: str = "",
    handoff: str = "",
    force: bool = False,
    exit_reason: str = "",
) -> Event | None:
    """把一个消息区间封成一个主题。`upto` 是消息下标（不含）。"""
    limit = len(session.messages) if upto is None else min(int(upto), len(session.messages))
    return seal_topic(
        session,
        cut=(limit, 0),
        kind=kind,
        title=title,
        summary=summary,
        handoff=handoff,
        force=force,
        exit_reason=exit_reason,
    )


def absorb_tail(session: Session) -> Event | None:
    """把轮末最后一段答复并进上一条事件。

    轮末封存只切到消息边界。模型在最后一步调了 `close_topic` 时，切点已经
    落在最后一条消息中间，收尾答复与正文都写在它后面：这一段既没有工具调用，
    也没有新的用户消息，却会被主题视图画成又一条未封存的主题。
    它属于刚刚封掉的主题，往后并进去，不再另起一条。
    """
    if not session.events:
        return None
    event = session.events[-1]
    start = event.cut
    end = (len(session.messages), 0)
    if end <= start:
        return None
    found = False
    for index in range(start[0], end[0]):
        message = session.messages[index]
        if message.role == "user":
            return None
        low = start[1] if index == start[0] else 0
        for part in message.parts[low:]:
            # 切点之后还有工具调用，说明这一段是下一步在做的事，不是答复。
            if part.type is PartType.TOOL:
                return None
            if part.type is PartType.TEXT and (part.text or "").strip():
                found = True
    if not found:
        return None
    event.tokens += _position_tokens(session, start, end)
    event.cut_message, event.cut_part = end
    session.touch()
    return event


def _render_step_raw(session: Session, step: Step, with_reasoning: bool = False) -> str:
    """一步的原文：那一次工具调用到底打印了什么。

    这是 Step 级召回存在的理由——旧设计只能召回到「事件」这一层，读到的是
    摘要；这里能一路回到某一次 `bash` 的输出正文。

    推理默认不给：它是当时的推演，跨轮之后由任务状态与结论承载。
    """
    from vsagent.core.agent.planning.context import render_part

    if step.message_index >= len(session.messages):
        return "（那一步的消息已经不在会话里了）"
    message = session.messages[step.message_index]
    if step.part_end > step.part_start:
        parts = message.parts[step.part_start : step.part_end]
    else:
        parts = message.parts
    blocks = [render_part(part, with_reasoning) for part in parts]
    text = "\n\n".join(block for block in blocks if block)
    return text or "（这一步没有可读的原文）"


def _start_of(session: Session, event: Event) -> tuple[int, int]:
    """一条事件的起点：前一条的切点；首条从摘要覆盖到的地方（或会话开头）。"""
    for index, item in enumerate(session.events):
        if item is event:
            return session.events[index - 1].cut if index else (session.summary_upto, 0)
    return (0, 0)


def render_event_detail(
    session: Session,
    event: Event,
    offset: int = 0,
    limit: int = EVENT_RECALL_LIMIT,
    step: int = 0,
    with_reasoning: bool = False,
) -> str:
    """一条事件的详情；`step` 给定时只给那一步的原文。

    `offset` 只作用于原文：流水与结论就那么几行，翻页翻掉它们没有意义。
    原文按 token 预算截断，行数只是分页手段。
    """
    from vsagent.core.agent.planning.context import page_lines, render_between, render_step_line

    if step:
        found = next((item for item in event.steps if item.seq == step), None)
        if found is None:
            available = "、".join(str(item.seq) for item in event.steps) or "（没有流水）"
            return f"{event.id} 没有第 {step} 步。可用的步号：{available}"
        # 分页对这一步同样有效：一次 `bash` 的输出可以很长，召回它不该比
        # 当初读它更贵。参数说明里承诺的是「原文按 offset / limit 分页」，
        # 只对整段生效而漏掉单步，模型按说明传了 limit 也拦不住。
        rows = _render_step_raw(session, found, with_reasoning).splitlines()
        page, next_offset, remaining = page_lines(
            rows, offset, limit, EVENT_RECALL_MAX_TOKENS
        )
        lines = [
            f"{event.id} 第 {step} 步：{found.intent}",
            f"结果：{found.result or '（没有记录）'}",
            "原文：",
            *page,
        ]
        if remaining > 0:
            lines.append(f"（还有 {remaining} 行，用 offset={next_offset} 继续）")
        return "\n".join(lines)

    start = _start_of(session, event)
    lines = [
        f"{event.id} 主题 {event.topic_index}：{event.title}",
        f"步号：{event.span or '（没有流水）'}　来源：{event.kind}"
        + ("（本地汇编）" if event.degraded else ""),
        f"原文约 {event.tokens} token",
    ]
    # 出自哪次任务。只在这一层给：每步都印一遍同一串编号，只会把流水挤长。
    if event.task_id:
        tag = f"任务：{event.task_id}"
        if event.agent_task_id:
            tag += f"（子任务 {event.agent_task_id}）"
        lines.append(tag)
    lines.append(f"结论：{event.summary or '（没有结论）'}")
    if event.limits:
        lines.append(f"限制：{event.limits}")
    if event.handles:
        lines.append("产物：" + "、".join(event.handles[:8]))
    if event.paths:
        lines.append("路径：" + "、".join(event.paths[:8]))
    if event.metrics:
        lines.append("数字：" + "、".join(event.metrics[:EVENT_METRIC_MAX]))
    if event.failed_tools:
        lines.append("失败工具：" + "、".join(event.failed_tools))
    if event.handoff:
        lines.append(f"交接：{event.handoff}")
    if event.steps:
        lines.append("流水：")
        lines.extend(render_step_line(item) for item in event.steps)
    pending = list(dict.fromkeys([*event.open_issues, *event.issues]))[:EVENT_OPEN_ISSUES_MAX]
    if pending:
        lines.append("未决：" + "；".join(pending))
    lines.append("原文：")
    rows = render_between(session, start, event.cut, with_reasoning).splitlines()
    page, next_offset, remaining = page_lines(
        rows, offset, limit, EVENT_RECALL_MAX_TOKENS
    )
    lines.extend(page)
    if remaining > 0:
        lines.append(f"（还有 {remaining} 行，用 offset={next_offset} 继续）")
    return "\n".join(lines)


def _event_matches(event: Event, needles: list[str]) -> bool:
    if not needles:
        return True
    parts: list[str] = [
        event.id,
        event.title,
        event.summary,
        event.handoff,
        event.limits,
        *event.open_issues,
        *event.artifacts,
        *event.handles,
        *event.paths,
        *event.metrics,
        *event.failed_tools,
    ]
    for step in event.steps:
        parts.extend([step.intent, step.result, *step.artifacts, *step.issues])
    haystack = "\n".join(parts).lower()
    return all(needle in haystack for needle in needles)


class CloseTopicTool(Tool):
    """给当前主题起名字、写结论与交接。封存由内核在步末执行。"""

    spec = ToolSpec(
        name="close_topic",
        description=(
            "一个主题做完、要转去做另一件不相干的事时调一次。"
            "本轮已经给用户写过正文时，这一步结束时封存，原文不再随请求发出，"
            "只留结构化输出与流水；本轮还没有正文时只记账，封存留到轮末。"
            "答复前调用只记账，不要靠它交付。同一目标只收一次；步数多不代表必须收。\n"
            "它自己不算一步。要看细节用 recall_event；原文取不回来，依据写进结论。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": f"≤{EVENT_TITLE_MAX} 字，写做成什么，不写调用工具",
                },
                "conclusion": {
                    "type": "string",
                    "description": "结论：产出、关键数字、放弃项；无产出如实写",
                },
                "limits": {
                    "type": "string",
                    "description": "边界、限制与放弃方法；可空",
                },
                "open_issues": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "未解决事项或失败工具；可空",
                },
                "handoff": {
                    "type": "string",
                    "description": f"≤{EVENT_HANDOFF_MAX} 字；后续依赖的产物、数字或限制，无则「无」",
                },
                "session_title": {
                    "type": "string",
                    "description": f"≤{SESSION_TITLE_MAX} 字；会话名，仅首次传",
                },
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    )
    event_argument = "event_runtime"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """记下标题、结论与交接；答复后的步末由内核封存，答复前留到轮末。"""
        runtime = arguments.get("event_runtime")
        if not isinstance(runtime, EventRuntime):
            return ToolResult(
                output="内核装配问题：close_topic 需要事件运行时，但这次调用没有拿到。",
                failed=True,
            )
        session = runtime.session
        has_text = turn_has_text(session)
        earlier = []
        if session.messages:
            earlier = [
                part
                for part in session.messages[-1].parts
                if part.type is PartType.TOOL
                and part.tool_name == "close_topic"
                and part.tool_status is ToolStatus.COMPLETED
                and (part.tool_output or "").strip()
            ]
        if earlier and not has_text:
            # 答复前连着收两次，说明模型把「收主题」当成了交付动作：第一次
            # 已经记下标题，第二次只会改写标题、重置主题计数，最后仍要答复。
            # 拦下来，让它直接写结论或接着做当前这件事。
            return ToolResult(
                output=(
                    "本轮已经收过一次主题，还没有给用户答复。"
                    "不要重复收主题；直接给用户结论、产物与没做到的部分，"
                    "或者继续做完当前这件事。"
                ),
                failed=True,
            )
        if not session.pending_steps:
            # 空主题不封：没有步就没有内容，封出来只是一条占位，还会把
            # 下一个主题的起点往前挪一格。
            return ToolResult(
                output=(
                    "当前主题还没有记下任何一步，没有可封存的内容。"
                    "先把这件事做起来，做完再调 close_topic。"
                ),
                failed=True,
            )
        title = _short(arguments.get("title"), EVENT_TITLE_MAX)
        if not title:
            # 不退回「让模型补一份」：那正是这里要取消的第二次请求。缺什么说清楚，
            # 模型下一步补上就行——这条说明会作为工具结果回灌给它。
            return ToolResult(
                output=(
                    "close_topic 缺少 title：给这个主题起个名字（不超过 40 字），"
                    "例如「准备受体」「对接与打分」。改完再调一次即可。"
                ),
                failed=True,
            )
        conclusion = arguments.get("conclusion")
        session.topic_title = title
        session.topic_summary = str(conclusion or "").strip()[:EVENT_SUMMARY_MAX]
        session.topic_handoff = str(arguments.get("handoff") or "").strip()[:EVENT_HANDOFF_MAX]
        session.topic_limits = str(arguments.get("limits") or "").strip()[:EVENT_LIMITS_MAX]
        session.topic_open_issues = _string_items(arguments.get("open_issues"))
        session.pending_session_title = (
            str(arguments.get("session_title") or "").strip()[:SESSION_TITLE_MAX]
        )
        session.touch()
        artifacts: list[str] = []
        for item in session.pending_steps:
            for value in item.artifacts:
                if value not in artifacts:
                    artifacts.append(value)
        if artifacts:
            produced = "已产出的对象：" + "、".join(artifacts[:5]) + "。"
        else:
            # 工具的 meta 没带 handle 时，产物仍然可能在登记表里；写「还没有产物」
            # 会让模型以为白做了一轮，接着重复查询。
            produced = "本主题没有新登记的产物；已有产物看 registry。"
        if has_text:
            seal_note = "这一步结束时封存，之后这一段原文不再随请求发出，摘要里能看到。"
        else:
            seal_note = "本轮还没有给用户答复，封存留到轮末，这一段原文仍会随请求发出。"
        next_note = "下一主题的工具清单不变（由角色配置决定，不随主题切换）。"
        return ToolResult(
            output=(
                f"已记下主题「{title}」（{len(session.pending_steps)} 步）。"
                f"{seal_note}{produced}{next_note}"
            ),
            meta={"title": title, "steps": len(session.pending_steps)},
        )


def _recall_scope(session: Any, tool_name: str) -> tuple[str, ...]:
    """有效读取权限：工具是否还在这张角色名单里。与读取缓存共用同一口径。"""
    from vsagent.core.agent.execution.read_cache import tool_scope

    return tool_scope(session, tool_name)


def _recall_allowed(session: Any, tool_name: str) -> bool:
    from vsagent.core.agent.execution.read_cache import tool_allowed

    return tool_allowed(session, tool_name)


def _detail_version(session: Any, event: Event, step: int) -> str:
    """事件/步骤的版本：记录元数据 + 原文区间里的 Part 身份。"""
    from vsagent.core.agent.execution.read_cache import (
        digest,
        event_start,
        event_version,
        range_part_ids,
        step_version,
    )

    if step:
        found = next((item for item in event.steps if item.seq == step), None)
        if found is None:
            return event_version(event) + ":missing"
        return event_version(event) + ":" + step_version(
            session, found.message_index, found.part_start, found.part_end
        )
    start = event_start(session, event)
    parts = sorted(range_part_ids(session, start, event.cut))
    return event_version(event) + ":" + digest(parts)


class RecallEventTool(Tool):
    """按编号取回一个主题：流水、结论，以及原文或某一步的原文。"""

    spec = ToolSpec(
        name="recall_event",
        description=(
            "不带参数时列出全部主题；带 event 编号时给出该主题的流水、结论与原文。"
            "带 step 时只给那一步的原文（工具输出正文）。"
            "封存之后只有摘要留在上下文里，要核对参数或原始输出时用它。"
            "默认读当前会话；session_id 指向别的会话，跨会话检索的命中行里带着它。"
            "默认不含思考过程，要当时的推演传 reasoning=true。"
            "原文按 offset / limit 分页，默认 120 行，每次最多 4000 token。"
            "query 按 handle、路径或关键词检索主题；不知道编号时先用它。"
            "用户明确要求刷新时传 refresh=true，重新从会话取数。"
            "文件内容用 `read`。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "event": {"type": "string", "description": "主题编号，如 evt_0003"},
                "query": {
                    "type": "string",
                    "description": "按 handle、路径或关键词搜主题",
                },
                "session_id": {
                    "type": "string",
                    "description": "其他会话编号，如 ses_0019；省略读本会话",
                },
                "step": {
                    "type": "integer",
                    "description": "只看该步原文；步号见流水行首",
                },
                "offset": {"type": "integer", "description": "起始行，默认 0"},
                "limit": {
                    "type": "integer",
                    "description": f"最多行数，默认 {EVENT_RECALL_LIMIT}",
                },
                "reasoning": {
                    "type": "boolean",
                    "description": "带当时思考过程，默认 false",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "用户明确要求刷新时重新取数，默认 false",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    )
    session_argument = "session"
    cache_argument = "cache"
    invocation_argument = "invocation"

    def __init__(self, sessions: Any = None) -> None:
        # 跨会话取回要按编号找会话，读的是 SessionManager 的内存表。
        # 不传时只能读当前会话；带 session_id 的调用会明确报装配问题。
        self.sessions = sessions

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """列清单、读一个主题，或读某一步。"""
        caller = arguments.get("session")
        session = caller
        wanted_session = str(arguments.get("session_id") or "").strip()
        if wanted_session:
            if self.sessions is None:
                return ToolResult(
                    output="读别的会话要会话管理器，这一份装配没有它。这是程序侧的问题，重试无用。",
                    failed=True,
                )
            target = self.sessions.get_session(wanted_session)
            if target is None:
                return ToolResult(output=f"没有 {wanted_session} 这个会话。", failed=True)
            session = target
        events: list[Event] = list(session.events)
        if not events:
            where = f"{wanted_session} " if wanted_session else "这份会话"
            return ToolResult(output=f"{where}还没有主题记录。")
        wanted = str(arguments.get("event") or "").strip()
        query = str(arguments.get("query") or "").strip()
        if not wanted:
            from vsagent.core.agent.planning.context import event_line

            title = f"{wanted_session} 的主题：" if wanted_session else "本会话的主题："
            if query:
                needles = [part.lower() for part in query.split() if part.strip()]
                hits = [item for item in events if _event_matches(item, needles)]
                if not hits:
                    return ToolResult(
                        output=f"没有匹配「{query}」的主题；{title}{'、'.join(item.id for item in events)}"
                    )
                lines = [f"{title}匹配「{query}」："]
                lines.extend(event_line(item) for item in hits)
                return ToolResult(output="\n".join(lines), meta={"events": [item.id for item in hits]})
            return ToolResult(
                output="\n".join([title, *(event_line(item) for item in events)])
            )
        event = next((item for item in events if item.id == wanted), None)
        if event is None:
            available = "、".join(item.id for item in events)
            return ToolResult(
                output=f"没有 {wanted} 这个主题。可用的编号：{available}",
                failed=True,
            )
        step = arguments.get("step") or 0
        offset = arguments.get("offset") or 0
        # 缺省与「给了 0」要分开：`limit=0` 是模型传错了，退回一句话让它改，
        # 用 `or` 兜成默认值会让它以为这次调用成功了。
        given = arguments.get("limit")
        limit = EVENT_RECALL_LIMIT if given is None else given
        if isinstance(step, bool) or not isinstance(step, int) or step < 0:
            return ToolResult(output="参数 step 应当是非负整数", failed=True)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return ToolResult(output="参数 offset 应当是非负整数", failed=True)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return ToolResult(output="参数 limit 应当是正整数", failed=True)
        limit = min(limit, 400)
        reasoning = arguments.get("reasoning") is True
        refresh = arguments.get("refresh") is True
        cache = arguments.get("cache")
        invocation = str(arguments.get("invocation") or "")
        if cache is None:
            detail = render_event_detail(
                session,
                event,
                offset=offset,
                limit=limit,
                step=step,
                with_reasoning=reasoning,
            )
            return ToolResult(
                output=detail,
                meta={"event": event.id, "session": session.id, "cut": list(event.cut)},
            )

        from vsagent.core.agent.execution.read_cache import (
            event_start,
            range_part_ids,
            request_key,
        )

        found = next((item for item in event.steps if item.seq == step), None)
        if step and found is None:
            available = "、".join(str(item.seq) for item in event.steps) or "（没有流水）"
            return ToolResult(
                output=f"{event.id} 没有第 {step} 步。可用的步号：{available}",
                failed=True,
            )
        if step:
            source = range_part_ids(
                session, (found.message_index, found.part_start), (found.message_index, found.part_end)
            )
            where = f"recall_event {event.id} 第 {step} 步（第 {offset} 行起）"
            summary = _short(f"{found.intent} · {found.result}", 120)
        else:
            source = range_part_ids(session, event_start(session, event), event.cut)
            where = f"recall_event {event.id}（第 {offset} 行起）"
            summary = _short(f"{event.title}：{event.summary}", 120)
        version = _detail_version(session, event, step)
        key = request_key(
            caller_id=str(getattr(caller, "id", "") or ""),
            target_id=str(getattr(session, "id", "") or ""),
            task_id=str(getattr(caller, "task_id", "") or ""),
            attempt=int(getattr(caller, "task_attempt", 0) or 0),
            auth=_recall_scope(caller, "recall_event"),
            tool="recall_event",
            params={
                "event": event.id,
                "step": step,
                "offset": offset,
                "limit": limit,
                "reasoning": reasoning,
            },
        )

        def valid() -> bool:
            if not _recall_allowed(caller, "recall_event"):
                return False
            if wanted_session and self.sessions is not None:
                return self.sessions.get_session(wanted_session) is session
            return True

        def version_now() -> str:
            current = session
            if wanted_session and self.sessions is not None:
                current = self.sessions.get_session(wanted_session)
            if current is None:
                return "missing"
            current_event = next(
                (item for item in current.events if item.id == event.id), None
            )
            if current_event is None:
                return "missing"
            return _detail_version(current, current_event, step)

        async def loader() -> str:
            return render_event_detail(
                session,
                event,
                offset=offset,
                limit=limit,
                step=step,
                with_reasoning=reasoning,
            )

        try:
            answer = await cache.fetch(
                key,
                version=version,
                loader=loader,
                valid=valid,
                version_now=version_now,
                where=where,
                summary=summary,
                source_parts=source,
                invocation=invocation,
                refresh=refresh,
            )
        except Exception as error:  # noqa: BLE001 - 回读失败要给模型可读原因
            return ToolResult(output=f"读取历史失败：{error}", failed=True)
        if answer.denied:
            return ToolResult(
                output="权限已撤回或目标会话已不可用，不能读取这段历史。",
                failed=True,
            )
        if answer.stale:
            return ToolResult(
                output="读取期间历史内容发生变化，这次结果没有采用；请重新读取。",
                failed=True,
            )
        return ToolResult(
            output=answer.output,
            meta={
                "event": event.id,
                "session": session.id,
                "cut": list(event.cut),
                "cache": "hit" if answer.hit else "miss",
                "replay": answer.replay or "full",
            },
        )


def domain_tools(sessions: Any = None) -> list[Tool]:
    """内核事件工具，装配顺序：写在前、读在后。

    `sessions` 是 `SessionManager`（只读用）：跨会话检索的命中行带着会话编号，
    取回时靠它找到那个会话。不传时 `recall_event` 只读当前会话。
    """
    return [CloseTopicTool(), RecallEventTool(sessions)]
