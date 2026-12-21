from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping

from vsagent.core.agent.research.reporting import (
    REPORT_KIND,
    Report,
    ReportError,
    read_report,
    save_report,
)
from vsagent.core.agent.state.ledger import Entry, LedgerError, SessionLedger
from ..tools import (
    LINE_NUMBER_WIDTH,
    MODEL_OUTPUT_LIMIT,
    Tool,
    ToolResult,
    ToolSpec,
)

REPORT_READ_LIMIT = 200
REPORT_READ_LIMIT_MAX = 2000
SEARCH_LIMIT = 5
SEARCH_LIMIT_MAX = 50
SNIPPET_LIMIT = 120
FOOTER_RESERVE = 180


def _session_text(session: Any, field: str) -> str:
    return str(getattr(session, field, "") or "").strip()


def _session_role(session: Any) -> str:
    role = _session_text(session, "agent_role")
    if role:
        return role
    depth = int(getattr(session, "depth", 0) or 0)
    return "principal" if depth <= 0 else ""


def _task_id(session: Any) -> str:
    """本次执行的运行编号：子任务号优先，其次战役号；根会话无运行号时留空。"""
    return (
        _session_text(session, "task_id")
        or _session_text(session, "campaign_id")
    )


def _family_id(session: Any) -> str:
    family = _session_text(session, "family_id")
    return family or _session_text(session, "root_id") or _session_text(session, "id")


def _positive_int(raw: Any, label: str, default: int) -> int | None:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None
    return raw


def _unknown_arguments(arguments: Mapping[str, Any], allowed: set[str], label: str) -> str:
    extra = sorted(set(arguments) - allowed)
    if not extra:
        return ""
    return f"{label}不接受这些参数：{'、'.join(extra)}"


def _refs_text(refs: tuple[str, ...], limit: int = 8) -> str:
    if not refs:
        return "无"
    shown = "、".join(refs[:limit])
    if len(refs) > limit:
        return f"{shown}（另有 {len(refs) - limit} 项，完整列表见报告登记条目）"
    return shown


def _time_text(value: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value))


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（共 {len(text)} 字符）"


