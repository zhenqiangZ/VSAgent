from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.research.reporting import (  # noqa: E402
    MANIFEST_FILE,
    MARKDOWN_FILE,
    REPORT_KIND,
    ReportError,
    read_report,
    save_report,
)
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402

PROBE = ROOT / ".probe" / "research_reporting"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def expect_report_error(action, label: str) -> None:
    try:
        action()
    except ReportError as error:
        CHECKS.append(f"{label}：{error}")
        return
    raise AssertionError(f"{label}：没有抛出 ReportError")


def entry_count(ledger: SessionLedger) -> int:
    return len(ledger.entries(include_archived=True, include_inactive=True))


def run() -> None:
    PROBE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=PROBE) as folder:
        work = Path(folder)
        reports = work / "reports"
        ledger_a = SessionLedger(
            session_id="ses_a", snapshot_path=work / "ledger-a.json"
        )
        source_file = work / "source.txt"
        source_file.write_text("来源产物\n", encoding="utf-8")
        receptor = ledger_a.add("receptor", summary="靶点受体")
        source = ledger_a.add(
            "artifact", path=source_file, summary="分析表", parents=[receptor]
        )

        markdown = "# 研究报告\n\n结论：候选 **A** 更优。\n\n保留尾随空格  \n第二段。\n"
        saved = save_report(
            ledger_a,
            title="中文报告",
            markdown=markdown,
            session_id="ses_a",
            role="analysis",
            task_id="task-001",
            evidence_refs=[str(source.handle)],
            root=reports,
            created_at=1700000000.0,
        )
        check(saved.id.startswith("rpt-"), "服务端生成报告编号")
        check(saved.created_at == 1700000000.0, "保存服务端时间")
        check(saved.evidence_refs == (str(source.handle),), "只登记显式给出的有效引用")
        check((saved.directory / MARKDOWN_FILE).is_file(), "写入原始 Markdown 文件")
        check((saved.directory / MANIFEST_FILE).is_file(), "写入报告元数据文件")

        entry = ledger_a.get(saved.handle)
        check(entry.handle.kind == "artifact", "报告登记为 artifact")
        check(entry.meta.get("kind") == REPORT_KIND, "登记产物类型为 Markdown 报告")
        check(entry.meta.get("id") == saved.id, "登记表保存服务端编号")
        check(entry.meta.get("title") == "中文报告", "登记表保存标题")
        check(entry.meta.get("session_id") == "ses_a", "登记表保存会话")
        check(entry.meta.get("role") == "analysis", "登记表保存角色")
        check(entry.meta.get("task_id") == "task-001", "登记表保存任务")
        check(entry.meta.get("created_at") == 1700000000.0, "登记表保存时间")
        check(
            entry.meta.get("evidence_refs") == [str(source.handle)],
            "登记表保存有效显式引用",
        )
        check(
            [str(item) for item in entry.parents] == [str(source.handle)],
            "来源引用写入产物血缘",
        )

        loaded = read_report(saved.handle, ledger_a, root=reports)
        check(loaded.id == saved.id, "读取报告编号")
        check(loaded.title == "中文报告", "中文标题往返一致")
        check(loaded.markdown == markdown, "中文 Markdown 与换行原样往返")
        check(loaded.session_id == "ses_a", "读取会话")
        check(loaded.role == "analysis", "读取角色")
        check(loaded.task_id == "task-001", "读取任务")
        check(loaded.created_at == 1700000000.0, "读取时间")
        check(loaded.evidence_refs == saved.evidence_refs, "读取来源引用")
        check(loaded.directory == saved.directory.resolve(), "读取报告目录")

        second_markdown = "# 第二版\n\n同名报告的新内容。\n"
        second = save_report(
            ledger_a,
            title="中文报告",
            markdown=second_markdown,
            session_id="ses_a",
            role="analysis",
            task_id="task-002",
            evidence_refs=[str(source.handle)],
            root=reports,
            created_at=1700000001.0,
        )
        check(second.handle != saved.handle, "同名报告生成新 handle")
        check(second.directory != saved.directory, "同名报告生成新目录")
        check(
            read_report(saved.handle, ledger_a, root=reports).markdown == markdown,
            "同名保存不覆盖旧报告",
        )
        check(
            read_report(second.handle, ledger_a, root=reports).markdown == second_markdown,
            "新报告保留独立内容",
        )

        ledger_b = SessionLedger(
            session_id="ses_b", snapshot_path=work / "ledger-b.json"
        )
        expect_report_error(
            lambda: read_report(saved.handle, ledger_b, root=reports),
            "另一个会话不能读取本会话报告",
        )
        before_dirs = sorted(path.name for path in reports.iterdir())
        expect_report_error(
            lambda: save_report(
                ledger_b,
                title="会话错配",
                markdown="# 正文\n",
                session_id="ses_a",
                role="analysis",
                task_id="task-x",
                evidence_refs=[],
                root=reports,
            ),
            "写入会话与登记表不一致被拒绝",
        )
        check(entry_count(ledger_b) == 0, "跨会话写入失败不登记")
        check(
            sorted(path.name for path in reports.iterdir()) == before_dirs,
            "跨会话写入失败不新建报告目录",
        )

        before_count = entry_count(ledger_a)
        before_dirs = sorted(path.name for path in reports.iterdir())

        def save_with_refs(refs):
            return save_report(
                ledger_a,
                title="引用检查",
                markdown="# 正文\n",
                session_id="ses_a",
                role="analysis",
                task_id="task-003",
                evidence_refs=refs,
                root=reports,
            )

        expect_report_error(
            lambda: save_with_refs(["artifact#999"]), "不存在的来源引用被拒绝"
        )
        check(entry_count(ledger_a) == before_count, "不存在引用失败不假登记")
        check(
            sorted(path.name for path in reports.iterdir()) == before_dirs,
            "不存在引用失败不新建报告目录",
        )
        expect_report_error(
            lambda: save_with_refs(["../secret.txt"]), "路径穿越形式的来源引用被拒绝"
        )
        check(entry_count(ledger_a) == before_count, "非法引用失败不假登记")

        dead = ledger_a.add("artifact", path=source_file, summary="失效产物")
        ledger_a.invalidate(dead.handle, "不再适用")
        before_count = entry_count(ledger_a)
        before_dirs = sorted(path.name for path in reports.iterdir())
        expect_report_error(
            lambda: save_with_refs([str(dead.handle)]), "已失效的来源引用被拒绝"
        )
        check(entry_count(ledger_a) == before_count, "失效引用失败不假登记")
        check(
            sorted(path.name for path in reports.iterdir()) == before_dirs,
            "失效引用失败不新建报告目录",
        )

        ledger_a.invalidate(second.handle, "报告失效")
        expect_report_error(
            lambda: read_report(second.handle, ledger_a, root=reports),
            "已失效的报告不可读取",
        )
        expect_report_error(
            lambda: read_report("artifact#9999", ledger_a, root=reports),
            "不存在的报告引用不可读取",
        )
        expect_report_error(
            lambda: read_report("../report.md", ledger_a, root=reports),
            "非法 handle 不可读取",
        )

        outside = work / "outside"
        outside.mkdir()
        (outside / MARKDOWN_FILE).write_text("越界内容\n", encoding="utf-8")
        (outside / MANIFEST_FILE).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "id": outside.name,
                    "title": "越界报告",
                    "markdown_file": MARKDOWN_FILE,
                    "session_id": "ses_a",
                    "role": "analysis",
                    "task_id": "task-out",
                    "created_at": 1.0,
                    "evidence_refs": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        outside_entry = ledger_a.add(
            "artifact",
            path=outside,
            summary="越界报告",
            meta={"kind": REPORT_KIND, "id": outside.name},
        )
        expect_report_error(
            lambda: read_report(outside_entry.handle, ledger_a, root=reports),
            "登记路径在报告目录之外时拒绝读取",
        )

        bad_dir = reports / "rpt-bad"
        bad_dir.mkdir()
        (bad_dir / MANIFEST_FILE).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "id": bad_dir.name,
                    "title": "坏元数据",
                    "markdown_file": "../escape.md",
                    "session_id": "ses_a",
                    "role": "analysis",
                    "task_id": "task-bad",
                    "created_at": 1.0,
                    "evidence_refs": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        bad_entry = ledger_a.add(
            "artifact",
            path=bad_dir,
            summary="坏元数据报告",
            meta={"kind": REPORT_KIND, "id": bad_dir.name},
        )
        expect_report_error(
            lambda: read_report(bad_entry.handle, ledger_a, root=reports),
            "元数据中的路径穿越被拒绝",
        )

        escape_manifest = work / "escape-manifest.json"
        escape_manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "id": "rpt-symlink",
                    "title": "符号链接元数据",
                    "markdown_file": MARKDOWN_FILE,
                    "session_id": "ses_a",
                    "role": "analysis",
                    "task_id": "",
                    "created_at": 1.0,
                    "evidence_refs": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        symlink_dir = reports / "rpt-symlink"
        symlink_dir.mkdir()
        (symlink_dir / MANIFEST_FILE).symlink_to(escape_manifest)
        symlink_entry = ledger_a.add(
            "artifact",
            path=symlink_dir,
            summary="符号链接元数据报告",
            meta={
                "kind": REPORT_KIND,
                "id": symlink_dir.name,
                "session_id": "ses_a",
            },
        )
        expect_report_error(
            lambda: read_report(symlink_entry.handle, ledger_a, root=reports),
            "元数据文件符号链接越出报告目录被拒绝",
        )

        shared_ledger = SessionLedger(
            session_id="ses_family", snapshot_path=work / "ledger-shared.json"
        )
        shared_entry = shared_ledger.add(
            "artifact",
            path=saved.directory,
            summary="共享的报告",
            meta={
                "kind": REPORT_KIND,
                "id": saved.id,
                "session_id": "ses_a",
            },
        )
        shared_loaded = read_report(shared_entry.handle, shared_ledger, root=reports)
        check(
            shared_loaded.session_id == "ses_a" and shared_loaded.markdown == markdown,
            "共享登记表读取时清单与条目会话一致即可",
        )

        mismatch_ledger = SessionLedger(
            session_id="ses_a", snapshot_path=work / "ledger-mismatch.json"
        )
        mismatch_entry = mismatch_ledger.add(
            "artifact",
            path=saved.directory,
            summary="会话不一致的报告",
            meta={
                "kind": REPORT_KIND,
                "id": saved.id,
                "session_id": "ses_other",
            },
        )
        expect_report_error(
            lambda: read_report(mismatch_entry.handle, mismatch_ledger, root=reports),
            "清单会话与登记条目会话不一致被拒绝",
        )

        untasked = save_report(
            ledger_a,
            title="无任务报告",
            markdown="## 无正式任务\n\n正文。\n",
            session_id="ses_a",
            role="analysis",
            root=reports,
        )
        check(untasked.task_id == "", "无正式任务时任务编号为空")
        untasked_manifest = json.loads(
            (untasked.directory / MANIFEST_FILE).read_text(encoding="utf-8")
        )
        check(untasked_manifest.get("task_id") == "", "清单如实保存空任务编号")
        check(
            ledger_a.get(untasked.handle).meta.get("task_id") == "",
            "登记条目如实保存空任务编号",
        )
        check(
            read_report(untasked.handle, ledger_a, root=reports).task_id == "",
            "空任务编号读写一致",
        )

        def save_for_case(label: str):
            result = save_report(
                ledger_a,
                title=f"一致性 {label}",
                markdown=f"# {label}\n\n正文。\n",
                session_id="ses_a",
                role="analysis",
                task_id="task-consistency",
                evidence_refs=[str(source.handle)],
                root=reports,
                created_at=1700000101.0,
            )
            return result, ledger_a.get(result.handle)

        meta_bad_values = {
            "id": "rpt-other",
            "title": "不一致标题",
            "role": "pocket",
            "task_id": "task-other",
            "created_at": 1700000102.0,
            "evidence_refs": [],
            "file": "other.md",
            "manifest": "other.json",
        }
        for field, bad_value in meta_bad_values.items():
            case_report, case_entry = save_for_case(f"meta-{field}")
            case_entry.meta[field] = bad_value
            expect_report_error(
                lambda case_report=case_report: read_report(
                    case_report.handle, ledger_a, root=reports
                ),
                f"登记条目 {field} 与清单不一致被拒绝",
            )

        id_report, _ = save_for_case("manifest-id")
        id_manifest_path = id_report.directory / MANIFEST_FILE
        id_manifest = json.loads(id_manifest_path.read_text(encoding="utf-8"))
        id_manifest["id"] = "rpt-mismatch"
        id_manifest_path.write_text(
            json.dumps(id_manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        expect_report_error(
            lambda: read_report(id_report.handle, ledger_a, root=reports),
            "清单编号与目录不一致被拒绝",
        )

        malformed, _ = save_for_case("manifest-json")
        (malformed.directory / MANIFEST_FILE).write_text("{bad", encoding="utf-8")
        expect_report_error(
            lambda: read_report(malformed.handle, ledger_a, root=reports),
            "清单不是合法 JSON 被拒绝",
        )

        wrong_manifest_type, _ = save_for_case("manifest-type")
        (wrong_manifest_type.directory / MANIFEST_FILE).write_text(
            "[]", encoding="utf-8"
        )
        expect_report_error(
            lambda: read_report(wrong_manifest_type.handle, ledger_a, root=reports),
            "清单顶层类型错误被拒绝",
        )

        missing_manifest, _ = save_for_case("manifest-missing")
        (missing_manifest.directory / MANIFEST_FILE).unlink()
        expect_report_error(
            lambda: read_report(missing_manifest.handle, ledger_a, root=reports),
            "清单文件缺失被拒绝",
        )

        bad_markdown_type, _ = save_for_case("markdown-type")
        markdown_manifest_path = bad_markdown_type.directory / MANIFEST_FILE
        markdown_manifest = json.loads(
            markdown_manifest_path.read_text(encoding="utf-8")
        )
        markdown_manifest["markdown_file"] = 123
        markdown_manifest_path.write_text(
            json.dumps(markdown_manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        expect_report_error(
            lambda: read_report(bad_markdown_type.handle, ledger_a, root=reports),
            "清单正文文件名类型错误被拒绝",
        )

        missing_markdown, _ = save_for_case("markdown-missing")
        (missing_markdown.directory / MARKDOWN_FILE).unlink()
        expect_report_error(
            lambda: read_report(missing_markdown.handle, ledger_a, root=reports),
            "正文文件缺失被拒绝",
        )

        invalid_utf8, _ = save_for_case("markdown-utf8")
        (invalid_utf8.directory / MARKDOWN_FILE).write_bytes(b"\xff\xfe\x00")
        expect_report_error(
            lambda: read_report(invalid_utf8.handle, ledger_a, root=reports),
            "正文非法 UTF-8 被拒绝",
        )

        directory_markdown, _ = save_for_case("markdown-directory")
        (directory_markdown.directory / MARKDOWN_FILE).unlink()
        (directory_markdown.directory / MARKDOWN_FILE).mkdir()
        expect_report_error(
            lambda: read_report(directory_markdown.handle, ledger_a, root=reports),
            "正文路径是目录被拒绝",
        )

        outside_markdown = work / "outside-markdown.md"
        outside_markdown.write_text("越界正文\n", encoding="utf-8")
        linked_markdown, _ = save_for_case("markdown-symlink")
        (linked_markdown.directory / MARKDOWN_FILE).unlink()
        (linked_markdown.directory / MARKDOWN_FILE).symlink_to(outside_markdown)
        expect_report_error(
            lambda: read_report(linked_markdown.handle, ledger_a, root=reports),
            "正文符号链接越出报告目录被拒绝",
        )

        linked_directory = work / "reports" / "rpt-linked-directory"
        linked_directory.symlink_to(outside)
        linked_entry = ledger_a.add(
            "artifact",
            path=linked_directory,
            summary="符号链接报告目录",
            meta={"kind": REPORT_KIND, "id": linked_directory.name},
        )
        expect_report_error(
            lambda: read_report(linked_entry.handle, ledger_a, root=reports),
            "报告目录符号链接越界被拒绝",
        )

        ordinary = ledger_a.add("artifact", path=source_file, summary="普通分析表")
        expect_report_error(
            lambda: read_report(ordinary.handle, ledger_a, root=reports),
            "非报告类型产物不能按报告读取",
        )

        before_count = entry_count(ledger_a)
        before_dirs = sorted(path.name for path in reports.iterdir())
        expect_report_error(
            lambda: read_report(malformed.handle, ledger_a, root=reports),
            "损坏清单重复读取仍失败",
        )
        check(
            entry_count(ledger_a) == before_count
            and sorted(path.name for path in reports.iterdir()) == before_dirs,
            "读取损坏报告失败不改变登记条目与目录",
        )

        reports_refs = work / "reports_refs"
        ledger_refs = SessionLedger(
            session_id="ses_refs", snapshot_path=work / "ledger-refs.json"
        )
        receptor = ledger_refs.add("receptor", summary="当前受体")
        first_source = ledger_refs.add("artifact", path=source_file, summary="来源一")
        second_source = ledger_refs.add("artifact", path=source_file, summary="来源二")
        ordered = save_report(
            ledger_refs,
            title="引用去重保序",
            markdown="# 引用\n\n正文。\n",
            session_id="ses_refs",
            role="analysis",
            evidence_refs=[
                str(second_source.handle),
                str(first_source.handle),
                str(second_source.handle),
            ],
            root=reports_refs,
        )
        check(
            ordered.evidence_refs
            == (str(second_source.handle), str(first_source.handle)),
            "引用去重并保持首次出现顺序",
        )
        ordered_entry = ledger_refs.get(ordered.handle)
        check(
            [str(item) for item in ordered_entry.parents]
            == [str(second_source.handle), str(first_source.handle)],
            "去重保序后的引用写入血缘",
        )
        check(
            str(receptor.handle) not in [str(item) for item in ordered_entry.parents],
            "显式引用时不自动挂当前受体",
        )
        no_refs = save_report(
            ledger_refs,
            title="无引用报告",
            markdown="# 无引用\n\n正文。\n",
            session_id="ses_refs",
            role="analysis",
            root=reports_refs,
        )
        check(
            [str(item) for item in ledger_refs.get(no_refs.handle).parents] == [],
            "无引用时不自动关联当前受体",
        )
        archived_source = ledger_refs.add(
            "artifact", path=source_file, summary="归档来源"
        )
        ledger_refs.archive(archived_source.handle, "已归档")
        before_count = entry_count(ledger_refs)
        before_dirs = sorted(path.name for path in reports_refs.iterdir())
        expect_report_error(
            lambda: save_report(
                ledger_refs,
                title="归档引用",
                markdown="# 归档\n\n正文。\n",
                session_id="ses_refs",
                role="analysis",
                evidence_refs=[str(archived_source.handle)],
                root=reports_refs,
            ),
            "归档来源引用被拒绝",
        )
        check(
            entry_count(ledger_refs) == before_count
            and sorted(path.name for path in reports_refs.iterdir()) == before_dirs,
            "归档引用失败不新增登记或目录",
        )

        locked_root = work / "reports_locked"
        locked_existing = save_report(
            ledger_a,
            title="锁目录旧报告",
            markdown="# 旧版本\n\n旧内容。\n",
            session_id="ses_a",
            role="analysis",
            root=locked_root,
            created_at=1700000200.0,
        )
        blocked_root = work / "reports_blocked"
        blocked_root.write_text("占用为文件，无法创建报告目录\n", encoding="utf-8")
        before_count = entry_count(ledger_a)
        before_dirs = sorted(path.name for path in locked_root.iterdir())
        write_failed = False
        try:
            save_report(
                ledger_a,
                title="锁目录新报告",
                markdown="# 新版本\n\n新内容。\n",
                session_id="ses_a",
                role="analysis",
                root=blocked_root,
            )
        except (ReportError, OSError):
            write_failed = True
        check(write_failed, "报告存储路径被文件占用时保存失败")
        check(entry_count(ledger_a) == before_count, "写入失败不增加登记条目")
        check(
            sorted(path.name for path in locked_root.iterdir()) == before_dirs,
            "写入失败不留下新报告目录",
        )
        check(
            read_report(locked_existing.handle, ledger_a, root=locked_root).markdown
            == "# 旧版本\n\n旧内容。\n",
            "写入失败不改变旧报告原文",
        )

    print(f"通过 {len(CHECKS)} 项检查")


if __name__ == "__main__":
    run()
