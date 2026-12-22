"""从跑完的子会话生成 `AgentReport`。

**不调用模型。** 报告的内容来自三处可以机械读到的东西：

- 最后一条回答的文字（拆成结论），见 `answer_text`；
- 工具调用留下的句柄（受体、配体集、产物）与链接（证据）；
- 退出原因与失败的工具（局限）。

为什么不用模型总结：子会话的原文一旦搬进父上下文，多开几个子 agent 就会线性膨胀，
这正是报告要解决的问题。机械抽取会漏掉措辞上的润色，但漏掉的那部分本来也不该由
父会话承担——父会话要的是结论、引用和局限。

抽不出证据时**不编**：`evidence_refs` 就是空的。字段有就带上，没有不补；
报告是否合格只看结论是否说得清，这条与 Phase 8 的"`manual` 不假装通过"一致。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from vsagent.core.agent.execution.campaign_state import classify_outcome
from vsagent.core.agent.roles.contracts import AgentReport
from vsagent.core.agent.state.ledger import LedgerError
from vsagent.core.agent.tools import FailureKind
from vsagent.core.models import PartType, Session, ToolStatus
from vsagent.core.agent.roles.profiles import AgentProfile
from vsagent.core.paths import project_root

HANDLE_RE = re.compile(r"\b(receptor|ligandset|artifact)#(\d+)\b")
URL_RE = re.compile(r"https?://[^\s，。；、）)]+")
MAX_CONCLUSIONS = 20
MAX_REFS = 12
MAX_EVIDENCE = 30
DIGEST_LIMIT = 1200
REPORT_DIRECTORY = "reports"
"""完整报告放在 `runs/reports/` 下，派发结果只带回结论预览与绝对路径。

父会话没有按 session_id 读别的会话的工具，能读的只有文件。报告被 800 字或
1500 token 的预算截掉之后，磁盘上这份是唯一的全文入口。