class SaveReportTool(Tool):
    """保存自由格式 Markdown 报告，来源与撰写者由运行上下文登记。"""

    spec = ToolSpec(
        name="save_report",
        description=(
            "写完一份自由格式的研究报告后，怎样把它保存为可追溯的版本？\n"
            "输入：title 是标题，content 是完整 Markdown 原文，references 是可选来源引用 handle 数组。\n"
            "输出：生成新的 research_report 产物与 handle；实际撰写会话、家族、角色、任务与时间由运行上下文登记，同名保存会产生新版本。\n"
            "边界：只收当前会话登记表里有效且可用的引用；正文为空或引用无效时整份不保存，不接受模型指定会话、角色或存储位置。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "报告标题，简短说明主题",
                },
                "content": {
                    "type": "string",
                    "description": "完整 Markdown 原文；按原样保存，不在服务端套模板",
                },
                "references": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选来源引用数组，每项写当前登记表里的 handle，例如 [\"artifact#3\"]",
                },
            },
            "required": ["title", "content"],
            "additionalProperties": False,
        },
    )
    primary_argument = "title"
    context_argument = "ledger"
    session_argument = "session"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：save_report 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        session = arguments.get("session")
        if session is None:
            return ToolResult(
                output="内核装配问题：save_report 需要当前会话，但这次调用没有拿到。",
                failed=True,
            )
        problem = _unknown_arguments(
            arguments, {"title", "content", "references", "ledger", "session"}, "save_report"
        )
        if problem:
            return ToolResult(output=problem, failed=True)
        title = arguments.get("title")
        content = arguments.get("content")
        if not isinstance(title, str) or not title.strip():
            return ToolResult(output="参数 title 应当是非空字符串。", failed=True)
        if not isinstance(content, str) or not content.strip():
            return ToolResult(output="参数 content 应当是非空字符串。", failed=True)
        references = arguments.get("references")
        if references is not None:
            if not isinstance(references, list) or any(
                not isinstance(item, str) or not item.strip() for item in references
            ):
                return ToolResult(
                    output="参数 references 应当是字符串数组，每一项写登记表 handle。",
                    failed=True,
                )
        session_id = _session_text(session, "id")
        if not session_id:
            return ToolResult(output="当前会话没有会话编号，不能保存报告。", failed=True)
        role = _session_role(session)
        if not role:
            return ToolResult(
                output="当前子会话没有角色，不能登记报告的作者角色。", failed=True
            )
        family_id = _family_id(session)
        task_id = _task_id(session)
        try:
            report = await asyncio.to_thread(
                save_report,
                ledger,
                title=title,
                markdown=content,
                session_id=session_id,
                family_id=family_id,
                role=role,
                task_id=task_id,
                evidence_refs=references,
            )
        except ReportError as error:
            return ToolResult(output=str(error), failed=True)
        except LedgerError as error:
            return ToolResult(output=str(error), failed=True)
        except OSError as error:
            return ToolResult(
                output=f"报告保存失败：{error.strerror or '文件系统错误'}",
                failed=True,
            )
        task_note = report.task_id or "无正式任务"
        lines = [
            f"已保存报告 {report.handle}（编号 {report.id}）。",
            f"标题：{_clip(report.title, 160)}",
            (
                f"撰写会话：{_clip(report.session_id, 100)}（家族 {_clip(report.family_id, 100)}）；"
                f"角色：{_clip(report.role, 60)}；任务：{_clip(task_note, 80)}"
            ),
            f"时间：{_time_text(report.created_at)}",
            f"来源引用：{_clip(_refs_text(report.evidence_refs), 160)}",
            "同名保存生成独立历史记录，不按标题建立修订关系；旧版本仍可按原 handle 读取。",
        ]
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": report.handle,
                "id": report.id,
                "title": report.title,
                "session_id": report.session_id,
                "family_id": report.family_id,
                "role": report.role,
                "task_id": report.task_id,
                "created_at": report.created_at,
                "evidence_refs": list(report.evidence_refs),
            },
        )


