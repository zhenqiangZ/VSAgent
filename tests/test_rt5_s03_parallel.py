"""RT5-S03 并行契约测试：工具输出、结果引用、统一投影与按需恢复。

全部使用合成夹具、临时目录与临时会话；不读取真实用户会话或密钥。
覆盖 RT5-S03-1 至 RT5-S03-4 与 C3/C8 集成契约。
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-s03-", dir=ROOT / ".probe"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "fixtures" / "rt5_parallel"))

from vsagent.core.agent.execution import read_cache  # noqa: E402
from vsagent.core.agent.execution.read_cache import ReadCache, ResultReadService  # noqa: E402
from vsagent.core.agent.execution.result_projection import (  # noqa: E402
    ResultMeta,
    build_recovery_notice,
    complement_ranges,
    detect_format,
    project_text,
    select_text,
)
from vsagent.core.agent.execution.result_store import (  # noqa: E402
    CONTRACT_FIELDS,
    ResultStore,
    is_deliverable_result_ref,
)
from vsagent.core.agent.execution import spawn  # noqa: E402
from vsagent.core.agent.roles import prompt as prompt_mod  # noqa: E402
from vsagent.core.agent.roles.prompt import (  # noqa: E402
    project_tool_part,
    tool_output_observation,
    translate_message,
)
from vsagent.core.agent.tools import BashTool  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus  # noqa: E402
from rt5_contract_stubs import CONTRACT_VERSION, ToolResultRef  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "rt5_parallel"
BOUNDARY = FIXTURES / "02_output_boundary"
CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def temp_store(name: str, **kwargs) -> ResultStore:
    root = WORK / name
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    return ResultStore(root=root, **kwargs)


def make_part(call_id: str, content: str, **meta) -> Part:
    return Part(
        id=call_id,
        type=PartType.TOOL,
        tool_name="bash",
        tool_status=ToolStatus.COMPLETED,
        tool_input={"command": "synthetic"},
        tool_output=content,
        tool_meta=dict(meta),
    )


def make_session(name: str, task_id: str = "task_a", attempt: int = 1) -> Session:
    session = Session(id=name, title=name, task_id=task_id, task_attempt=attempt)
    return session


def attach(session: Session, part: Part) -> Message:
    message = Message(role="assistant", session_id=session.id)
    message.add_part(Part(type=PartType.STEP_START, text="1 · synthetic"))
    message.add_part(part)
    session.add_message(message)
    return message


def assert_partition(visible, omitted, total: int, label: str) -> None:
    visible = [list(item) for item in visible]
    omitted = [list(item) for item in omitted]
    check(visible == sorted(visible), f"{label} visible_ranges 有序")
    check(omitted == sorted(omitted), f"{label} omitted_ranges 有序")
    for name, ranges in (("visible", visible), ("omitted", omitted)):
        for start, end in ranges:
            check(0 <= start < end <= total, f"{label} {name} 区间合法：{[start, end]}")
    combined = sorted([*visible, *omitted])
    cursor = 0
    for start, end in combined:
        check(start == cursor, f"{label} 区间无重叠无缺口：cursor={cursor} got={start}")
        cursor = end
    check(cursor == total, f"{label} 区间覆盖全文：{cursor}/{total}")
    check(complement_ranges(visible, total) == omitted, f"{label} 补集一致")


def test_contract_and_store_binding() -> None:
    check(CONTRACT_VERSION == "rt5-parallel-contracts/1.0.0", "C3 契约版本冻结")
    check(set(ToolResultRef.__annotations__) == set(CONTRACT_FIELDS), "结果引用字段与 C3 一致")
    store = temp_store("store-binding")
    session = make_session("ses_bind", task_id="task_bind", attempt=2)
    part = make_part("call_bind", "alpha,beta\n1,2\n3,4\n")
    attach(session, part)
    ref = store.record_part(session, part)
    assert ref is not None
    check(set(ref) == set(CONTRACT_FIELDS), "返回引用只含 C3 冻结字段")
    check(ref["result_id"].startswith("result_"), "result_id 由框架生成")
    check(ref["session_id"] == "ses_bind" and ref["task_id"] == "task_bind", "绑定会话与任务")
    check(ref["attempt"] == 2 and ref["call_id"] == "call_bind", "绑定尝试与调用")
    check(ref["format"] == "csv" and ref["status"] == "success", "格式与状态正确")
    check(ref["source_complete"] and ref["stored"] and ref["recoverable"], "完整结果可恢复")
    check(ref["total_chars"] == len(part.tool_output), "total_chars 为原文字符数")
    check(ref["visible_chars"] == sum(b - a for a, b in ref["visible_ranges"]), "visible_chars 与区间一致")
    check(not is_deliverable_result_ref(ref), "结果引用不自动成为正式交付")
    # 模型不能伪造引用
    forged = store.read("result_model_made_up", {"kind": "chars", "start": 0, "end": 1})
    check(forged["status"] == "denied" and forged["reason"] == "not_found", "伪造引用被拒绝")
    # 元数据索引不写正文
    meta_files = list((WORK / "store-binding").rglob("*.json"))
    check(len(meta_files) == 1, "每个结果一份元数据索引")
    raw_meta = meta_files[0].read_text(encoding="utf-8")
    check("alpha,beta" not in raw_meta and "1,2" not in raw_meta, "元数据索引不含正文")
    snapshot = json.dumps(store.snapshot(), ensure_ascii=False)
    check("alpha,beta" not in snapshot, "快照不含正文")
    # 错误结果同样保存并可投影
    error_part = make_part("call_err", "Traceback (most recent call last):\nValueError: synthetic\n")
    error_part.tool_status = ToolStatus.FAILED
    attach(session, error_part)
    error_ref = store.record_part(session, error_part)
    assert error_ref is not None
    check(error_ref["status"] == "error" and error_ref["format"] == "log", "失败结果也保存为 error/log")
    check(store.projection(error_ref["result_id"]) is not None, "失败结果可生成投影")


def test_fixture_manifest_and_expired_reference() -> None:
    manifest = json.loads((BOUNDARY / "boundary_manifest.json").read_text(encoding="utf-8"))
    for item in manifest["files"]:
        path = BOUNDARY / item["path"]
        check(path.is_file(), f"夹具存在：{item['path']}")
        text = path.read_text(encoding="utf-8")
        check(len(text) == item["chars"], f"夹具字符数一致：{item['path']}")
        check(item["tail_marker"] in text, f"夹具尾标记存在：{item['path']}")
    expired = json.loads(
        (FIXTURES / "06_environment_faults" / "expired_reference.json").read_text(encoding="utf-8")
    )
    store = temp_store("expired-check")
    verdict = store.validate_reference(expired)
    check(not verdict["allowed"] and verdict["reason"] == "expired", "过期引用不可恢复")
    cross = store.validate_reference(expired, caller_task_id="other_task")
    check(not cross["allowed"], "跨任务引用校验失败")


def _boundary_path(fmt: str, boundary: str) -> Path:
    suffix = {"json": "json", "csv": "csv", "table": "md", "log": "log", "text": "txt"}[fmt]
    name = f"{fmt}_over.{suffix}" if boundary == "over" else f"{fmt}_{boundary}.{suffix}"
    return BOUNDARY / name


def test_boundary_projection_five_formats() -> None:
    meta = ResultMeta(result_id="result_boundary", version="v1:boundary")
    for fmt in ("json", "csv", "table", "log", "text"):
        for boundary in ("3999", "4000"):
            path = _boundary_path(fmt, boundary)
            text = path.read_text(encoding="utf-8")
            proj = project_text(text, format=fmt, budget=4000, meta=meta)
            check(proj.format == fmt, f"{path.name} 格式识别")
            check(proj.text == text, f"{path.name} 未超预算原样返回")
            check(proj.visible_ranges == [[0, len(text)]], f"{path.name} 全文可见范围")
            check(proj.omitted_ranges == [] and proj.notice == "", f"{path.name} 无省略提示")
            check(proj.complete and proj.closed, f"{path.name} 完整且闭合")
        for boundary in ("4001", "over"):
            path = _boundary_path(fmt, boundary)
            text = path.read_text(encoding="utf-8")
            proj = project_text(text, format=fmt, budget=4000, meta=meta)
            check(len(proj.text) <= 4000, f"{path.name} 投影不超预算：{len(proj.text)}")
            check(proj.format == fmt, f"{path.name} 格式保持")
            assert_partition(proj.visible_ranges, proj.omitted_ranges, len(text), path.name)
            check(proj.visible_chars == sum(b - a for a, b in proj.visible_ranges), f"{path.name} visible_chars 一致")
            check(proj.omitted_ranges and proj.notice, f"{path.name} 有省略范围与提示")
            check("result_boundary" in proj.notice, f"{path.name} 提示带结果引用")
            check("当前展示的是" in proj.notice and "省略范围为" in proj.notice, f"{path.name} 提示含可见/省略范围")
            check("不要仅因显示不全就重跑" in proj.notice, f"{path.name} 提示禁止无谓重跑")
            check("原始结果已保存" in proj.notice, f"{path.name} 说明原始结果已保存")
            if fmt == "json":
                obj = json.loads(proj.text)
                original = json.loads(text)
                check(proj.closed, f"{path.name} JSON 投影合法闭合")
                check(obj["records"] == original["records"], f"{path.name} 保留全部完整记录")
                check(obj["tail_marker"] == original["tail_marker"], f"{path.name} 保留尾标记字段")
                check(obj["_projection"]["omitted_fields"] == ["pad"], f"{path.name} 只省略大字段 pad")
                check(obj["_projection"]["source_complete"] is True, f"{path.name} 元数据标明完整来源")
                check("recovery" in obj["_projection"], f"{path.name} JSON 内含恢复说明")
            elif fmt == "csv":
                body_lines = [line for line in proj.text.splitlines(keepends=True) if not line.startswith("# ")]
                rows = list(csv.reader(io.StringIO("".join(body_lines))))
                check(len(rows) >= 2 and len(rows[0]) == 6, f"{path.name} 保留表头")
                check(all(len(row) == 6 for row in rows), f"{path.name} 每行字段完整")
                check(any("\n" in row[-1] for row in rows), f"{path.name} 引号内换行记录完整保留")
                check("TAIL_" not in "".join(body_lines), f"{path.name} 超大尾记录不伪造")
                tail_pos = text.find("TAIL_")
                check(any(a <= tail_pos < b for a, b in proj.omitted_ranges), f"{path.name} 尾标记在省略范围")
                check("record=" in proj.notice, f"{path.name} 提示给出记录定位")
            elif fmt == "table":
                lines = [line for line in proj.text.splitlines() if line.startswith("|")]
                check(len(lines) >= 3, f"{path.name} 保留表头与行")
                header_cells = [c for c in lines[0].strip().strip("|").split("|")]
                check(all(len([c for c in line.strip().strip("|").split("|")]) == len(header_cells) for line in lines), f"{path.name} 列数一致")
                check("TAIL_" not in proj.text, f"{path.name} 超大尾行不伪造")
                tail_pos = text.find("TAIL_")
                check(any(a <= tail_pos < b for a, b in proj.omitted_ranges), f"{path.name} 尾行在省略范围")
            elif fmt == "log":
                check("Traceback (most recent call last)" in proj.text, f"{path.name} 保留 Traceback")
                check("ValueError: synthetic failure details" in proj.text, f"{path.name} 保留异常类型与消息")
                check("ERROR synthetic job failed" in proj.text, f"{path.name} 保留错误上下文")
                check("TAIL_LOG_" in proj.text, f"{path.name} 保留尾部状态行")
                check("detail: xxx" not in proj.text, f"{path.name} 省略超长 detail 行")
                check("采集时已不完整" not in proj.notice, f"{path.name} 展示层省略不误报采集丢失")
            elif fmt == "text":
                check("Paragraph three" in proj.text and "TAIL_TEXT_" in proj.text, f"{path.name} 保留首尾行")
                check("pad: xxx" not in proj.text, f"{path.name} 省略超长行")
                tail_pos = text.find("TAIL_")
                check(not any(a <= tail_pos < b for a, b in proj.omitted_ranges), f"{path.name} 尾标记保留在可见范围")
                # 可见行必须来自原文完整行，不能半行
                for start, end in proj.visible_ranges:
                    piece = text[start:end]
                    check(piece.endswith("\n") or end == len(text), f"{path.name} 可见范围是完整行")
    # 预算小到放不下一整条记录：给定位，不伪造闭合记录
    json_text = _boundary_path("json", "over").read_text(encoding="utf-8")
    small = project_text(json_text, format="json", budget=120, meta=meta)
    check(not small.closed or "records" in json.loads(small.text), "JSON 极小预算不伪造记录")
    if small.closed:
        check(json.loads(small.text).get("records", []) == [], "JSON 极小预算不含半条记录")
    else:
        check("结果定位" in small.text and "result_boundary" in small.text, "JSON 极小预算给定位")
    for fmt in ("csv", "table"):
        text = _boundary_path(fmt, "over").read_text(encoding="utf-8")
        small = project_text(text, format=fmt, budget=100, meta=meta)
        check(not small.closed, f"{fmt} 极小预算不伪造闭合记录")
        check("结果定位" in small.text, f"{fmt} 极小预算给定位")
        check("rec_001" not in small.text, f"{fmt} 极小预算不含半条记录")


def test_read_selectors_and_no_rerun() -> None:
    store = temp_store("store-selectors")
    session = make_session("ses_read", task_id="task_read", attempt=1)
    text = _boundary_path("csv", "over").read_text(encoding="utf-8")
    executions = {"count": 0}

    def produce() -> str:
        executions["count"] += 1
        return text

    part = make_part("call_csv", produce())
    attach(session, part)
    ref = store.record_part(session, part)
    assert ref is not None
    rid = ref["result_id"]
    lines = text.splitlines(keepends=True)
    r = store.read(rid, {"kind": "lines", "start": 1, "end": 2}, caller_session_id="ses_read", caller_task_id="task_read", attempt=1)
    check(r["status"] == "ok" and r["content"] == "".join(lines[:2]), "按行区间取回原文")
    check(r["visible_ranges"] == [[0, len(lines[0])], [len(lines[0]), len(lines[0]) + len(lines[1])]], "行区间范围准确")
    r = store.read(rid, {"kind": "records", "start": 5, "end": 5}, caller_session_id="ses_read", caller_task_id="task_read", attempt=1)
    check(r["status"] == "ok" and 'synthetic line one for 005' in r["content"], "按记录取回完整记录")
    rows = list(csv.reader(io.StringIO("\n".join(line for line in r["content"].splitlines() if not line.startswith("#")))))
    check(len(rows) == 2 and len(rows[0]) == 6 and len(rows[1]) == 6, "记录读取保留表头与完整字段")
    check("synthetic line two for 005" in rows[1][-1], "引号内换行完整保留")
    r = store.read(rid, {"kind": "field", "record": 5, "column": "note"}, caller_session_id="ses_read", caller_task_id="task_read", attempt=1)
    check(r["status"] == "ok" and r["extra"]["value"] == "synthetic line one for 005\nsynthetic line two for 005", "按字段取回解析值")
    r = store.read(rid, {"kind": "chars", "start": 10, "end": 60}, caller_session_id="ses_read", caller_task_id="task_read", attempt=1)
    check(r["content"] == text[10:60], "按字符区间取回精确片段")
    json_text = _boundary_path("json", "over").read_text(encoding="utf-8")
    jpart = make_part("call_json", json_text)
    attach(session, jpart)
    jref = store.record_part(session, jpart)
    assert jref is not None
    jr = store.read(jref["result_id"], {"kind": "field", "path": "records[2].value"}, caller_session_id="ses_read", caller_task_id="task_read", attempt=1)
    check(jr["status"] == "ok" and jr["content"] == "3.75", "JSON 按字段路径取回")
    jr = store.read(jref["result_id"], {"kind": "field", "path": "tail_marker"}, caller_session_id="ses_read", caller_task_id="task_read", attempt=1)
    check(jr["content"] == '"TAIL_JSON_OVER"', "JSON 尾字段取回")
    table_text = _boundary_path("table", "over").read_text(encoding="utf-8")
    tpart = make_part("call_table", table_text)
    attach(session, tpart)
    tref = store.record_part(session, tpart)
    assert tref is not None
    tr = store.read(tref["result_id"], {"kind": "field", "record": 2, "column": "value"}, caller_session_id="ses_read", caller_task_id="task_read", attempt=1)
    check(tr["status"] == "ok" and tr["content"] == "2.25", "表格按记录字段取回")
    full = store.read(rid, {"kind": "full"}, caller_session_id="ses_read", caller_task_id="task_read", attempt=1)
    check(full["status"] == "ok" and not full["closed"] and full["content"] != text[:4000], "超预算全文请求只给定位")
    check("结果定位" in full["content"], "超预算全文给定位说明")
    store.read(rid, {"kind": "records", "start": 1, "end": 3})
    store.read(rid, {"kind": "lines", "start": 1, "end": 2})
    check(executions["count"] == 1, "补读不需要重跑原程序")


def test_permission_version_expiry_and_capture_loss() -> None:
    store = temp_store("store-perm")
    session = make_session("ses_perm", task_id="task_perm", attempt=1)
    part = make_part("call_perm", "line1\nline2\nline3\n")
    attach(session, part)
    ref = store.record_part(session, part)
    assert ref is not None
    rid = ref["result_id"]
    ok = store.read(rid, {"kind": "chars", "start": 0, "end": 5}, caller_session_id="ses_perm", caller_task_id="task_perm", attempt=1)
    check(ok["status"] == "ok", "同任务授权读取成功")
    cross = store.read(rid, {"kind": "chars", "start": 0, "end": 5}, caller_session_id="ses_perm", caller_task_id="task_other", attempt=1)
    check(cross["status"] == "denied" and cross["reason"] == "cross_task" and cross["content"] == "", "跨任务拒绝且不泄露正文")
    cross_session = store.read(rid, {"kind": "chars", "start": 0, "end": 5}, caller_session_id="ses_other", caller_task_id="task_perm", attempt=1)
    check(cross_session["status"] == "denied" and cross_session["reason"] == "cross_session", "跨会话拒绝")
    cancelled = store.read(rid, {"kind": "chars", "start": 0, "end": 5}, cancelled=True)
    check(cancelled["status"] == "denied" and cancelled["reason"] == "cancelled" and cancelled["content"] == "", "取消后不返回正文")
    new_part = make_part("call_perm", "line1\nline2\nline3 changed\n")
    attach(session, new_part)
    new_ref = store.record_part(session, new_part)
    assert new_ref is not None
    check(new_ref["version"] != ref["version"] and new_ref["result_id"] != rid, "重新执行改变版本与引用")
    old = store.read(rid, {"kind": "chars", "start": 0, "end": 5}, caller_session_id="ses_perm", caller_task_id="task_perm", attempt=1)
    check(old["status"] == "denied" and old["reason"] == "stale_version" and old["content"] == "", "旧版本读取被拒绝")
    stale = store.read(new_ref["result_id"], {"kind": "chars", "start": 0, "end": 5}, expected_version=ref["version"])
    check(stale["status"] == "denied" and stale["reason"] == "stale_version", "旧版本参数不能命中新版本")
    store.revoke(new_ref["result_id"], "revoked_by_user")
    revoked = store.read(new_ref["result_id"], {"kind": "chars", "start": 0, "end": 5})
    check(revoked["status"] == "denied" and revoked["reason"] == "revoked_by_user" and revoked["content"] == "", "撤权后不可补读")
    exp_store = temp_store("store-expiry")
    exp_part = make_part("call_exp", "expired body")
    exp_session = make_session("ses_exp", task_id="task_exp", attempt=1)
    attach(exp_session, exp_part)
    exp_ref = exp_store.record_part(exp_session, exp_part, expiry="2000-01-01T00:00:00Z")
    assert exp_ref is not None
    check(not exp_ref["recoverable"], "过期引用不可恢复")
    exp_read = exp_store.read(exp_ref["result_id"], {"kind": "chars", "start": 0, "end": 7})
    check(exp_read["status"] == "denied" and exp_read["reason"] == "expired" and exp_read["content"] == "", "过期后不可补读")
    clipped = "x" * 100
    loss_part = make_part(
        "call_loss", clipped,
        truncated=True, observed_chars=13000, returned_chars=len(clipped),
        truncation_reason="bash_output_limit", original_locatable=False,
    )
    loss_session = make_session("ses_loss", task_id="task_loss", attempt=1)
    attach(loss_session, loss_part)
    loss_ref = exp_store.record_part(loss_session, loss_part)
    assert loss_ref is not None
    check(not loss_ref["source_complete"] and not loss_ref["stored"] and not loss_ref["recoverable"], "采集丢失标记不可恢复")
    check(loss_ref["total_chars"] == len(clipped), "采集丢失时 total_chars 按保存内容记录")
    loss_desc = exp_store.describe(loss_ref["result_id"])
    check(loss_desc["observed_chars"] == 13000, "保留采集前可观测量")
    loss_proj = exp_store.projection(loss_ref["result_id"])
    assert loss_proj is not None
    check("采集时已不完整" in loss_proj.text and "无法恢复完整范围" in loss_proj.text, "采集丢失提示如实说明")
    loss_read = exp_store.read(loss_ref["result_id"], {"kind": "chars", "start": 0, "end": 10})
    check(loss_read["status"] == "ok" and loss_read["source_complete"] is False and loss_read["complete"] is False, "已保存片段可按实际可用性读取")
    check(loss_read["lost_chars"] == 12900, "读取结果标明丢失量")
    beyond = exp_store.read(loss_ref["result_id"], {"kind": "chars", "start": 0, "end": 101})
    check(beyond["status"] == "error" and "out_of_bounds" in beyond["reason"], "丢失部分不可越界补读")


async def test_cache_locator_full_traversal_and_restart() -> None:
    store = temp_store("store-cache")
    session = make_session("ses_cache", task_id="task_cache", attempt=1)
    text = _boundary_path("text", "over").read_text(encoding="utf-8")
    part = make_part("call_cache", text)
    attach(session, part)
    ref = store.record_part(session, part)
    assert ref is not None
    rid = ref["result_id"]
    service = ResultReadService(store)
    service.note_visible(rid, ref["visible_ranges"], ref["version"])
    visible = await service.read(rid, {"kind": "chars", "start": 0, "end": 20})
    check(visible["replay"] == "locator" and visible["content_suppressed"], "仍在可见范围时只给定位")
    check("未重复展开" in visible["content"] and "Paragraph" not in visible["content"], "定位不重复展开正文")
    service.clear_visible()
    restored = await service.read(rid, {"kind": "chars", "start": 0, "end": 20})
    check(restored["replay"] == "full" and restored["content"] == text[:20], "折叠后恢复必要片段")
    cached = await service.read(rid, {"kind": "chars", "start": 0, "end": 20})
    check(cached["replay"] == "full" and cached.get("cache_hit") is True and cached["content"] == text[:20], "折叠后重复请求命中范围缓存")
    store.revoke(rid, "revoked_after_cache")
    denied = await service.read(rid, {"kind": "chars", "start": 0, "end": 20})
    check(denied["status"] == "denied" and denied["reason"] == "revoked_after_cache" and denied["content"] == "", "撤权后缓存不返还正文")
    # 全文按页完整遍历
    store2 = temp_store("store-full")
    session2 = make_session("ses_full", task_id="task_full", attempt=1)
    full_text = _boundary_path("csv", "over").read_text(encoding="utf-8")
    part2 = make_part("call_full", full_text)
    attach(session2, part2)
    ref2 = store2.record_part(session2, part2)
    assert ref2 is not None
    full = store2.read_full(ref2["result_id"], page_chars=3000)
    check(full["status"] == "ok" and full["complete"] and full["content"] == full_text, "全文分页遍历恢复完整内容")
    check(full["missing_ranges"] == [] and full["duplicate_ranges"] == [], "全文遍历无缺页无重复")
    check(len(full["pages"]) == (len(full_text) + 2999) // 3000, "分页数量正确")
    # 模拟中间缺页：必须报告缺页且不冒充完整
    original_read = store2.read

    def broken_read(result_id, selector, **kwargs):
        if isinstance(selector, dict) and selector.get("kind") == "chars" and selector.get("start") == 3000:
            return {"status": "error", "reason": "synthetic_missing_page", "content": ""}
        return original_read(result_id, selector, **kwargs)

    store2.read = broken_read  # type: ignore[method-assign]
    broken = store2.read_full(ref2["result_id"], page_chars=3000)
    store2.read = original_read  # type: ignore[method-assign]
    check(broken["status"] != "ok" and broken["missing_ranges"] and broken["content"] == "", "缺页被检出且不返回伪全文")
    # 重启：元数据可载入，正文需从会话 Part 重新绑定并校验摘要
    store3 = temp_store("store-restart")
    s3 = make_session("ses_restart", task_id="task_restart", attempt=1)
    p3 = make_part("call_restart", "restart body\n")
    attach(s3, p3)
    ref3 = store3.record_part(s3, p3)
    assert ref3 is not None
    store4 = ResultStore(root=WORK / "store-restart")
    check(store4.load_metadata() == 1, "重启后载入元数据索引")
    unavailable = store4.read(ref3["result_id"], {"kind": "chars", "start": 0, "end": 7})
    check(unavailable["status"] == "denied" and unavailable["reason"] == "content_unavailable", "未绑定正文时按不可用返回")
    check(store4.bind_session(s3) == 1, "从会话 Part 重新绑定正文")
    recovered = store4.read(ref3["result_id"], {"kind": "chars", "start": 0, "end": 7})
    check(recovered["status"] == "ok" and recovered["content"] == "restart", "重启绑定后可补读")
    p3.tool_output = "tampered body\n"
    store5 = ResultStore(root=WORK / "store-restart")
    store5.load_metadata()
    store5.bind_session(s3)
    tampered = store5.read(ref3["result_id"], {"kind": "chars", "start": 0, "end": 7})
    check(tampered["status"] == "denied" and tampered["reason"] == "stale_version", "正文变更后旧版本不可命中")


def test_prompt_injection_observation_and_deletion() -> None:
    store = temp_store("store-prompt")
    session = make_session("ses_prompt", task_id="task_prompt", attempt=1)
    meta = ResultMeta(result_id="r0", recoverable=True)
    check(build_recovery_notice(meta, [[0, 10]], []) == "", "无省略不注入恢复提示")
    text_4000 = _boundary_path("json", "4000").read_text(encoding="utf-8")
    p4000 = make_part("call_p4000", text_4000)
    m4000 = attach(session, p4000)
    ref4000 = store.record_part(session, p4000)
    assert ref4000 is not None
    proj4000 = project_tool_part(p4000)
    check(proj4000.text == text_4000 and proj4000.notice == "", "4000 边界不注入省略提示")
    tool4000 = [item for item in translate_message(m4000) if item.get("role") == "tool"][0]
    check(tool4000["content"] == text_4000, "4000 边界模型消息原样")
    obs4000 = tool_output_observation(p4000)
    check(obs4000["model_chars"] == 4000 and obs4000["truncation_reason"] == "", "4000 边界观测无裁剪")
    text_4001 = _boundary_path("json", "4001").read_text(encoding="utf-8")
    p4001 = make_part("call_p4001", text_4001)
    m4001 = attach(session, p4001)
    ref4001 = store.record_part(session, p4001)
    assert ref4001 is not None
    proj4001 = project_tool_part(p4001)
    check(len(proj4001.text) <= 4000, "4001 模型投影不超预算")
    check(ref4001["result_id"] in proj4001.text, "投影带结果引用")
    check("原始结果已保存" in proj4001.text and "不要仅因显示不全就重跑" in proj4001.text, "可恢复省略提示准确")
    check("当前展示的是" in proj4001.text and "省略范围为" in proj4001.text, "提示包含可见与省略范围")
    tool4001 = [item for item in translate_message(m4001) if item.get("role") == "tool"][0]
    check(tool4001["content"] == proj4001.text, "翻译层使用统一投影")
    obs4001 = tool_output_observation(p4001)
    check(obs4001["model_chars"] <= 4000 and "model_output_limit" in obs4001["truncation_reason"], "观测记录模型投影省略")
    check(obs4001["observed_chars"] == 4001 and obs4001["locatable"] is True, "观测区分原长与可定位")
    # 采集丢失：提示不得误导为可完整恢复
    loss_text = "x" * 5000
    loss_part = make_part(
        "call_prompt_loss", loss_text,
        truncated=True, observed_chars=13000, truncation_reason="bash_output_limit",
        original_locatable=False,
    )
    loss_session = make_session("ses_prompt_loss", task_id="task_prompt_loss", attempt=1)
    attach(loss_session, loss_part)
    loss_ref = store.record_part(loss_session, loss_part)
    assert loss_ref is not None
    loss_proj = project_tool_part(loss_part)
    check("采集时已不完整" in loss_proj.text and "无法恢复完整范围" in loss_proj.text, "采集丢失提示明确")
    check("原始结果已保存" not in loss_proj.text, "采集丢失不声称可完整恢复")
    loss_obs = tool_output_observation(loss_part)
    check(loss_obs["locatable"] is False and "bash_output_limit" in loss_obs["truncation_reason"], "采集丢失观测一致")
    # 未登记结果引用时不伪造读取入口
    bare = make_part("call_bare", "y" * 5000)
    bare_proj = project_tool_part(bare)
    check("result_id=" not in bare_proj.notice, "无真实引用时不提供虚假读取入口")
    # 删除证据：旧二次裁剪符号与专属测试已删除
    source = (ROOT / "vsagent/core/agent/roles/prompt.py").read_text(encoding="utf-8")
    for symbol in ("def truncate_for_model", "def compression_hint", "def compress_tool_output", "def _cut_middle", "DEEP_MARK", "COMPRESS_SAMPLE"):
        check(symbol not in source, f"旧裁剪符号已删除：{symbol}")
    check(not hasattr(prompt_mod, "truncate_for_model") and not hasattr(prompt_mod, "compress_tool_output"), "旧函数不可导入")
    test_agent = (ROOT / "tests/test_agent.py").read_text(encoding="utf-8")
    for symbol in ("truncate_for_model", "compress_tool_output", "check_output_limit", "check_selective_compression"):
        check(symbol not in test_agent, f"旧专属测试引用已删除：{symbol}")
    test_pocket = (ROOT / "tests/test_pocket_python.py").read_text(encoding="utf-8")
    check("truncate_for_model" not in test_pocket, "test_pocket_python 旧入口引用已删除")


async def test_three_layers_and_parent_summary() -> None:
    store = temp_store("store-layers")
    session = make_session("ses_layers", task_id="task_layers", attempt=1)
    # 采集端超过安全上限：原始/采集/保存/可见必须分别记录
    result = await BashTool(cwd=ROOT, timeout=20).run(
        {"command": "head -c 13000 /dev/zero | tr '\\0' x"}
    )
    check(result.meta.get("truncated") is True, "Bash 超安全上限标记采集截断")
    observed = result.meta.get("observed_chars", 0)
    saved = len(result.output)
    check(observed >= 13000 and saved < observed, "采集端原始长度与保存长度分离")
    check(result.meta.get("original_locatable") is False, "采集截断原文不可定位")
    big_part = make_part("call_big", result.output, **dict(result.meta))
    attach(session, big_part)
    big_ref = store.record_part(session, big_part)
    assert big_ref is not None
    check(big_ref["source_complete"] is False and big_ref["recoverable"] is False, "采集截断结果不可完整恢复")
    check(big_ref["total_chars"] == saved, "保存长度记录为 total_chars")
    big_proj = project_tool_part(big_part)
    check(len(big_proj.text) <= 4000, "采集截断结果模型投影仍受预算约束")
    check(store.describe(big_ref["result_id"])["observed_chars"] == observed, "原始可观测量保留")
    # 展示层省略：原始=保存，仅模型可见范围缩小
    text_4001 = _boundary_path("text", "4001").read_text(encoding="utf-8")
    p4001 = make_part("call_layer4001", text_4001)
    m4001 = attach(session, p4001)
    ref4001 = store.record_part(session, p4001)
    assert ref4001 is not None
    tool4001 = [item for item in translate_message(m4001) if item.get("role") == "tool"][0]
    check(ref4001["total_chars"] == len(text_4001) == 4001, "展示省略时原始与保存长度一致")
    check(len(tool4001["content"]) <= 4000 < ref4001["total_chars"], "模型可见长度小于保存长度")
    check(ref4001["source_complete"] and ref4001["recoverable"], "展示层省略仍可恢复")
    check(ref4001["omitted_ranges"], "展示层省略有明确省略范围")
    # 父级摘要预算保留：_cap_report 单独按行截断，与模型构造不是同一次
    report = "\n".join(f"line {index:04d} " + "x" * 80 for index in range(200))
    capped = spawn._cap_report(report)
    check(len(capped) < len(report), "父级摘要预算仍生效")
    check("报告已截断" in capped, "父级摘要说明截断")
    check(len(capped) <= 4000 + 300, "父级摘要受自身预算约束")
    # 契约夹具覆盖：错误日志与普通文本边界可见范围与引用一致
    for fmt, boundary in (("log", "4001"), ("text", "4001"), ("json", "over"), ("csv", "over"), ("table", "over")):
        text = _boundary_path(fmt, boundary).read_text(encoding="utf-8")
        proj = project_text(text, format=fmt, budget=4000, meta=ResultMeta(result_id="result_x", recoverable=True))
        check(len(proj.text) <= 4000, f"{fmt}/{boundary} 预算约束")
        check(proj.visible_chars == sum(b - a for a, b in proj.visible_ranges), f"{fmt}/{boundary} 可见字符一致")
        check("result_x" in proj.notice, f"{fmt}/{boundary} 提示引用一致")


async def main() -> None:
    test_contract_and_store_binding()
    test_fixture_manifest_and_expired_reference()
    test_boundary_projection_five_formats()
    test_read_selectors_and_no_rerun()
    test_permission_version_expiry_and_capture_loss()
    await test_cache_locator_full_traversal_and_restart()
    test_prompt_injection_observation_and_deletion()
    await test_three_layers_and_parent_summary()
    print(f"通过 {len(CHECKS)} 项检查：")
    for item in CHECKS:
        print(f"  - {item}")


if __name__ == "__main__":
    asyncio.run(main())
