from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.domain.reporting import (  # noqa: E402
    ReadReportTool,
    SaveReportTool,
    SearchReportsTool,
)
from vsagent.core.agent.research import reporting as reporting_store  # noqa: E402
from vsagent.core.agent.research.reporting import (  # noqa: E402
    MANIFEST_FILE,
    MARKDOWN_FILE,
    REPORT_KIND,
)
from vsagent.core.agent.roles import agents  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.agent.tools import MODEL_OUTPUT_LIMIT, argument_error  # noqa: E402
from vsagent.core.models import Session  # noqa: E402

PROBE = ROOT / ".probe" / "reporting_tools"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def entry_count(ledger: SessionLedger) -> int:
    return len(ledger.entries(include_archived=True, include_inactive=True))


def report_dirs(reports: Path) -> list[str]:
    return sorted(path.name for path in reports.iterdir()) if reports.is_dir() else []


async def run_async(work: Path) -> None:
    reports = work / "reports"
    source_file = work / "source.txt"
    source_file.write_text("来源内容\n", encoding="utf-8")

    ledger = SessionLedger(session_id="ses_root", snapshot_path=work / "ledger.json")
    source = ledger.add("artifact", path=source_file, summary="上游分析表")
    root_session = Session(id="ses_root", title="根会话", depth=0)
    research = Session(
        id="ses_research_child",
        title="调研子会话",
        parent_id=root_session.id,
        root_id=root_session.id,
        depth=1,
        agent_role="research",
        task_id="run-task-1",
    )
    mechanism = Session(
        id="ses_mechanism_child",
        title="机制子会话",
        parent_id=root_session.id,
        root_id=root_session.id,
        depth=1,
        agent_role="mechanism",
        task_id="run-task-2",
    )
    untasked = Session(
        id="ses_untasked_child",
        title="无任务子会话",
        parent_id=root_session.id,
        root_id=root_session.id,
        depth=1,
        agent_role="research",
    )

    save = SaveReportTool()
    read = ReadReportTool()
    search = SearchReportsTool()

    markdown = (
        "# EGFR 耐药机制\n\n"
        "结论：候选 **A** 更优。  \n\n"
        "第二段保留原始换行。\n"
    )
    saved = await save.execute(
        {
            "title": "EGFR 耐药调研",
            "content": markdown,
            "references": [str(source.handle)],
        },
        context=ledger,
        session=research,
    )
    check(not saved.failed, f"调研子会话保存中文报告：{saved.output}")
    handle = str(saved.meta.get("handle") or "")
    check(handle.startswith("artifact#"), f"保存返回 artifact handle：{handle}")
    entry = ledger.get(handle)
    check(entry.meta.get("kind") == REPORT_KIND, "登记为 research_report 类型")
    check(
        entry.meta.get("session_id") == research.id,
        f"登记实际撰写会话而不是家族：{entry.meta.get('session_id')}",
    )
    check(
        entry.meta.get("family_id") == root_session.id,
        f"登记共享家族编号：{entry.meta.get('family_id')}",
    )
    check(entry.meta.get("role") == "research", "角色来自运行上下文")
    check(entry.meta.get("task_id") == "run-task-1", "任务号取自已登记的运行记录")
    check(entry.meta.get("evidence_refs") == [str(source.handle)], "保存显式来源引用")
    check(
        [str(item) for item in entry.parents] == [str(source.handle)],
        "显式引用进入产物血缘",
    )
    manifest = json.loads(
        (Path(str(entry.path)) / MANIFEST_FILE).read_text(encoding="utf-8")
    )
    check(manifest.get("session_id") == research.id, "清单保存实际撰写会话")
    check(manifest.get("family_id") == root_session.id, "清单保存共享家族")
    check(manifest.get("role") == "research", "清单保存角色")
    check(manifest.get("task_id") == "run-task-1", "清单保存任务号")
    check(
        (Path(str(entry.path)) / MARKDOWN_FILE).read_text(encoding="utf-8") == markdown,
        "原始 Markdown 字节往返一致",
    )
    check(str(reports) not in saved.output, "保存结果不返回磁盘目录")
    check(markdown not in saved.output, "保存结果不回显报告正文")
    path_title = await save.execute(
        {"title": "../越界标题/带路径标题", "content": "路径标题正文。\n"},
        context=ledger,
        session=research,
    )
    check(not path_title.failed, f"含路径样式标题仍按普通标题保存：{path_title.output}")
    check(
        not (work / "越界标题").exists() and not (reports / "越界标题").exists(),
        "报告标题不参与磁盘目录生成",
    )
    path_title_read = await read.execute(
        {"handle": path_title.meta["handle"]}, context=ledger
    )
    check(
        "../越界标题/带路径标题" in path_title_read.output,
        "含路径样式标题按原文读取",
    )

    loaded = await read.execute({"handle": handle}, context=ledger)
    check(not loaded.failed, f"按当前 handle 读取报告：{loaded.output}")
    check("EGFR 耐药调研" in loaded.output, "读取结果带标题")
    check(research.id in loaded.output and root_session.id in loaded.output, "读取显示撰写会话与家族")
    check("角色：research" in loaded.output, "读取显示角色")
    check("run-task-1" in loaded.output, "读取显示任务号")
    check(str(source.handle) in loaded.output, "读取显示来源引用")
    check("候选 **A** 更优" in loaded.output, "读取保留正文原文")
    check(str(reports) not in loaded.output, "读取结果不暴露报告目录")
    check("report.md" not in loaded.output, "读取结果不暴露内部文件名")

    same_title_1 = await save.execute(
        {"title": "同名修订", "content": "# 第一版\n\n旧内容。\n"},
        context=ledger,
        session=research,
    )
    same_title_2 = await save.execute(
        {"title": "同名修订", "content": "# 第二版\n\n新内容。\n"},
        context=ledger,
        session=research,
    )
    check(not same_title_1.failed and not same_title_2.failed, "同名报告可连续保存")
    old_handle = str(same_title_1.meta.get("handle") or "")
    new_handle = str(same_title_2.meta.get("handle") or "")
    check(old_handle != new_handle, "同名修订生成新 handle")
    old_entry = ledger.get(old_handle)
    new_entry = ledger.get(new_handle)
    check(old_entry.path != new_entry.path, "同名修订生成独立目录")
    old_read = await read.execute({"handle": old_handle}, context=ledger)
    new_read = await read.execute({"handle": new_handle}, context=ledger)
    check("旧内容" in old_read.output and "新内容" not in old_read.output, "旧版本仍按旧 handle 读取")
    check("新内容" in new_read.output and "旧内容" not in new_read.output, "新版本保留独立正文")

    mechanism_saved = await save.execute(
        {"title": "机制说明", "content": "# 机制\n\n共享家族内容。\n"},
        context=ledger,
        session=mechanism,
    )
    check(not mechanism_saved.failed, f"机制子会话可保存报告：{mechanism_saved.output}")
    check(
        mechanism_saved.meta.get("task_id") == "run-task-2",
        "有运行任务号就如实登记",
    )
    check(
        mechanism_saved.meta.get("session_id") == mechanism.id
        and mechanism_saved.meta.get("family_id") == root_session.id,
        "机制子会话同样区分实际撰写者与家族",
    )
    shared_read = await read.execute(
        {"handle": mechanism_saved.meta["handle"]}, context=ledger
    )
    check(
        not shared_read.failed and mechanism_saved.meta["handle"] in shared_read.output,
        "共享登记表内可读取另一子会话报告",
    )

    untasked_saved = await save.execute(
        {"title": "无正式任务", "content": "只有正文。\n"},
        context=ledger,
        session=untasked,
    )
    check(not untasked_saved.failed, f"无任务子会话可保存报告：{untasked_saved.output}")
    check(untasked_saved.meta.get("task_id") == "", "没有正式任务时任务号为空")
    untasked_manifest = json.loads(
        (
            Path(str(ledger.get(str(untasked_saved.meta["handle"])).path))
            / MANIFEST_FILE
        ).read_text(encoding="utf-8")
    )
    check(untasked_manifest.get("task_id") == "", "清单如实保存空任务号")
    untasked_read = await read.execute(
        {"handle": untasked_saved.meta["handle"]}, context=ledger
    )
    check("任务：无正式任务" in untasked_read.output, "读取空任务号保持一致")

    recorded_raw: dict[str, object] = {}
    injected = await save.execute(
        {
            "title": "注入覆盖",
            "content": "注入覆盖正文。\n",
            "session": "伪造会话",
            "ledger": "伪造登记表",
        },
        context=ledger,
        session=research,
        on_arguments=lambda raw: recorded_raw.update(raw),
    )
    check(not injected.failed, f"注入参数由内核覆盖而非模型生效：{injected.output}")
    check(
        recorded_raw.get("session") == "伪造会话"
        and recorded_raw.get("ledger") == "伪造登记表",
        "参数回执保留模型原始输入",
    )
    injected_entry = ledger.get(str(injected.meta.get("handle") or ""))
    check(
        injected_entry.meta.get("session_id") == research.id
        and injected_entry.meta.get("family_id") == root_session.id
        and injected_entry.meta.get("role") == "research",
        "模型提交的会话与登记表不能改写实际来源",
    )

    before_entries = entry_count(ledger)
    before_dirs = report_dirs(reports)
    spoof = await save.execute(
        {
            "title": "伪造会话",
            "content": "正文",
            "session_id": "ses_evil",
        },
        context=ledger,
        session=research,
    )
    check(spoof.failed and "session_id" in spoof.output, "模型传会话编号被拒绝")
    role_spoof = await save.execute(
        {"title": "伪造角色", "content": "正文", "role": "docking"},
        context=ledger,
        session=research,
    )
    check(role_spoof.failed and "role" in role_spoof.output, "模型传角色被拒绝")
    path_spoof = await save.execute(
        {"title": "伪造路径", "content": "正文", "path": "../outside.md"},
        context=ledger,
        session=research,
    )
    check(path_spoof.failed and "path" in path_spoof.output, "模型传路径被拒绝")
    for key, value in (
        ("root", "/tmp/evil"),
        ("task_id", "task-evil"),
        ("created_at", 1.0),
    ):
        field_spoof = await save.execute(
            {"title": f"伪造 {key}", "content": "正文", key: value},
            context=ledger,
            session=research,
        )
        check(
            field_spoof.failed and key in field_spoof.output,
            f"模型传内部字段 {key} 被拒绝",
        )
    for key, value in (
        ("session_id", "ses_evil"),
        ("session", "ses_evil"),
        ("ledger", "fake-ledger"),
        ("root", "/tmp/evil"),
        ("role", "docking"),
        ("task_id", "task-evil"),
        ("created_at", 1.0),
    ):
        check(
            argument_error(
                save.spec,
                {"title": "x", "content": "y", key: value},
            )
            != "",
            f"save_report 参数模式拒绝模型指定 {key}",
        )
    check(
        argument_error(read.spec, {"handle": handle, "path": "x"}) != "",
        "read_report 参数模式拒绝路径参数",
    )
    check(
        entry_count(ledger) == before_entries and report_dirs(reports) == before_dirs,
        "伪造参数失败不留下登记或目录",
    )

    no_role = Session(
        id="ses_no_role",
        title="无角色子会话",
        parent_id=root_session.id,
        root_id=root_session.id,
        depth=1,
        agent_role="",
    )
    no_role_saved = await save.execute(
        {"title": "无角色", "content": "正文"},
        context=ledger,
        session=no_role,
    )
    check(no_role_saved.failed and "角色" in no_role_saved.output, "无角色子会话不能写报告")
    check(
        entry_count(ledger) == before_entries and report_dirs(reports) == before_dirs,
        "无角色失败不产生登记或目录",
    )

    invalid_ref = await save.execute(
        {
            "title": "坏引用",
            "content": "正文",
            "references": ["artifact#9999"],
        },
        context=ledger,
        session=research,
    )
    check(invalid_ref.failed and "artifact#9999" in invalid_ref.output, "不存在的引用被拒绝")
    check(
        entry_count(ledger) == before_entries and report_dirs(reports) == before_dirs,
        "无效引用失败不留下登记或目录",
    )
    dead_source = ledger.add("artifact", path=source_file, summary="失效来源")
    ledger.invalidate(dead_source.handle, "不再适用")
    before_entries = entry_count(ledger)
    before_dirs = report_dirs(reports)
    dead_ref = await save.execute(
        {
            "title": "失效引用",
            "content": "正文",
            "references": [str(dead_source.handle)],
        },
        context=ledger,
        session=research,
    )
    check(dead_ref.failed and str(dead_source.handle) in dead_ref.output, "已失效引用被拒绝")
    check(
        entry_count(ledger) == before_entries and report_dirs(reports) == before_dirs,
        "失效引用失败不留下登记或目录",
    )
    empty_content = await save.execute(
        {"title": "空正文", "content": "   "},
        context=ledger,
        session=research,
    )
    check(empty_content.failed, "空正文被拒绝")
    check(
        entry_count(ledger) == before_entries and report_dirs(reports) == before_dirs,
        "空正文失败不留下登记或目录",
    )

    ledger_other = SessionLedger(
        session_id="ses_other", snapshot_path=work / "ledger_other.json"
    )
    other_read = await read.execute({"handle": handle}, context=ledger_other)
    check(other_read.failed and "没有" in other_read.output, "其他会话登记表不能读取本会话报告")
    check(str(reports) not in other_read.output, "跨会话读取失败不泄露目录")
    other_search = await search.execute(
        {"query": "EGFR 耐药调研"}, context=ledger_other
    )
    check(
        not other_search.failed and other_search.meta.get("total") == 0,
        f"其他登记表搜不到本会话报告：{other_search.output}",
    )
    other_count = entry_count(ledger_other)
    other_dirs = report_dirs(reports)
    mismatched_save = await save.execute(
        {"title": "跨家族写入", "content": "正文"},
        context=ledger_other,
        session=research,
    )
    check(mismatched_save.failed, f"家族与登记表不一致不能写入：{mismatched_save.output}")
    check(
        entry_count(ledger_other) == other_count
        and report_dirs(reports) == other_dirs,
        "跨家族写入失败不留下登记或目录",
    )
    other_session = Session(id="ses_other", title="另一个根会话", depth=0)
    other_saved = await save.execute(
        {"title": "隔离报告", "content": "隔离正文"},
        context=ledger_other,
        session=other_session,
    )
    check(not other_saved.failed, f"另一个根会话可以写自己的报告：{other_saved.output}")
    check(other_saved.meta.get("role") == "principal", "根会话默认角色为 principal")
    leak_read = await read.execute(
        {"handle": other_saved.meta["handle"]}, context=ledger
    )
    check(leak_read.failed, "本会话登记表不能读取其他根会话报告")
    leak_search = await search.execute({"query": "隔离报告"}, context=ledger)
    check(leak_search.meta.get("total") == 0, "搜索不会跨登记表返回其他会话报告")

    long_lines = [
        f"第 {index:03d} 行：这是用于检查报告分页的正文内容。" for index in range(1, 121)
    ]
    long_markdown = "\n".join(long_lines) + "\n"
    long_saved = await save.execute(
        {"title": "长报告分页", "content": long_markdown},
        context=ledger,
        session=research,
    )
    check(not long_saved.failed, "保存长报告")
    long_handle = str(long_saved.meta["handle"])
    page_one = await read.execute(
        {"handle": long_handle, "offset": 1, "limit": 10}, context=ledger
    )
    check(not page_one.failed, f"读取长报告第一页：{page_one.output[:120]}")
    check(
        page_one.meta.get("offset") == 1
        and page_one.meta.get("end") == 10
        and page_one.meta.get("next_offset") == 11
        and page_one.meta.get("total_lines") == 120,
        f"长报告第一页分页元数据：{page_one.meta}",
    )
    check("第 001 行" in page_one.output and "第 010 行" in page_one.output, "第一页含前十行")
    check("第 011 行" not in page_one.output, "第一页不混入下一段正文")
    check("offset=11" in page_one.output, "第一页提示下一段 offset")
    check(len(page_one.output) <= MODEL_OUTPUT_LIMIT, "长报告分页输出不超过单次上限")
    page_two = await read.execute(
        {"handle": long_handle, "offset": 11, "limit": 10}, context=ledger
    )
    check(
        page_two.meta.get("offset") == 11
        and page_two.meta.get("end") == 20
        and page_two.meta.get("next_offset") == 21,
        f"长报告第二页分页元数据：{page_two.meta}",
    )
    check("第 011 行" in page_two.output and "第 020 行" in page_two.output, "第二页含第 11 到 20 行")
    check("第 001 行" not in page_two.output, "第二页内容与第一页不重叠")
    paging_entries = entry_count(ledger)
    paging_dirs = report_dirs(reports)
    beyond = await read.execute(
        {"handle": long_handle, "offset": 121, "limit": 10}, context=ledger
    )
    check(beyond.failed and "120" in beyond.output, "超出总行数的 offset 被拒绝")
    bad_limit = await read.execute(
        {"handle": long_handle, "limit": 0}, context=ledger
    )
    check(bad_limit.failed and "limit" in bad_limit.output, "非正 limit 被拒绝")
    bad_read_arg = await read.execute(
        {"handle": long_handle, "path": "/etc/passwd"}, context=ledger
    )
    check(bad_read_arg.failed and "path" in bad_read_arg.output, "读取工具拒绝额外路径参数")
    for key, value in (
        ("offset", True),
        ("limit", False),
        ("column", True),
    ):
        bad_bool = await read.execute(
            {"handle": long_handle, key: value}, context=ledger
        )
        check(bad_bool.failed and key in bad_bool.output, f"读取工具拒绝布尔 {key}")
    bad_column = await read.execute(
        {"handle": long_handle, "offset": 1, "column": 0}, context=ledger
    )
    check(bad_column.failed and "column" in bad_column.output, "非正 column 被拒绝")
    beyond_column = await read.execute(
        {"handle": long_handle, "offset": 1, "column": 9999}, context=ledger
    )
    check(
        beyond_column.failed and "9999" in beyond_column.output,
        "超出该行长度的 column 被拒绝",
    )
    check(
        entry_count(ledger) == paging_entries and report_dirs(reports) == paging_dirs,
        "分页参数失败不改变可用条目与目录",
    )

    search_handles: list[str] = []
    for index in range(1, 4):
        result = await save.execute(
            {
                "title": f"检索报告 {index}",
                "content": f"# 第 {index} 份\n\n包含 分页检索词 的报告正文。\n",
            },
            context=ledger,
            session=research,
        )
        check(not result.failed, f"保存第 {index} 份检索报告")
        search_handles.append(str(result.meta.get("handle") or ""))
    first_page = await search.execute(
        {"query": "分页检索词", "offset": 1, "limit": 2}, context=ledger
    )
    check(not first_page.failed, f"搜索关键词命中：{first_page.output}")
    check(
        first_page.meta.get("total") == 3
        and first_page.meta.get("returned") == 2
        and first_page.meta.get("next_offset") == 3,
        f"搜索第一页分页信息：{first_page.meta}",
    )
    first_handles = list(first_page.meta.get("handles") or [])
    check(len(first_handles) == 2, "搜索第一页返回两条")
    check("分页检索词" in first_page.output, "搜索输出包含命中片段")
    check("后面还有 1 份" in first_page.output and "offset=3" in first_page.output, "搜索提示剩余与下一段")
    check(str(reports) not in first_page.output, "搜索输出不暴露目录")
    second_page = await search.execute(
        {"query": "分页检索词", "offset": 3, "limit": 2}, context=ledger
    )
    second_handles = list(second_page.meta.get("handles") or [])
    check(
        second_page.meta.get("returned") == 1
        and second_page.meta.get("next_offset") == 0
        and len(second_handles) == 1,
        f"搜索第二页分页信息：{second_page.meta}",
    )
    check(set(first_handles).isdisjoint(set(second_handles)), "搜索两页结果互不重复")
    check(
        set(first_handles) | set(second_handles) == set(search_handles),
        "搜索分页覆盖全部命中结果",
    )
    expected_search_order = [
        str(entry.handle)
        for entry in sorted(
            (ledger.get(item) for item in search_handles),
            key=lambda entry: (entry.meta["created_at"], entry.handle.seq),
            reverse=True,
        )
    ]
    check(
        first_handles + second_handles == expected_search_order,
        "搜索结果按保存时间倒序，同时间按编号倒序",
    )
    search_beyond = await search.execute(
        {"query": "分页检索词", "offset": 9, "limit": 2}, context=ledger
    )
    check(search_beyond.failed and "3" in search_beyond.output, "搜索 offset 越界被拒绝")
    empty_query = await search.execute({"query": "  "}, context=ledger)
    check(empty_query.failed and "query" in empty_query.output, "空查询被拒绝")
    bad_search_arg = await search.execute(
        {"query": "分页检索词", "path": "x"}, context=ledger
    )
    check(bad_search_arg.failed and "path" in bad_search_arg.output, "搜索工具拒绝路径参数")

    case_saved = await save.execute(
        {"title": "MixedCase Title", "content": "Alpha Beta 正文。"},
        context=ledger,
        session=research,
    )
    check(not case_saved.failed, "保存大小写检索样本")
    case_hit = await search.execute({"query": "alphA"}, context=ledger)
    check(
        case_hit.meta.get("total") == 1
        and case_hit.meta["handles"] == [case_saved.meta["handle"]],
        f"搜索正文忽略大小写：{case_hit.meta}",
    )

    reloaded = SessionLedger(
        session_id="ses_root", snapshot_path=work / "ledger.json"
    )
    reloaded.load()
    reloaded_read = await read.execute({"handle": handle}, context=reloaded)
    check(
        not reloaded_read.failed
        and "候选 **A** 更优" in reloaded_read.output,
        "重载登记表后仍可读取报告原文",
    )
    check(
        str(source.handle) in reloaded_read.output
        and research.id in reloaded_read.output
        and root_session.id in reloaded_read.output,
        "重载后保留来源引用与撰写来源",
    )
    reloaded_old = await read.execute({"handle": old_handle}, context=reloaded)
    reloaded_new = await read.execute({"handle": new_handle}, context=reloaded)
    check(
        "旧内容" in reloaded_old.output and "新内容" in reloaded_new.output,
        "重载后同名历史记录仍可分别读取",
    )
    reloaded_search = await search.execute(
        {"query": "候选 **A** 更优"}, context=reloaded
    )
    check(
        reloaded_search.meta.get("total") == 1
        and reloaded_search.meta.get("handles") == [handle],
        f"重载后仍可搜索到报告：{reloaded_search.meta}",
    )

    invalid_entries = entry_count(ledger)
    invalid_dirs = report_dirs(reports)
    ledger.invalidate(old_handle, "已被新版本替代")
    invalid_read = await read.execute({"handle": old_handle}, context=ledger)
    check(invalid_read.failed and "不能读取" in invalid_read.output, "失效报告不能读取")
    invalid_search = await search.execute({"query": "旧内容"}, context=ledger)
    check(invalid_search.meta.get("total") == 0, "失效报告不再出现在搜索结果里")
    check(
        entry_count(ledger) == invalid_entries
        and report_dirs(reports) == invalid_dirs,
        "失效报告读取与搜索失败不改变条目与目录",
    )

    research_tools = set(agents.role_tools("research", ROOT))
    mechanism_tools = set(agents.role_tools("mechanism", ROOT))
    docking_tools = set(agents.role_tools("docking", ROOT))
    pocket_tools = set(agents.role_tools("pocket", ROOT))
    expected_tools = {"save_report", "read_report", "search_reports"}
    check(expected_tools <= research_tools, f"调研角色可见三件报告工具：{research_tools}")
    check(expected_tools <= mechanism_tools, f"机制角色可见三件报告工具：{mechanism_tools}")
    check("submit_dossier" in research_tools, "调研角色保留旧档案提交工具")
    check(
        {"submit_mechanism_report", "validate_mechanism_report"} <= mechanism_tools,
        "机制角色保留旧机制报告提交与校验工具",
    )
    check(not (expected_tools & docking_tools), "对接角色看不到报告工具")
    check(not (expected_tools & pocket_tools), "口袋角色看不到报告工具")