class ReadReportTool(Tool):
    """按 handle 读取当前登记表里可用的报告，正文按行分页。"""

    spec = ToolSpec(
        name="read_report",
        description=(
            "一份已保存的报告，怎样按 handle 查看元数据并分页读取正文？\n"
            "输入：handle 是报告产物编号；offset 为起始行号，从 1 数起；column 为起始行内字符位置，从 1 数起且默认 1；limit 为本页最多行数。\n"
            "输出：标题、编号、实际撰写会话、家族、角色、任务、时间与来源引用，随后是带行号的正文分页、下一段的行列位置与是否到末尾。\n"
            "边界：只能读取当前登记表里可用且完整的报告；失效、被替代或不在本会话的报告不能读取，不返回磁盘位置；单行超过本页输出上限时按行内位置续读并标明未展示全文。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "handle": {
                    "type": "string",
                    "description": "报告产物的 handle，例如 artifact#4",
                },
                "offset": {
                    "type": "integer",
                    "description": "从第几行开始读，从 1 数起；默认 1",
                },
                "column": {
                    "type": "integer",
                    "description": "从该行第几个字符开始读，从 1 数起；默认 1；单行过长时填上一页下一页参数的 column",
                },
                "limit": {
                    "type": "integer",
                    "description": f"本页最多读多少行，默认 {REPORT_READ_LIMIT}，上限 {REPORT_READ_LIMIT_MAX}",
                },
            },
            "required": ["handle"],
            "additionalProperties": False,
        },
    )
    primary_argument = "handle"
    context_argument = "ledger"
    session_argument = "session"
    session_optional = True
    workspace_argument = "workspace"
    workspace_optional = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：read_report 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        problem = _unknown_arguments(
            arguments,
            {
                "handle", "offset", "column", "limit", "ledger",
                "session", "workspace",
            },
            "read_report",
        )
        if problem:
            return ToolResult(output=problem, failed=True)
        handle = arguments.get("handle")
        if not isinstance(handle, str) or not handle.strip():
            return ToolResult(output="参数 handle 应当是非空字符串。", failed=True)
        offset = _positive_int(arguments.get("offset"), "offset", 1)
        if offset is None:
            return ToolResult(output="参数 offset 应当是大于 0 的整数。", failed=True)
        column = _positive_int(arguments.get("column"), "column", 1)
        if column is None:
            return ToolResult(output="参数 column 应当是大于 0 的整数。", failed=True)
        limit = _positive_int(arguments.get("limit"), "limit", REPORT_READ_LIMIT)
        if limit is None:
            return ToolResult(output="参数 limit 应当是大于 0 的整数。", failed=True)
        limit = min(limit, REPORT_READ_LIMIT_MAX)
        try:
            report = await asyncio.to_thread(read_report, handle.strip(), ledger)
        except (ReportError, LedgerError, OSError) as error:
            return ToolResult(output=str(error), failed=True)
        result = await asyncio.to_thread(
            self._render_page, report, offset, column, limit
        )
        workspace = arguments.get("workspace")
        if workspace is not None and hasattr(workspace, "record_access"):
            session = arguments.get("session")
            workspace.record_access(
                report.handle,
                kind="read_report",
                session_id=str(getattr(session, "id", "") or ledger.session_id or ""),
                role=str(getattr(session, "agent_role", "") or ""),
                task_id=report.task_id,
                report_ref=report.handle,
                version=report.version,
            )
            await asyncio.to_thread(workspace.save)
        return result

    def _render_page(
        self, report: Report, offset: int, column: int, limit: int
    ) -> ToolResult:
        lines = report.markdown.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        total = len(lines)
        if total == 0:
            return ToolResult(output=f"报告 {report.handle} 正文为空。")
        if offset > total:
            return ToolResult(
                output=f"报告 {report.handle} 只有 {total} 行，读不到第 {offset} 行。",
                failed=True,
            )
        first_line = lines[offset - 1]
        if column > len(first_line) and not (len(first_line) == 0 and column == 1):
            return ToolResult(
                output=(
                    f"报告 {report.handle} 第 {offset} 行只有 {len(first_line)} 个字符，"
                    f"读不到第 {column} 列。"
                ),
                failed=True,
            )
        task_note = _clip(report.task_id or "无正式任务", 80)
        header = "\n".join(
            [
                f"标题：{_clip(report.title, 160)}",
                f"报告：{_clip(report.handle, 40)}（编号 {_clip(report.id, 80)}）",
                (
                    f"撰写会话：{_clip(report.session_id, 100)}；"
                    f"家族：{_clip(report.family_id, 100) or '未记录'}；"
                    f"角色：{_clip(report.role, 60)}；任务：{task_note}"
                ),
                f"时间：{_time_text(report.created_at)}",
                f"来源引用：{_clip(_refs_text(report.evidence_refs), 160)}",
            ]
        )
        label_max = f"正文（第 {offset}-{total} / {total} 行）："
        body_budget = (
            MODEL_OUTPUT_LIMIT
            - len(header)
            - 1
            - len(label_max)
            - 1
            - FOOTER_RESERVE
        )
        width = max(LINE_NUMBER_WIDTH, len(str(total)))
        fragments: list[str] = []
        body_len = 0
        line_no = offset
        col = column
        next_line = offset
        next_col = column
        consumed = False
        last_line = offset + limit - 1
        while line_no <= total and line_no <= last_line:
            line = lines[line_no - 1]
            remainder = line[col - 1 :]
            prefix = f"{line_no:>{width}} | "
            separator = 1 if fragments else 0
            remaining = body_budget - body_len - separator
            if remaining <= len(prefix):
                break
            room = remaining - len(prefix)
            if len(remainder) <= room:
                fragment = prefix + remainder
                fragments.append(fragment)
                body_len += separator + len(fragment)
                consumed = True
                next_line = line_no + 1
                next_col = 1
                line_no += 1
                col = 1
                continue
            chunk = remainder[:room]
            fragments.append(prefix + chunk)
            body_len += separator + len(prefix) + len(chunk)
            consumed = True
            next_line = line_no
            next_col = col + len(chunk)
            break
        if not consumed:
            return ToolResult(
                output=f"报告 {report.handle} 本页无法容纳正文，请缩小 limit 或改写标题。",
                failed=True,
            )
        end_line = next_line if next_col > 1 else max(offset, next_line - 1)
        if next_line > total:
            next_offset = 0
            next_column = 0
            footer = f"已到报告末尾（第 {total} 行末）。"
        elif next_col > 1:
            next_offset = next_line
            next_column = next_col
            footer = (
                f"下一段：offset={next_offset}, column={next_column}"
                "（本行尚未读完，本页未展示全文）"
            )
        else:
            next_offset = next_line
            next_column = 1
            footer = (
                f"下一段：offset={next_offset}, column=1"
                f"（后面还有 {total - end_line} 行，本页未展示全文）"
            )
        body = "\n".join(fragments)
        label = f"正文（第 {offset}-{end_line} / {total} 行）："
        output = "\n".join([header, label, body, footer])
        return ToolResult(
            output=output,
            meta={
                "handle": report.handle,
                "id": report.id,
                "title": report.title,
                "session_id": report.session_id,
                "family_id": report.family_id,
                "role": report.role,
                "task_id": report.task_id,
                "created_at": report.created_at,
                "evidence_refs": list(report.evidence_refs),
                "offset": offset,
                "column": column,
                "end": end_line,
                "next_offset": next_offset,
                "next_column": next_column,
                "complete": next_offset == 0,
                "total_lines": total,
            },
        )