路径写成绝对路径：`read` 的相对路径按应用启动目录解释，源码运行与打包运行
不是同一个根，拼相对路径在另一种启动方式下会指到不存在的文件。
"""


def report_root() -> Path:
    """完整报告的根目录。判据把它换到 `.probe/`，不往真的 runs/ 里写。"""
    return project_root() / "runs" / REPORT_DIRECTORY


def report_path(parent: Session, child: Session) -> Path:
    return report_root() / parent.id / f"{child.id}.md"


def _index_name(key: str) -> str:
    """一场战役一个索引文件：`index-<计划号>.md`，没有计划号时用 `index.md`。"""
    safe = re.sub(r"[^0-9A-Za-z_.-]", "_", key.strip())[:48]
    return f"index-{safe}.md" if safe else "index.md"


def index_path(parent: Session, key: str = "") -> Path:
    return report_root() / parent.id / _index_name(key)


def index_abspath(parent: Session, key: str = "") -> str:
    """索引的绝对路径。返回给模型之前都走这里，别在调用方各拼一遍。"""
    return str(index_path(parent, key))


def prepare_report_dir(parent: Session) -> Path:
    """开跑之前先把目录建好：写不进去要在派发之前暴露，不能等跑完才报错。"""
    directory = report_root() / parent.id
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _saved_author(path: Path) -> str:
    if not path.exists():
        return ""
    try:
        for line in path.read_text(encoding="utf-8").splitlines()[:24]:
            if line.startswith("会话："):
                return line[len("会话：") :].strip()
    except OSError:
        return ""
    return ""


def _free_report_path(parent: Session, child: Session) -> Path:
    path = report_path(parent, child)
    if not path.exists():
        return path
    author = _saved_author(path)
    if author == child.id:
        return path
    for index in range(2, 1000):
        candidate = path.parent / f"{child.id}-{index}.md"
        if not candidate.exists() or _saved_author(candidate) == child.id:
            return candidate
    raise RuntimeError(f"报告路径后缀用尽：{path}")


def returned_refs_for(child: Session, built: object = None, ledger: object = None) -> list[str]:
    """只把真实登记且可用的句柄当作明确返回引用；纯文字答复允许为空。"""
    if ledger is None:
        return []
    from vsagent.core.agent.validators import inputs as input_checks

    candidates: list[str] = []
    report = getattr(built, "report", None)
    for value in getattr(report, "artifact_refs", ()) or ():
        if str(value) not in candidates:
            candidates.append(str(value))
    for value in _handles(child)[0]:
        if value not in candidates:
            candidates.append(value)
    tokens: list[str] = []
    for value in candidates:
        for token in input_checks.handle_tokens(value):
            if token not in tokens:
                tokens.append(token)
    if not tokens:
        return []
    unowned = _published_elsewhere(child, tokens, ledger)
    bad = {handle for handle, _ in input_checks.unusable(tokens, ledger)}
    return [token for token in tokens if token not in bad and token not in unowned]


def _published_elsewhere(child: Session, tokens: list[str], ledger: object) -> set[str]:
    """挑出由别的任务登记的文件：引用可以复用，冒领成交付不行。

    只有 `register_artifact` 会写 `published_by`，其余领域对象没有归属标记，
    这一层不替它们猜。没有标记的按可复用引用处理。
    """
    own = {
        str(getattr(child, "id", "") or ""),
        str(getattr(child, "task_id", "") or ""),
        str(getattr(child, "logical_task_id", "") or ""),
    }
    own.discard("")
    out: set[str] = set()
    for token in tokens:
        try:
            entry = ledger.get(token)  # type: ignore[attr-defined]
        except LedgerError:
            # 不在登记表里的交给 unusable 那一层报失效，这里只判归属。
            continue
        owner = str(getattr(entry, "published_by", "") or "")
        if owner and owner not in own:
            out.add(token)
    return out


def save_report(
    parent: Session,
    child: Session,
    text: str,
    *,
    ledger: object = None,
    built: object = None,
) -> str:
    """写一份完整报告，作者冲突时另起文件，返回给模型看的绝对路径。"""
    path = _free_report_path(parent, child)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    child.report_ref = str(path)
    if ledger is not None:
        child.returned_refs = returned_refs_for(child, built, ledger)
    child.touch()
    return str(path)


def save_index(parent: Session, text: str, key: str = "") -> str:
    path = index_path(parent, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


@dataclass(frozen=True)
class Built:
    """报告与它的判据结果。判据不通过时调用方应当退回重做，而不是照样收下。"""

    report: AgentReport
    problems: tuple[str, ...] = ()

    @property
    def acceptable(self) -> bool:
        return not self.problems


def answer_text(session: Session) -> str:
    """子 agent 交回来的那一段话：最后一段正文。

    非正常结束（步数用满、工具连续失败、被中断）时，收尾答复按普通
    `TEXT` 发布，最后一段正文就是最终答复。
    """
    for message in reversed(session.messages):
        if message.role != "assistant":
            continue
        texts = [
            part.text.strip()
            for part in message.parts
            if part.type is PartType.TEXT and part.text.strip()
        ]
        if texts:
            return texts[-1]
    return ""


def answer_blocks(session: Session) -> str:
    """最后一条助手消息里的正文按出现顺序拼起来。"""
    for message in reversed(session.messages):
        if message.role != "assistant":
            continue
        texts = [
            part.text.strip()
            for part in message.parts
            if part.type is PartType.TEXT and part.text.strip()
        ]
        return "\n\n".join(texts)
    return ""


def _lines(text: str) -> list[str]:
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*").strip()
        line = re.sub(r"^\d+[.、]\s*", "", line)
        if not line:
            continue
        out.append(line)
        if len(out) >= MAX_CONCLUSIONS:
            break
    return out


# 这些工具只读不产出，输出里的句柄是「提到」而不是「交出」。与循环层
# `READ_ONLY_TOOLS` 同一口径：那边判空转，这边判冒领。两处都改才生效，
# 所以测试会核对两个集合相等。
MENTION_ONLY_TOOLS = frozenset(
    {
        "read",
        "grep",
        "registry",
        "read_turn",
        "search_history",
        "recall_event",
        "bash",
    }
)


def _handles(session: Session) -> tuple[list[str], list[str]]:
    """返回（产物引用, 由工具产出的发现）。同一个句柄只记一次。"""
    refs: list[str] = []
    findings: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is not PartType.TOOL or part.tool_status is not ToolStatus.COMPLETED:
                continue
            if part.tool_name in MENTION_ONLY_TOOLS:
                continue
            for match in HANDLE_RE.finditer(part.tool_output or ""):
                handle = f"{match.group(1)}#{match.group(2)}"
                if handle in refs:
                    continue
                refs.append(handle)
                findings.append(f"{part.tool_name} 产出 {handle}")
                if len(refs) >= MAX_REFS:
                    return refs, findings
    return refs, findings


def _urls(session: Session) -> list[str]:
    out: list[str] = []
    for message in session.messages:
        for part in message.parts:
            text = part.tool_output or part.text or ""
            for match in URL_RE.finditer(text):
                url = match.group(0).rstrip(".,;")
                if url not in out:
                    out.append(url)
                if len(out) >= MAX_REFS:
                    return out
    return out


def _dossier(session: Session) -> tuple[list[str], list[str]]:
    """调研档案里的局限与未决问题。

    这两项由模型写在档案里，不在收尾答复里；报告要求研究角色交齐它们，
    只能从 `submit_dossier` 的元数据取。
    """
    limitations: list[str] = []
    unresolved: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is not PartType.TOOL or part.tool_status is not ToolStatus.COMPLETED:
                continue
            if part.tool_name != "submit_dossier":
                continue
            meta = part.tool_meta or {}
            for item in meta.get("limitations") or ():
                text = str(item or "").strip()
                if text and text not in limitations:
                    limitations.append(text)
            for item in meta.get("unresolved_questions") or ():
                text = str(item or "").strip()
                if text and text not in unresolved:
                    unresolved.append(text)
    return limitations, unresolved


MAX_FAILURE_ITEMS = 10
FAILURE_REASON_LIMIT = 160


def failed_calls(
    session: Session, *, limit: int = MAX_FAILURE_ITEMS
) -> list[dict[str, str]]:
    """按出现顺序列出失败的工具调用。

    只取名称、类别与首行原因：子报告与下一次派发的任务书都用这一份，
    不必各自去翻 Part。原因截断到一行，避免把整段校验错误搬进上下文。
    """
    out: list[dict[str, str]] = []
    for message in session.messages:
        for part in message.parts:
            if (
                part.type is not PartType.TOOL
                or part.tool_status is not ToolStatus.FAILED
            ):
                continue
            reason = (part.tool_output or "").strip().splitlines()
            out.append(
                {
                    "tool": part.tool_name or "?",
                    "failure_kind": part.tool_failure or FailureKind.TOOL.value,
                    "reason": (reason[0] if reason else "")[:FAILURE_REASON_LIMIT],
                }
            )
            if len(out) >= limit:
                return out
    return out


def _failures(session: Session) -> list[str]:
    names: list[str] = []
    for item in failed_calls(session, limit=MAX_REFS):
        name = item["tool"]
        if name not in names:
            names.append(name)
    return names


def _evidence(session: Session) -> list[dict]:
    """把子会话里查回来的结果转成证据对象。

    只处理适配层认得的查询工具；计算产物另成一类。同一条证据只留一次，
    最多 `MAX_EVIDENCE` 条：报告进父会话的上下文，证据太多会把结论挤掉。
    """
    from vsagent.core.agent.search_reasoning.adapters import adapter_for

    out: list[dict] = []
    seen: set[str] = set()
    for message in session.messages:
        for part in message.parts:
            if part.type is not PartType.TOOL or part.tool_status is not ToolStatus.COMPLETED:
                continue
            adapter = adapter_for(part.tool_name or "")
            if adapter is None:
                continue
            for item in adapter.convert(part):
                if item.id in seen:
                    continue
                seen.add(item.id)
                out.append(item.to_dict())
                if len(out) >= MAX_EVIDENCE:
                    return out
    return out


def _status(session: Session) -> str:
    reason = session.last_exit_reason or ""
    if reason == "cancelled":
        return "cancelled"
    if reason == "error":
        return "failed"
    if reason in ("exhausted", "tool_failed", "repair_exhausted", "topic_full", "idle"):
        return "partial"
    return "completed"


def build(
    session: Session,
    profile: AgentProfile,
    *,
    task_id: str = "",
    campaign_id: str = "",
) -> Built:
    """把一份跑完的子会话转成报告，并按角色说明书判一遍。"""
    answer = answer_text(session)
    conclusions = [{"text": line} for line in _lines(answer)]
    refs, findings = _handles(session)
    urls = _urls(session)
    evidence = _evidence(session)
    failures = _failures(session)

    status = _status(session)
    if status == "completed" and not conclusions:
        # 没有回答却标完成，交付方什么也没说：降成 partial，避免父会话收下一份空报告。
        status = "partial"

    limitations: list[str] = []
    if failures:
        limitations.append(f"这些工具调用失败过：{'、'.join(failures)}")
    reason = session.last_exit_reason or ""
    if reason and reason != "":
        limitations.append(f"本轮以 {reason} 结束")
    dossier_limitations, unresolved = _dossier(session)
    for item in dossier_limitations:
        if item not in limitations:
            limitations.append(item)

    outcome = classify_outcome(
        status=status,
        exit_reason=reason,
        failed_tools=tuple(failures),
        has_answer=bool(answer.strip()),
    )
    report = AgentReport(
        task_id=task_id or session.id,
        campaign_id=campaign_id,
        agent_role=profile.role,
        status=status,
        execution_completed=outcome.execution_completed,
        requirements_met=outcome.requirements_met,
        scientific_judgment=answer,
        findings=[{"text": item} for item in findings],
        evidence_refs=tuple(urls),
        evidence=evidence,
        artifact_refs=tuple(refs),
        conclusions=conclusions,
        limitations=tuple(limitations),
        unresolved_questions=tuple(unresolved),
        suggested_followups=[{"action": f"重试 {name}"} for name in failures],
    )
    return Built(report=report, problems=tuple(profile.check_report(report)))


def digest(report: AgentReport, *, limit: int = DIGEST_LIMIT) -> str:
    """父会话读的那一段：结论、引用、局限，不搬原文。"""
    lines = [f"角色：{report.agent_role}　状态：{report.status}"]
    if report.conclusions:
        lines.append("结论：")
        lines.extend(f"- {row['text']}" for row in report.conclusions[:5])
    if report.artifact_refs:
        lines.append(f"产物：{'、'.join(report.artifact_refs[:6])}")
    if report.evidence_refs:
        lines.append(f"证据：{'、'.join(report.evidence_refs[:6])}")
    if report.evidence:
        lines.append(f"证据对象：{len(report.evidence)} 条（按编号在答案状态里查）")
    if report.limitations:
        lines.append(f"局限：{'；'.join(report.limitations[:3])}")
    if report.unresolved_questions:
        lines.append(f"未决：{'；'.join(report.unresolved_questions[:3])}")
    lines.append("交付提示：结论说清就直接交付；有引用与产物一并带上，不必展开原始文件。")
    text = "\n".join(lines)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def section_lines(text: str) -> list[tuple[str, int, int]]:
    """按出现顺序列出二级章节与它覆盖的起止行号，供模型直接按区间读取。"""
    rows = text.splitlines()
    found: list[tuple[str, int]] = []
    for number, line in enumerate(rows, 1):
        stripped = line.strip()
        if not stripped.startswith("## "):
            continue
        title = stripped[3:].strip()
        if title and title != "目录":
            found.append((title, number))
    sections: list[tuple[str, int, int]] = []
    for index, (title, start) in enumerate(found):
        stop = found[index + 1][1] - 1 if index + 1 < len(found) else len(rows)
        while stop > start and not rows[stop - 1].strip():
            stop -= 1
        sections.append((title, start, stop))
    return sections