async def run_extra_async(extra: Path) -> None:
    from vsagent.app import VSAgentApp
    from vsagent.core.agent.execution.host import AgentHost
    from vsagent.core.event_bus import EventBus
    from vsagent.core.session_manager import SessionManager

    app_root = extra / "app_root"
    app_root.mkdir(parents=True)
    app = VSAgentApp(
        root=app_root,
        state_path=extra / "app_state.toml",
        log_directory=extra / "trace",
    )
    registry = app._build_registry(app._build_memory(), disabled=frozenset())
    names = registry.names()
    for name in ("save_report", "read_report", "search_reports"):
        check(names.count(name) == 1, f"真实注册表中 {name} 只出现一次")
    check(
        names[-3:] == ["save_report", "read_report", "search_reports"],
        f"报告工具位于领域工具末尾且次序固定：{names[-3:]}",
    )
    check(
        names.index("invalidate_artifact") < names.index("save_report"),
        "原有产物生命周期工具仍排在报告工具之前",
    )
    save = registry.get("save_report")
    read = registry.get("read_report")
    search = registry.get("search_reports")
    check(
        isinstance(save, SaveReportTool)
        and isinstance(read, ReadReportTool)
        and isinstance(search, SearchReportsTool),
        "真实注册表取到三类报告工具实例",
    )
    for role in agents.known_roles(app_root):
        role_set = set(agents.role_tools(role, app_root))
        if role in {"research", "mechanism"}:
            check(
                {"save_report", "read_report", "search_reports"} <= role_set,
                f"实际角色配置 {role} 可见三件报告工具",
            )
        else:
            check(
                not ({"save_report", "read_report", "search_reports"} & role_set),
                f"实际角色配置 {role} 不含报告工具",
            )
    check(
        "submit_dossier" in set(agents.role_tools("research", app_root)),
        "调研角色实际名单保留 submit_dossier",
    )
    check(
        {"submit_mechanism_report", "validate_mechanism_report"}
        <= set(agents.role_tools("mechanism", app_root)),
        "机制角色实际名单保留旧报告工具",
    )

    manager = SessionManager(extra / "host_state.toml")
    root_a = manager.new_session("根甲")
    root_b = manager.new_session("根乙")

    class _MiniLoop:
        context_window = 128_000

        def tool_specs(self, session: Session) -> list[object]:
            return []

    def factory(session: Session, ledger: SessionLedger) -> _MiniLoop:
        loop = _MiniLoop()
        loop.ledger = ledger
        return loop

    host = AgentHost(manager, factory, EventBus(), app_root)
    try:
        child_research = host.spawn(
            root_a,
            title="调研子会话",
            task="整理证据",
            prompt=False,
            run=False,
            agent_role="research",
            task_id="task-research-1",
        )
        child_mechanism = host.spawn(
            root_a,
            title="机制子会话",
            task="解释机制",
            prompt=False,
            run=False,
            agent_role="mechanism",
            task_id="task-mechanism-1",
        )
        check(
            child_research.parent_id == root_a.id
            and child_research.root_id == root_a.id
            and child_research.depth == 1
            and child_research.family_id == root_a.id,
            "真实子会话具有父子关系与家族编号",
        )
        check(
            child_research.agent_role == "research"
            and child_research.task_id == "task-research-1",
            "真实子会话保留派发角色与任务号",
        )
        check(
            child_mechanism.agent_role == "mechanism"
            and child_mechanism.task_id == "task-mechanism-1"
            and child_mechanism.family_id == root_a.id,
            "同根机制子会话属性完整",
        )
        ledger_a = host.ledger_for(root_a)
        check(
            ledger_a is host.ledger_for(child_research)
            and ledger_a is host.ledger_for(child_mechanism),
            "同根父子会话共享同一登记表实例",
        )
        ledger_b = host.ledger_for(root_b)
        check(
            ledger_b is not ledger_a and ledger_b.session_id == root_b.id,
            "不同根会话使用不同登记表",
        )
        saved_a = await save.execute(
            {"title": "根甲调研", "content": "# 调研\n\n根甲专属词 同根共享。\n"},
            context=ledger_a,
            session=child_research,
        )
        saved_m = await save.execute(
            {"title": "根甲机制", "content": "# 机制\n\n机制专属词 同根共享。\n"},
            context=ledger_a,
            session=child_mechanism,
        )
        saved_b = await save.execute(
            {"title": "根乙报告", "content": "# 根乙\n\n根乙专属词 同根共享。\n"},
            context=ledger_b,
            session=root_b,
        )
        check(
            not saved_a.failed and not saved_m.failed and not saved_b.failed,
            "两个根会话及子角色均能保存报告",
        )
        check(
            saved_a.meta["handle"] == saved_b.meta["handle"] == "artifact#1",
            "两个登记表首份报告同为 artifact#1",
        )
        check(
            saved_a.meta.get("session_id") == child_research.id
            and saved_a.meta.get("family_id") == root_a.id
            and saved_a.meta.get("role") == "research"
            and saved_a.meta.get("task_id") == "task-research-1",
            "真实运行字段登记到调研报告",
        )
        check(
            saved_m.meta.get("session_id") == child_mechanism.id
            and saved_m.meta.get("family_id") == root_a.id
            and saved_m.meta.get("role") == "mechanism",
            "机制子会话作者与家族保持可追溯",
        )
        check(
            saved_m.meta["handle"] == "artifact#2",
            "同根第二份报告递增编号",
        )
        check(
            saved_b.meta.get("family_id") == root_b.id
            and saved_b.meta.get("session_id") == root_b.id
            and saved_b.meta.get("role") == "principal",
            "根乙报告登记自身家族与根角色",
        )
        read_a = await read.execute(
            {"handle": saved_a.meta["handle"]}, context=ledger_a
        )
        read_b = await read.execute(
            {"handle": saved_b.meta["handle"]}, context=ledger_b
        )
        check(
            not read_a.failed
            and "根甲专属词" in read_a.output
            and "根乙专属词" not in read_a.output,
            "登记表甲读取 artifact#1 只得到甲根内容",
        )
        check(
            not read_b.failed
            and "根乙专属词" in read_b.output
            and "根甲专属词" not in read_b.output,
            "登记表乙读取同名 artifact#1 只得到乙根内容",
        )
        shared_m = await read.execute(
            {"handle": saved_m.meta["handle"]}, context=ledger_a
        )
        check(
            not shared_m.failed
            and "机制专属词" in shared_m.output
            and child_mechanism.id in shared_m.output
            and "角色：mechanism" in shared_m.output,
            "同根另一作者报告可按共享登记表读取并追溯作者",
        )
        cross_read = await read.execute(
            {"handle": saved_m.meta["handle"]}, context=ledger_b
        )
        check(
            cross_read.failed and "没有" in cross_read.output,
            "另一根登记表读不到本根第二份报告",
        )
        search_a = await search.execute({"query": "同根共享"}, context=ledger_a)
        check(
            not search_a.failed
            and search_a.meta.get("total") == 2
            and set(search_a.meta.get("handles") or [])
            == {saved_a.meta["handle"], saved_m.meta["handle"]},
            f"同根搜索同时覆盖两个作者：{search_a.meta}",
        )
        search_b = await search.execute({"query": "同根共享"}, context=ledger_b)
        check(
            not search_b.failed
            and search_b.meta.get("total") == 1
            and search_b.meta.get("handles") == [saved_b.meta["handle"]],
            f"根乙搜索只覆盖自身报告：{search_b.meta}",
        )
        cross_search = await search.execute({"query": "根甲专属词"}, context=ledger_b)
        check(
            not cross_search.failed and cross_search.meta.get("total") == 0,
            "另一根搜索不到甲根专属内容",
        )
        host_snapshot = Path(str(ledger_a.snapshot_path))
        check(host_snapshot.is_file(), "真实 host 登记表快照写入隔离用户目录")
        reloaded_a = SessionLedger(
            session_id=ledger_a.session_id, snapshot_path=ledger_a.snapshot_path
        )
        reloaded_a.load()
        reload_a = await read.execute(
            {"handle": saved_a.meta["handle"]}, context=reloaded_a
        )
        check(
            not reload_a.failed
            and "根甲专属词" in reload_a.output
            and child_research.id in reload_a.output,
            "真实 host 登记表重载保留原文与作者",
        )
    finally:
        host.shutdown()

    from vsagent.core.agent.execution.loop import AgentLoop
    from vsagent.core.agent.permission import (
        DEFAULT_ASK,
        PLAN_DENY,
        PermissionPolicy,
        Verdict,
        load_disabled,
    )
    from vsagent.core.agent.provider import ProviderConfig
    from vsagent.core.agent.roles.prompt import estimate_tokens
    from vsagent.core.agent.tools import ToolRegistry
    from vsagent.core.event_bus import EventBus
    from vsagent.core.models import Message, Part, PartType, ToolStatus

    class _NoProvider:
        async def stream(self, *args: object, **kwargs: object):
            raise AssertionError("权限测试不应调用模型")
            yield  # pragma: no cover

    orchestrator_tools = set(agents.core_tools("orchestrator", app_root))
    check("read_report" in orchestrator_tools, "主控基础档获得受控报告读取")
    check(
        not ({"save_report", "search_reports"} & orchestrator_tools),
        "主控不获得报告保存与搜索权限",
    )
    check(
        {"registry", "read", "write", "patch", "switch_receptor"}
        <= orchestrator_tools
        and "bash" not in orchestrator_tools,
        "主控保留登记表、文件工具与切换受体，不恢复 bash",
    )
    check(
        set(read.spec.parameters["properties"])
        == {"handle", "offset", "column", "limit"}
        and "path" not in read.spec.parameters["properties"]
        and read.spec.parameters.get("required") == ["handle"]
        and read.spec.parameters.get("additionalProperties") is False,
        "主控读报告只接受受控编号与分页参数，不接受路径",
    )
    check(
        argument_error(
            read.spec,
            {"handle": saved_m.meta["handle"], "path": "/etc/passwd"},
        )
        != "",
        "读报告拒绝额外路径参数",
    )
    check(
        {"write", "patch", "bash"} <= set(DEFAULT_ASK)
        and {"write", "patch", "bash"} <= set(PLAN_DENY),
        "新接口没有放宽写入、修改与命令执行的询问和 Plan 限制",
    )
    policy = PermissionPolicy(default_ask=DEFAULT_ASK, workspace_root=app_root)
    for name in ("write", "patch", "bash"):
        verdict = policy.check(registry.get(name), {}, "Build")
        check(verdict.verdict is Verdict.ASK, f"{name} 仍需用户确认：{verdict.note()}")

    saved_toolset = os.environ.pop(agents.ENV, None)
    try:
        config = ProviderConfig(
            base_url="http://127.0.0.1:1/v1", api_key="x", model="m"
        )
        loop = AgentLoop(
            EventBus(),
            _NoProvider(),
            registry,
            config,
            workspace_root=app_root,
            validator_mode="off",
            policy=PermissionPolicy(default_ask=frozenset()),
            ledger=ledger_a,
        )
        root_specs = loop.tool_specs(root_a)
        root_names = [item["function"]["name"] for item in root_specs]
        check(
            "read_report" in root_names
            and "registry" in root_names
            and "switch_receptor" in root_names
            and "save_report" not in root_names
            and "search_reports" not in root_names,
            f"主控工具发现只枚举已授权工具：{root_names}",
        )
        allowed_root = set(agents.allowed_tools(root_a, app_root) or ())
        check(
            set(root_names) <= allowed_root,
            "发现清单不超过角色授权",
        )
        main_tokens = sum(
            estimate_tokens(json.dumps(item, ensure_ascii=False))
            for item in root_specs
        )
        check(main_tokens <= 8_600, f"主控模型可见工具仍在上限内：{main_tokens}")
        child_names = [
            item["function"]["name"]
            for item in loop.tool_specs(child_research)
        ]
        check(
            {"save_report", "read_report", "search_reports"} <= set(child_names),
            "调研子会话仍发现三件报告工具",
        )
        read_message = root_a.add_message(
            Message(role="assistant", session_id=root_a.id)
        )
        read_part = read_message.add_part(
            Part(
                type=PartType.TOOL,
                tool_name="read_report",
                tool_input={"handle": saved_m.meta["handle"]},
            )
        )
        await loop._execute_tool_once(root_a, read_message, read_part)
        check(
            read_part.tool_status is ToolStatus.COMPLETED
            and "机制专属词" in (read_part.tool_output or ""),
            f"主控经受控入口读取同根子会话报告：{read_part.tool_status}",
        )
        registry_before = entry_count(ledger_a)
        dirs_before = report_dirs(reporting_store.report_root())
        denied_message = root_a.add_message(
            Message(role="assistant", session_id=root_a.id)
        )
        denied_part = denied_message.add_part(
            Part(
                type=PartType.TOOL,
                tool_name="save_report",
                tool_input={
                    "title": "越权写入",
                    "content": "# 不应写入\n\n越权保存词。\n",
                },
            )
        )
        await loop._execute_tool_once(root_a, denied_message, denied_part)
        check(
            denied_part.tool_status is ToolStatus.FAILED
            and "没有装配 save_report" in (denied_part.tool_output or ""),
            f"校验器关闭时主控调用未授权工具仍被执行时拒绝："
            f"{denied_part.tool_status} {denied_part.tool_output}",
        )
        check(
            entry_count(ledger_a) == registry_before
            and report_dirs(reporting_store.report_root()) == dirs_before,
            "越权保存被拒绝且没有生成登记或报告目录",
        )
        registry_tool = registry.get("registry")
        discovered = await registry_tool.execute(
            {}, context=ledger_a, session=root_a
        )
        check(
            not discovered.failed
            and str(saved_m.meta["handle"]) in discovered.output
            and "机制专属词" not in discovered.output,
            "主控通过登记表发现报告元数据而不读取正文",
        )

        disabled_root = extra / "disabled_root"
        disabled_config = disabled_root / ".vsagent" / "tools.toml"
        disabled_config.parent.mkdir(parents=True)
        disabled_config.write_text(
            "[tools]\nread_report = false\n", encoding="utf-8"
        )
        disabled_names, disabled_source = load_disabled(disabled_root)
        check(
            "read_report" in disabled_names and disabled_source == disabled_config,
            "工具开关文件关闭主控读报告",
        )
        disabled_registry = ToolRegistry(disabled=disabled_names)
        disabled_registry.register(registry.get("read_report"))
        disabled_registry.register(registry.get("registry"))
        disabled_loop = AgentLoop(
            EventBus(),
            _NoProvider(),
            disabled_registry,
            config,
            workspace_root=app_root,
            validator_mode="off",
            policy=PermissionPolicy(default_ask=frozenset()),
        )
        disabled_visible = [
            item["function"]["name"]
            for item in disabled_loop.tool_specs(root_a)
        ]
        check(
            disabled_visible == ["registry"],
            f"被关掉的工具不进注册表也不出现在模型清单：{disabled_visible}",
        )
    finally:
        if saved_toolset is not None:
            os.environ[agents.ENV] = saved_toolset
        else:
            os.environ.pop(agents.ENV, None)

    config_root = extra / "role_config_root"
    config_home = extra / "role_config_home"
    (config_root / ".vsagent").mkdir(parents=True)
    (config_home / ".vsagent").mkdir(parents=True)
    original_home = os.environ.get("HOME")
    os.environ["HOME"] = str(config_home)
    agents.reset()
    try:
        check(
            "read_report" in agents.core_tools("orchestrator", config_root)
            and "save_report"
            not in agents.core_tools("orchestrator", config_root),
            "默认配置保留主控只读报告权限",
        )
        (config_root / ".vsagent" / "agents.toml").write_text(
            '[core.orchestrator]\n'
            'tools = ["read", "read_report", "registry"]\n\n'
            "[agents.research]\n"
            'core = "worker_ro"\n'
            'tools = ["chembl", "read_report"]\n',
            encoding="utf-8",
        )
        agents.reset()
        check(
            agents.core_tools("orchestrator", config_root)
            == ("read", "read_report", "registry"),
            "项目配置整段覆盖默认档而不是逐工具合并",
        )
        project_research = agents.role_tools("research", config_root)
        check(
            "read_report" in project_research
            and "chembl" in project_research
            and "save_report" not in project_research
            and "search_reports" not in project_research,
            f"项目配置整段覆盖角色工具：{project_research}",
        )
        (config_home / ".vsagent" / "agents.toml").write_text(
            '[core.orchestrator]\n'
            'tools = ["read", "registry", "switch_receptor"]\n\n'
            "[agents.research]\n"
            'core = "worker_ro"\n'
            'tools = ["search_reports"]\n',
            encoding="utf-8",
        )
        agents.reset()
        check(
            agents.core_tools("orchestrator", config_root)
            == ("read", "registry", "switch_receptor"),
            "用户配置覆盖项目配置",
        )
        user_research = agents.role_tools("research", config_root)
        check(
            "search_reports" in user_research
            and "read_report" not in user_research
            and "chembl" not in user_research,
            f"用户配置整段替换项目角色段：{user_research}",
        )
        bad_root = extra / "bad_agents_root"
        bad_home = extra / "bad_agents_home"
        (bad_root / ".vsagent").mkdir(parents=True)
        bad_home.mkdir()
        os.environ["HOME"] = str(bad_home)
        (bad_root / ".vsagent" / "agents.toml").write_text(
            '[agents.mystery]\ncore = "worker"\ntools = ["read"]\n\n'
            '[agents.research]\ncore = "full"\ntools = []\n',
            encoding="utf-8",
        )
        agents.reset()
        found = agents.problems({"read"}, root=bad_root)
        check(
            any("mystery" in item and "不是已知角色" in item for item in found)
            and any("research" in item and "一个工具都没有" in item for item in found)
            and any("research" in item and "不该用 full" in item for item in found),
            f"配置负例仍被指出：{found}",
        )
    finally:
        agents.reset()
        if original_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = original_home

    corrupt_ledger = SessionLedger(
        session_id="ses_corrupt", snapshot_path=extra / "corrupt.json"
    )
    corrupt_session = Session(id="ses_corrupt", title="损坏检索", depth=0)
    good_report = await save.execute(
        {"title": "可读报告", "content": "# 可读\n\n损坏检索词 正常内容。\n"},
        context=corrupt_ledger,
        session=corrupt_session,
    )
    bad_report = await save.execute(
        {"title": "损坏报告", "content": "# 损坏\n\n损坏检索词 不应出现。\n"},
        context=corrupt_ledger,
        session=corrupt_session,
    )
    bad_entry = corrupt_ledger.get(str(bad_report.meta["handle"]))
    (Path(str(bad_entry.path)) / MANIFEST_FILE).write_text("{broken", encoding="utf-8")
    corrupt_before = entry_count(corrupt_ledger)
    corrupt_dirs = report_dirs(reporting_store.report_root())
    bad_read = await read.execute(
        {"handle": bad_report.meta["handle"]}, context=corrupt_ledger
    )
    check(
        bad_read.failed
        and "损坏报告" not in bad_read.output
        and str(bad_entry.path) not in bad_read.output
        and "不应出现" not in bad_read.output,
        "损坏清单读取失败且不泄露路径或正文",
    )
    check(
        entry_count(corrupt_ledger) == corrupt_before
        and report_dirs(reporting_store.report_root()) == corrupt_dirs,
        "损坏清单失败不改变可用条目与目录",
    )
    corrupt_search = await search.execute(
        {"query": "损坏检索词"}, context=corrupt_ledger
    )
    check(
        not corrupt_search.failed
        and corrupt_search.meta.get("total") == 1
        and corrupt_search.meta.get("unreadable") == 1
        and corrupt_search.meta.get("handles") == [good_report.meta["handle"]]
        and "1 份报告当前无法读取" in corrupt_search.output
        and "不应出现" not in corrupt_search.output,
        f"搜索跳过损坏报告并显示数量：{corrupt_search.output}",
    )

    outside_dir = extra / "outside_report"
    outside_dir.mkdir(parents=True, exist_ok=True)
    (outside_dir / MARKDOWN_FILE).write_text("越界正文\n", encoding="utf-8")
    (outside_dir / MANIFEST_FILE).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": outside_dir.name,
                "title": "越界报告",
                "markdown_file": MARKDOWN_FILE,
                "session_id": "ses_escape",
                "family_id": "ses_escape",
                "role": "research",
                "task_id": "",
                "created_at": 1700000001.0,
                "evidence_refs": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    escape_ledger = SessionLedger(
        session_id="ses_escape", snapshot_path=extra / "escape.json"
    )
    escape_entry = escape_ledger.add(
        "artifact",
        path=outside_dir,
        summary="越界报告",
        meta={
            "kind": REPORT_KIND,
            "id": outside_dir.name,
            "title": "越界报告",
            "file": MARKDOWN_FILE,
            "manifest": MANIFEST_FILE,
            "session_id": "ses_escape",
            "family_id": "ses_escape",
            "role": "research",
            "task_id": "",
            "created_at": 1700000001.0,
            "evidence_refs": [],
        },
    )
    escape_before = entry_count(escape_ledger)
    escape_dirs = report_dirs(reporting_store.report_root())
    escape_read = await read.execute(
        {"handle": str(escape_entry.handle)}, context=escape_ledger
    )
    check(
        escape_read.failed
        and "越出允许目录" in escape_read.output
        and str(outside_dir) not in escape_read.output,
        "工具读取允许目录外的报告被拒绝且不泄露路径",
    )
    check(
        entry_count(escape_ledger) == escape_before
        and report_dirs(reporting_store.report_root()) == escape_dirs,
        "目录越界读取失败不改变条目与目录",
    )

    ref_ledger = SessionLedger(
        session_id="ses_refs", snapshot_path=extra / "refs.json"
    )
    ref_session = Session(id="ses_refs", title="引用会话", depth=0)
    ref_file1 = extra / "ref1.txt"
    ref_file2 = extra / "ref2.txt"
    ref_file1.write_text("参考一\n", encoding="utf-8")
    ref_file2.write_text("参考二\n", encoding="utf-8")
    ref_one = ref_ledger.add("artifact", path=ref_file1, summary="参考一")
    ref_two = ref_ledger.add("artifact", path=ref_file2, summary="参考二")
    dedup_save = await save.execute(
        {
            "title": "去重引用",
            "content": "引用正文。\n",
            "references": [
                str(ref_two.handle),
                str(ref_one.handle),
                str(ref_two.handle),
            ],
        },
        context=ref_ledger,
        session=ref_session,
    )
    check(
        not dedup_save.failed
        and dedup_save.meta.get("evidence_refs")
        == [str(ref_two.handle), str(ref_one.handle)],
        "工具保存引用去重并保持输入顺序",
    )
    dedup_entry = ref_ledger.get(str(dedup_save.meta["handle"]))
    check(
        [str(item) for item in dedup_entry.parents]
        == [str(ref_two.handle), str(ref_one.handle)],
        "引用血缘保序且不自动关联当前受体",
    )
    no_ref_save = await save.execute(
        {"title": "无引用", "content": "无引用正文。\n"},
        context=ref_ledger,
        session=ref_session,
    )
    no_ref_entry = ref_ledger.get(str(no_ref_save.meta["handle"]))
    check(
        not no_ref_save.failed
        and no_ref_entry.meta.get("evidence_refs") == []
        and list(no_ref_entry.parents) == [],
        "无引用报告不自动关联当前受体",
    )
    archived_source = ref_ledger.add("artifact", path=ref_file1, summary="归档来源")
    ref_ledger.archive(archived_source.handle, "已归档")
    ref_before = entry_count(ref_ledger)
    ref_dirs = report_dirs(reporting_store.report_root())
    archived_ref = await save.execute(
        {
            "title": "归档引用",
            "content": "正文。\n",
            "references": [str(archived_source.handle)],
        },
        context=ref_ledger,
        session=ref_session,
    )
    check(
        archived_ref.failed and str(archived_source.handle) in archived_ref.output,
        "归档引用被工具拒绝",
    )
    check(
        entry_count(ref_ledger) == ref_before
        and report_dirs(reporting_store.report_root()) == ref_dirs,
        "归档引用失败不改变条目与目录",
    )

    fail_ledger = SessionLedger(
        session_id="ses_write_fail", snapshot_path=extra / "write_fail.json"
    )
    fail_session = Session(id="ses_write_fail", title="写入失败", depth=0)
    old_saved = await save.execute(
        {"title": "写入失败前", "content": "写入失败前正文。\n"},
        context=fail_ledger,
        session=fail_session,
    )
    old_entry = fail_ledger.get(str(old_saved.meta["handle"]))
    old_entry_path = Path(str(old_entry.path))
    old_text = (old_entry_path / MARKDOWN_FILE).read_text(encoding="utf-8")
    fail_before = entry_count(fail_ledger)
    reports_root = reporting_store.report_root()
    fail_dirs = report_dirs(reports_root)
    blocked_root = extra / "blocked_reports"
    blocked_root.write_text("占用为文件，无法创建报告目录\n", encoding="utf-8")
    reporting_store.report_root = lambda: blocked_root
    try:
        write_fail = await save.execute(
            {"title": "写入失败新报告", "content": "不应写入。\n"},
            context=fail_ledger,
            session=fail_session,
        )
    finally:
        reporting_store.report_root = lambda: reports_root
    check(write_fail.failed, f"存储路径被文件占用时工具如实失败：{write_fail.output}")
    check(
        entry_count(fail_ledger) == fail_before
        and report_dirs(reports_root) == fail_dirs
        and (old_entry_path / MARKDOWN_FILE).read_text(encoding="utf-8") == old_text,
        "写入失败不新增登记、目录或改写旧报告",
    )
    check(
        str(blocked_root) not in write_fail.output,
        "写入失败消息不暴露磁盘路径",
    )

    budget_ledger = SessionLedger(
        session_id="ses_budget", snapshot_path=extra / "budget.json"
    )
    budget_session = Session(id="ses_budget", title="批量检索", depth=0)
    budget_handles: list[str] = []
    for index in range(1, 16):
        budget_saved = await save.execute(
            {
                "title": f"批量检索报告 {index:02d} " + "题" * 180,
                "content": (
                    f"# 批量 {index}\n\n批量检索词 开头命中内容。"
                    + "前" * 120
                    + "\n\n"
                    + "中" * 200
                    + f" 批量尾标-{index:02d}-不展示\n"
                ),
            },
            context=budget_ledger,
            session=budget_session,
        )
        check(not budget_saved.failed, f"保存批量检索报告 {index}")
        budget_handles.append(str(budget_saved.meta.get("handle") or ""))
    collected: list[str] = []
    seen_handles: set[str] = set()
    page_offset = 1
    pages = 0
    while True:
        page = await search.execute(
            {"query": "批量检索词", "offset": page_offset, "limit": 50},
            context=budget_ledger,
        )
        check(not page.failed, f"批量搜索页 {pages + 1} 成功")
        pages += 1
        check(
            len(page.output) <= MODEL_OUTPUT_LIMIT,
            f"批量搜索第 {pages} 页输出不超过上限：{len(page.output)}",
        )
        handles = list(page.meta.get("handles") or [])
        check(
            page.meta.get("returned") == len(handles)
            and page.meta.get("total") == 15
            and page.meta.get("unreadable") == 0,
            f"批量搜索第 {pages} 页元数据一致：{page.meta}",
        )
        check(len(handles) >= 1, f"批量搜索第 {pages} 页至少返回一条")
        for item in handles:
            check(item not in seen_handles, f"批量搜索结果不重复：{item}")
            seen_handles.add(item)
            collected.append(item)
        check("批量尾标" not in page.output, "搜索片段不返回正文尾部全文")
        next_offset = int(page.meta.get("next_offset") or 0)
        if next_offset == 0:
            break
        check(next_offset == page_offset + len(handles), "搜索下一页序号连续")
        page_offset = next_offset
        check(pages < 20, "搜索分页在合理页数内结束")
    check(
        pages >= 2 and set(collected) == set(budget_handles),
        f"批量搜索分页覆盖全部 15 份报告，页数 {pages}",
    )

    long_ledger = SessionLedger(
        session_id="ses_longline", snapshot_path=extra / "longline.json"
    )
    long_session = Session(id="ses_longline", title="超长单行", depth=0)
    tail_marker = "尾标-UNIQUE-9f3a"
    long_line = "中" * (2 * MODEL_OUTPUT_LIMIT + 500) + tail_marker
    check(
        len(long_line) > 2 * MODEL_OUTPUT_LIMIT,
        "构造的中文单行长度超过两倍输出上限",
    )
    long_saved = await save.execute(
        {"title": "超长单行中文报告", "content": long_line},
        context=long_ledger,
        session=long_session,
    )
    check(not long_saved.failed, "保存超长单行中文报告")
    long_handle = str(long_saved.meta["handle"])
    default_page = await read.execute(
        {"handle": long_handle, "offset": 1, "limit": 200}, context=long_ledger
    )
    check(
        not default_page.failed
        and default_page.meta.get("column") == 1
        and default_page.meta.get("next_offset") == 1
        and int(default_page.meta.get("next_column") or 0) > 1
        and len(default_page.output) <= MODEL_OUTPUT_LIMIT,
        "不传 column 时默认从第 1 列读取并给出等价行内续读位置",
    )
    reconstructed = ""
    column = 1
    line_pages = 0
    while True:
        page = await read.execute(
            {
                "handle": long_handle,
                "offset": 1,
                "column": column,
                "limit": 200,
            },
            context=long_ledger,
        )
        check(not page.failed, f"读取超长单行第 {line_pages + 1} 页成功")
        line_pages += 1
        check(
            len(page.output) <= MODEL_OUTPUT_LIMIT,
            f"超长单行第 {line_pages} 页计入标题行号提示后不超过上限：{len(page.output)}",
        )
        check(
            page.meta.get("offset") == 1
            and page.meta.get("column") == column
            and page.meta.get("end") == 1
            and page.meta.get("total_lines") == 1,
            f"超长单行分页元数据保留行号：{page.meta}",
        )
        page_lines = page.output.splitlines()
        label_index = next(
            (
                index
                for index, text in enumerate(page_lines)
                if text.startswith("正文（第 ")
            ),
            -1,
        )
        check(
            label_index >= 1 and label_index + 1 < len(page_lines),
            f"超长单行第 {line_pages} 页包含正文行号区",
        )
        body_lines = page_lines[label_index + 1 : -1]
        check(
            bool(body_lines)
            and all(line.startswith("     1 | ") for line in body_lines),
            f"超长单行第 {line_pages} 页正文行号保持第 1 行",
        )
        piece = "".join(line[len("     1 | ") :] for line in body_lines)
        check(piece != "", f"超长单行第 {line_pages} 页片段非空")
        reconstructed += piece
        next_offset = int(page.meta.get("next_offset") or 0)
        next_column = int(page.meta.get("next_column") or 0)
        complete = bool(page.meta.get("complete"))
        if next_offset == 0:
            check(
                next_column == 0
                and complete
                and "已到报告末尾" in page.output
                and "本页未展示全文" not in page.output,
                f"超长单行结束页状态明确：{page.output[-120:]}",
            )
            check(
                tail_marker in piece and tail_marker in reconstructed,
                "超长单行逐页读取到达唯一尾标",
            )
            break
        check(
            complete is False
            and next_offset == 1
            and next_column == column + len(piece)
            and "本行尚未读完，本页未展示全文" in page.output
            and f"offset={next_offset}, column={next_column}" in page.output,
            f"超长单行第 {line_pages} 页明确下一页行内位置：{page.meta}",
        )
        check(
            tail_marker not in piece,
            f"超长单行第 {line_pages} 页尚未到尾标",
        )
        column = next_column
        check(line_pages < 20, "超长单行续读在合理页数内结束")
    check(
        line_pages >= 3,
        f"超长单行需要至少三页续读，实际 {line_pages} 页",
    )
    check(
        reconstructed == long_line,
        "逐页拼接与原始超长单行逐字符一致，无跳过无重复",
    )


def run_extra(work: Path) -> None:
    extra = work / "integration"
    extra.mkdir()
    original_home = os.environ.get("HOME")
    original_root = reporting_store.report_root
    (extra / "home").mkdir()
    os.environ["HOME"] = str(extra / "home")
    reporting_store.report_root = lambda: extra / "reports"
    try:
        asyncio.run(run_extra_async(extra))
    finally:
        if original_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = original_home
        reporting_store.report_root = original_root


def run() -> None:
    PROBE.mkdir(parents=True, exist_ok=True)
    original_root = reporting_store.report_root
    with tempfile.TemporaryDirectory(dir=PROBE) as folder:
        work = Path(folder)
        reports = work / "reports"
        reporting_store.report_root = lambda: reports
        try:
            asyncio.run(run_async(work))
            run_extra(work)
        finally:
            reporting_store.report_root = original_root
    print(f"通过 {len(CHECKS)} 项检查")


if __name__ == "__main__":
    run()