class SearchReportsTool(Tool):
    """在当前登记表里按关键词搜索可用报告，结果按页返回。"""

    spec = ToolSpec(
        name="search_reports",
        description=(
            "要在已保存的报告里按关键词找内容时，用哪一个入口？\n"
            "输入：query 是必填的非空关键词；offset 为结果序号，从 1 数起；limit 是本页最多条数。\n"
            "输出：匹配报告的 handle、标题、作者角色、撰写会话、时间与内容片段，并给总数和下一段序号。\n"
            "边界：只搜当前会话登记表里可用且完整的报告，标题与正文都参与匹配且忽略大小写；空查询直接拒绝；结果按保存时间倒序、同时间按编号倒序；条数默认 5、上限 50，单页受输出预算限制可能少于 limit；片段不代替全文，完整正文用 read_report。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "关键词，在报告标题与正文里匹配，忽略大小写",
                },
                "offset": {
                    "type": "integer",
                    "description": "结果从第几条开始看，从 1 数起；默认 1",
                },
                "limit": {
                    "type": "integer",
                    "description": f"本页最多几条，默认 {SEARCH_LIMIT}，上限 {SEARCH_LIMIT_MAX}",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    )
    primary_argument = "query"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：search_reports 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        problem = _unknown_arguments(
            arguments, {"query", "offset", "limit", "ledger"}, "search_reports"
        )
        if problem:
            return ToolResult(output=problem, failed=True)
        raw_query = arguments.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            return ToolResult(
                output="参数 query 应当是非空字符串；要浏览全部产物用 registry。",
                failed=True,
            )
        query = raw_query.strip()
        offset = _positive_int(arguments.get("offset"), "offset", 1)
        if offset is None:
            return ToolResult(output="参数 offset 应当是大于 0 的整数。", failed=True)
        limit = _positive_int(arguments.get("limit"), "limit", SEARCH_LIMIT)
        if limit is None:
            return ToolResult(output="参数 limit 应当是大于 0 的整数。", failed=True)
        limit = min(limit, SEARCH_LIMIT_MAX)
        return await asyncio.to_thread(self._search_sync, ledger, query, offset, limit)

    def _search_sync(
        self,
        ledger: SessionLedger,
        query: str,
        offset: int,
        limit: int,
    ) -> ToolResult:
        needle = query.casefold()
        found: list[tuple[Report, Entry]] = []
        unreadable = 0
        for entry in ledger.find(kind="artifact", meta_match={"kind": REPORT_KIND}):
            try:
                report = read_report(entry.handle, ledger)
            except (ReportError, LedgerError, OSError):
                unreadable += 1
                continue
            haystack = f"{report.title}\n{report.markdown}".casefold()
            if needle not in haystack:
                continue
            found.append((report, entry))
        found.sort(
            key=lambda pair: (
                pair[0].created_at,
                int(getattr(pair[1].handle, "seq", 0) or 0),
            ),
            reverse=True,
        )
        total = len(found)
        if total == 0:
            note = f"另有 {unreadable} 份报告当前无法读取，未参与搜索。" if unreadable else ""
            return ToolResult(
                output=f"没有找到与「{_clip(query, 80)}」匹配的可用报告。{note}",
                meta={
                    "query": query,
                    "total": 0,
                    "returned": 0,
                    "offset": offset,
                    "next_offset": 0,
                    "unreadable": unreadable,
                },
            )
        if offset > total:
            return ToolResult(
                output=f"找到 {total} 份匹配报告，没有第 {offset} 条；结果序号从 1 数起。",
                failed=True,
                meta={"query": query, "total": total, "offset": offset},
            )
        start = offset - 1
        header_query = _clip(query, 80)

        def render(end: int, item_lines: list[str]) -> str:
            following = end + 1 if end < total else 0
            lines = [
                f"找到 {total} 份与「{header_query}」匹配的报告，本页第 {offset}-{end} 份："
            ]
            lines.extend(item_lines)
            if unreadable:
                lines.append(f"另有 {unreadable} 份报告当前无法读取，未参与搜索。")
            if following:
                lines.append(
                    f"后面还有 {total - end} 份，接着看用 offset={following}；"
                    "完整正文用 read_report 按 handle 读取。"
                )
            return "\n".join(lines)

        page: list[tuple[Report, Entry]] = []
        item_lines: list[str] = []
        for index in range(start, min(total, start + limit)):
            report, entry = found[index]
            task_note = _clip(report.task_id or "无正式任务", 60)
            candidate_lines = [
                (
                    f"- {_clip(report.handle, 40)} · {_clip(report.title, 120)} · "
                    f"{_time_text(report.created_at)} · 角色 {_clip(report.role, 60)} · "
                    f"会话 {_clip(report.session_id, 80)} · 任务 {task_note}"
                ),
                f"  片段：{_snippet(report, query)}",
            ]
            candidate = item_lines + candidate_lines
            end = index + 1
            if page and len(render(end, candidate)) > MODEL_OUTPUT_LIMIT:
                break
            page.append((report, entry))
            item_lines = candidate
        end = offset + len(page) - 1
        next_offset = end + 1 if end < total else 0
        return ToolResult(
            output=render(end, item_lines),
            meta={
                "query": query,
                "total": total,
                "returned": len(page),
                "offset": offset,
                "next_offset": next_offset,
                "handles": [report.handle for report, _entry in page],
                "unreadable": unreadable,
            },
        )


def _snippet(report: Report, query: str) -> str:
    lowered = query.casefold()
    body = report.markdown
    position = body.casefold().find(lowered)
    if position < 0:
        title_position = report.title.casefold().find(lowered)
        if title_position < 0:
            position = 0
        else:
            body = report.title
            position = title_position
    width = max(len(query), 1)
    start = max(0, position - 36)
    end = min(len(body), position + width + 72)
    piece = " ".join(body[start:end].split())
    if len(piece) > SNIPPET_LIMIT:
        piece = piece[:SNIPPET_LIMIT] + "…"
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(body) and not piece.endswith("…") else ""
    return f"{prefix}{piece}{suffix}"


def domain_tools() -> list[Tool]:
    return [
        SaveReportTool(),
        ReadReportTool(),
        SearchReportsTool(),
    ]


if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
