"""RT5-S05 契约测试：事实绑定、缺失分类、发布阻断与展示一致性。

全部使用 P00 只读合成夹具与临时目录；不读写真实会话、不调用模型、不修改
共享产品入口。用例编号对应任务书 RT5-S05-1..4。
"""

from __future__ import annotations

import json
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import fact_binding as fb  # noqa: E402
from vsagent.core.agent.execution import report as session_report  # noqa: E402
from vsagent.core.agent.execution import reports  # noqa: E402
from vsagent.core.agent.roles.profiles import profile  # noqa: E402
from vsagent.core.models import Message, Part, PartRole, PartType, Session  # noqa: E402

FIX = ROOT / "tests/fixtures/rt5_parallel"
ABCD = FIX / "03_abcd_mismatch"
REPLAY = FIX / "04_five_round_replay"
FAULTS = FIX / "06_environment_faults"
SOURCE_V1 = "03_abcd_mismatch/results_v1.json"
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def store_v1() -> fb.FactStore:
    return fb.facts_from_result_file(ABCD / "results_v1.json", source=SOURCE_V1)


def codes(result) -> list[str]:
    return [issue.code for issue in result.errors]


def issue_for(result, code: str, object_key: str = ""):
    for issue in result.issues:
        if issue.code == code and (not object_key or issue.object_key == object_key):
            return issue
    return None


def session_with_answer(
    answer: str,
    *,
    required: tuple[str, ...] = (),
    task_id: str = "task_s05",
    attempt: int = 2,
) -> Session:
    session = Session(
        id="ses_s05_synthetic",
        title="RT5-S05 synthetic",
        agent_role="pocket",
        depth=1,
        status="done",
        task_id=task_id,
        task_attempt=attempt,
        required_outputs=list(required),
    )
    user = Message(role="user", session_id=session.id)
    user.add_part(Part(type=PartType.TEXT, text="请给出合成对象结果。"))
    session.add_message(user)
    assistant = Message(role="assistant", session_id=session.id)
    assistant.add_part(
        Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text=answer)
    )
    session.add_message(assistant)
    return session


def check_s05_1_object_binding() -> None:
    """RT5-S05-1：A=null/B=5.56/C=3.35/D=3.13 错配必须失败；重排/重名/换版本不改绑定。"""
    store = store_v1()
    values = {fact.object_key: fact.value for fact in store.facts}
    check(values == {"obj_A": None, "obj_B": 5.56, "obj_C": 3.35, "obj_D": 3.13}, "夹具事实按稳定对象键读取")
    check(store.missing_values == 1, "仅 obj_A 是 null；真实值三项保留")
    check(len(store.valid_facts()) == 3, "已有三项有效结果保留三项")
    fact_a = store.lookup("obj_A", "distance")
    check(fact_a.missing_kind == "unknown" and "not recorded" in fact_a.missing_reason, "obj_A 保留 null 与缺失原因")
    check(store.display_names["obj_B"] == store.display_names["obj_C"] == "Synthetic Shared Site", "B/C 共用显示名仍按对象键区分")

    bad_text = (ABCD / "report_bad_v1.md").read_text(encoding="utf-8")
    good_text = (ABCD / "report_good_v1.md").read_text(encoding="utf-8")
    bad = fb.validate_text_bindings(bad_text, store)
    check(not bad.ok and bad.status == "blocked", "错误报告被一致性检查拒绝")
    mismatch = issue_for(bad, "value_mismatch", "obj_B")
    check(mismatch is not None, "错配定位到 obj_B 的 value_mismatch")
    check(mismatch.expected == 5.56 and str(mismatch.actual) == "3.35", "期望 5.56、实际 3.35 均入 issue")
    check("obj_C" in mismatch.message and "疑似对象错配" in mismatch.message, "错配提示指向重复值来源 obj_C")
    check(bad.consistency_state == "failed" and not bad.complete, "错配报告不标为完整交付")

    good = fb.validate_text_bindings(good_text, store)
    check(good.ok and good.consistency_state == "passed" and good.complete, "修正后的报告通过检查")
    check(good.checked.get("values_checked", 0) >= 3, "逐对象核对 3 个有效数值")
    check(issue_for(good, "condition_unstated") is not None, "未声明条件时给出可核验警告而非假通过")

    reordered = fb.facts_from_result_file(
        ABCD / "results_v1_reordered.json", source=SOURCE_V1
    )
    check(
        [fact.to_dict() for fact in reordered.facts]
        == [fact.to_dict() for fact in store.facts],
        "重排行后事实集合与 fact_id 保持一致",
    )
    check(
        not fb.validate_text_bindings((ABCD / "report_bad_v1.md").read_text(), reordered).ok,
        "重排后仍检出 obj_B 错配",
    )
    lines = good_text.splitlines()
    table_start = next(i for i, line in enumerate(lines) if line.startswith("| Object"))
    header = lines[table_start]
    rows = [line for line in lines[table_start + 2 :] if line.startswith("| obj_")]
    swapped = "\n".join([header, "| --- | --- | --- |", *reversed(rows)])
    swapped_result = fb.validate_text_bindings(swapped, store)
    check(swapped_result.ok and swapped_result.complete, "表格行换序不影响按稳定对象键绑定")

    display_table = "\n".join(
        [
            "| Object | distance (angstrom) |",
            "| --- | --- |",
            "| Synthetic Shared Site | 5.56 |",
            "| Synthetic Shared Site | 3.35 |",
        ]
    )
    display_result = fb.validate_text_bindings(display_table, store)
    check(
        issue_for(display_result, "display_name_binding") is not None and not display_result.ok,
        "重复显示名不能用于对象绑定",
    )
    unique_display = "\n".join(
        [
            "| Object | distance (angstrom) |",
            "| --- | --- |",
            "| Synthetic Site D | 3.13 |",
        ]
    )
    check(
        not fb.validate_text_bindings(unique_display, store).ok,
        "即使显示名唯一也不按显示名判定通过",
    )

    v2 = fb.facts_from_result_file(ABCD / "results_v2.json", source="03_abcd_mismatch/results_v2.json")
    check(v2.version == "v2" and v2.lookup("obj_B", "distance").value == 5.62, "版本替换读到 v2 的 obj_B=5.62")
    compare = fb.compare_sources(store, v2)
    changed = [(row["object_key"], row["old_value"], row["new_value"]) for row in compare.changed]
    check(changed == [("obj_B", 5.56, 5.62)], "来源比对只标出 obj_B 的版本变化")
    check("obj_C.distance" in compare.unchanged and "obj_D.distance" in compare.unchanged, "未变化对象保持")
    stale_good = fb.validate_text_bindings(good_text, v2)
    v2_mismatch = issue_for(stale_good, "value_mismatch", "obj_B")
    check(
        v2_mismatch is not None and v2_mismatch.expected == 5.62,
        "v1 报告对照 v2 来源失败，旧版本不能冒充新版本",
    )
    v2_report = fb.render_delivery_markdown(v2, title="Synthetic v2")
    check(fb.validate_text_bindings(v2_report, v2).complete, "v2 重渲染报告通过 v2 检查")
    try:
        fb.facts_from_result_file(ABCD / "results_v2.json", expected_version="v1")
    except fb.FactVersionError:
        check(True, "期望版本 v1 加载 v2 来源被拒")
    else:
        raise AssertionError("期望版本不符应抛 FactVersionError")
    v1_payload = json.loads((ABCD / "results_v1.json").read_text(encoding="utf-8"))
    reused = json.loads(json.dumps(v1_payload))
    reused["objects"][1]["value"] = 5.99
    reused_store = fb.FactStore.from_payload(reused, source=SOURCE_V1)
    reused_compare = fb.compare_sources(store, reused_store)
    check(
        any(issue.code == "version_reused" for issue in reused_compare.issues),
        "版本号未变但内容变化被识别为旧事实冒充新版本",
    )


def check_s05_1_replay_and_long_table() -> None:
    """RT5-S05-1/2：五轮回放来源差异与长表尾行冲突全量检出。"""
    v1 = fb.facts_from_result_file(
        REPLAY / "inputs_v1/second_input.json",
        source="04_five_round_replay/inputs_v1/second_input.json",
    )
    v2 = fb.facts_from_result_file(
        REPLAY / "inputs_v2/second_input.json",
        source="04_five_round_replay/inputs_v2/second_input.json",
    )
    values = {fact.object_key: fact.value for fact in v1.facts}
    check(values == {"obj_A": None, "obj_B": 5.56, "obj_C": 3.35, "obj_D": 0}, "回放 v1 值：A 缺失、B/C 不同、D=0")
    check(v1.lookup("obj_A", "distance").missing_kind == "untested", "回放 A 标未测（untested）")
    check(v1.lookup("obj_D", "distance").is_zero, "回放 D=0 标真实零（zero）")
    check(v1.missing_values == 1, "回放仅 A 计为缺失，D 真实零不算缺失")
    check(v2.lookup("obj_B", "distance").value == 5.9, "回放 v2 的 obj_B=5.90")
    compare = fb.compare_sources(v1, v2)
    check(
        [(row["object_key"], row["old_value"], row["new_value"]) for row in compare.changed]
        == [("obj_B", 5.56, 5.9)],
        "v1→v2 仅 obj_B 变化",
    )
    check(
        "obj_A.distance" in compare.unchanged
        and "obj_C.distance" in compare.unchanged
        and "obj_D.distance" in compare.unchanged,
        "v1→v2 其余对象保持不变",
    )
    order = ["obj_D", "obj_A", "obj_C", "obj_B"]
    table = fb.render_markdown_table(v1, order=order)
    rows = [
        line.split("|")[1].strip()
        for line in table.splitlines()
        if line.startswith("| obj_")
    ]
    check(rows == order, "按显式顺序 D、A、C、B 生成表格行")
    rendered = fb.render_delivery_markdown(v1, order=order, title="Replay v1")
    replay_check = fb.validate_text_bindings(rendered, v1)
    check(replay_check.complete, "回放 v1 从事实重渲染的报告通过检查")
    bad_replay = rendered.replace("| obj_B |", "| obj_B |").replace("5.56", "3.35")
    bad_replay_check = fb.validate_text_bindings(bad_replay, v1)
    check(
        issue_for(bad_replay_check, "value_mismatch", "obj_B") is not None
        and not bad_replay_check.ok,
        "回放报告中把 C 的 3.35 写到 B 被拒绝",
    )

    store = store_v1()
    bad_csv = (ABCD / "long_table.csv").read_text(encoding="utf-8")
    csv_check = fb.validate_csv_text(bad_csv, store)
    check(not csv_check.ok and csv_check.consistency_state == "failed", "长表尾行冲突被全量检查拒绝")
    csv_mismatch = issue_for(csv_check, "value_mismatch", "obj_B")
    check(csv_mismatch is not None, "长表冲突定位到 obj_B")
    check(
        "row_040" in csv_mismatch.location and "TAIL_CONFLICT_ROW" in csv_mismatch.location,
        "冲突行带 row_id 与 TAIL_CONFLICT_ROW 标记",
    )
    check(str(csv_mismatch.actual) == "3.35" and csv_mismatch.expected == 5.56, "冲突行期望 5.56、实际 3.35")
    check(issue_for(csv_check, "duplicate_object_row", "obj_B") is not None, "同一对象键重复行被拒绝")
    check(csv_check.checked.get("csv_rows_checked") == 5, "长表共核对 5 条事实相关记录（含冲突尾行）")
    check(csv_check.checked.get("unrelated_rows") == 35, "其余 35 条填充行标为无关而非静默丢失")
    good_lines = bad_csv.splitlines()
    check(good_lines[-1].startswith("row_040,"), "确认尾行位置未被截断")
    csv_good = "\n".join(good_lines[:-1]) + "\n"
    good_csv_check = fb.validate_csv_text(csv_good, store)
    check(good_csv_check.ok and good_csv_check.consistency_state == "passed", "去掉冲突尾行后长表通过检查")

    replay_csv = (REPLAY / "inputs_v1/long_table.csv").read_text(encoding="utf-8")
    replay_csv_check = fb.validate_csv_text(replay_csv, v1)
    replay_mismatch = issue_for(replay_csv_check, "value_mismatch", "obj_B")
    check(replay_mismatch is not None, "回放长表尾行冲突被检出")
    check(
        "row_030" in replay_mismatch.location
        and "TAIL_CONFLICT_ROW" in replay_mismatch.location,
        "回放尾行 row_030 带冲突标记",
    )
    check(replay_csv_check.checked.get("csv_rows_checked") == 5, "回放长表共核对 5 条事实相关记录")


def check_s05_2_missing_precision_attempt() -> None:
    """RT5-S05-2：null/零/不适用/未测/读取失败/未知可区分；精度有依据且保留原值。"""
    def fact(object_key: str, value, kind, reason: str = "", precision: int = 2):
        return fb.FactRecord(
            fact_id=fb.make_fact_id("synthetic-precision.json", "v1", object_key, "distance", "cond"),
            source="synthetic-precision.json",
            version="v1",
            object_key=object_key,
            field="distance",
            value=value,
            unit="angstrom",
            condition="cond",
            missing_kind=kind,
            missing_reason=reason,
            display_precision=precision,
            result_id="result_synthetic",
        )

    facts = [
        fact("obj_NA", None, "not_applicable", "not_applicable: 该对象不适用"),
        fact("obj_U", None, "untested", "untested: 未做测量"),
        fact("obj_R", None, "read_error", "read_error: 读取失败"),
        fact("obj_X", None, "unknown", "unknown: 原因未记录"),
        fact("obj_Z", 0, "zero", ""),
        fact("obj_N", 1.005, None, ""),
    ]
    store = fb.FactStore(tuple(facts), source="synthetic-precision.json", version="v1")
    check(store.missing_values == 4, "四种 null 都计缺失；真实零与普通数值不计缺失")
    check(store.lookup("obj_Z", "distance").is_zero and not store.lookup("obj_Z", "distance").is_missing, "真实零是有效值不是缺失")
    labels = {fb.MISSING_KIND_LABELS[kind] for kind in ("zero", "not_applicable", "untested", "read_error", "unknown")}
    check(len(labels) == 5, "五种缺失/零标签彼此不同")
    explanations = {
        item.object_key: fb.missing_explanation(item, len(store.valid_facts()))
        for item in store.missing_facts()
    }
    check(all("missing_kind=" in text for text in explanations.values()), "缺失说明保留可区分的 missing_kind")
    check("原因未知" in explanations["obj_X"] and "不能据此推断" in explanations["obj_X"], "未知原因保留未知并说明结论影响")
    check("未测" in explanations["obj_U"] and "读取失败" in explanations["obj_R"], "未测与读取失败分别表达")
    check("不适用" in explanations["obj_NA"], "不适用单独表达")
    zero_text = fb.missing_explanation(store.lookup("obj_Z", "distance"))
    check("真实零" in zero_text and "不按缺失" in zero_text, "真实零说明不按缺失处理")
    check(fb.format_fact_value(store.lookup("obj_Z", "distance")) == "0.00", "真实零按展示精度显示 0.00")

    invalid_cases = [
        dict(fact_id="f1", source="s", version="v1", object_key="o", field="f", value=None, missing_kind=None, missing_reason=""),
        dict(fact_id="f2", source="s", version="v1", object_key="o", field="f", value=5, missing_kind="untested", missing_reason="x"),
        dict(fact_id="f3", source="s", version="v1", object_key="o", field="f", value=5, missing_kind="zero", missing_reason=""),
        dict(fact_id="f4", source="s", version="v1", object_key="o", field="f", value=False, missing_kind="zero", missing_reason=""),
        dict(fact_id="f5", source="s", version="v1", object_key="o", field="f", value=1, missing_kind=None, display_precision=-1),
        dict(fact_id="f6", source="s", version="v1", object_key="o", field="f", value=1, missing_kind=None, display_precision=True),
        dict(fact_id="f7", source="s", version="v1", object_key="o", field="f", value=None, missing_kind="unknown", missing_reason=""),
    ]
    rejected = 0
    for case in invalid_cases:
        try:
            fb.FactRecord(**case)
        except fb.FactError:
            rejected += 1
    check(rejected == len(invalid_cases), "非法缺失/零/精度组合全部被拒")
    _, schema_issues = fb.validate_fact_mappings(
        [{"fact_id": "f", "source": "s", "version": "v1", "object_key": "o", "field": "f", "value": None, "missing_kind": None}]
    )
    check(len(schema_issues) == 1 and schema_issues[0].code == "schema_error", "schema 错误以 issue 收集而非静默通过")
    try:
        fb.FactRecord.from_dict(
            {
                "fact_id": "f", "source": "s", "version": "v1", "object_key": "o",
                "field": "f", "value": 1, "distance": 1,
            }
        )
    except fb.FactError as error:
        check("契约外字段" in str(error), "事实记录不接受旧字段别名")
    else:
        raise AssertionError("旧字段别名应被拒绝")

    numeric = store.lookup("obj_N", "distance")
    check(numeric.value == 1.005, "事实保留原值 1.005")
    check(fb.round_number(1.005, 2, "half_up") == Decimal("1.01"), "half_up 舍入声明结果 1.01")
    check(fb.round_number(1.005, 2, "half_even") == Decimal("1.00"), "half_even 舍入声明结果 1.00")
    check(fb.format_fact_value(numeric, rounding="half_up") == "1.01", "展示按声明精度与舍入输出")
    rendered = fb.render_delivery_markdown(store, title="Precision Report")
    check("舍入：half_up" in rendered and "原值保留" in rendered, "渲染文本声明舍入与保留原值依据")
    check("1.01" in rendered, "渲染表格按 half_up 显示 1.01")
    check(fb.validate_text_bindings(rendered, store).complete, "精度/缺失渲染报告通过校验")
    payload = store.to_payload()
    numeric_payload = next(row for row in payload["facts"] if row["object_key"] == "obj_N")
    check(numeric_payload["value"] == 1.005, "结构化数据保留原值，不写成舍入值")
    check(fb.validate_json_data(payload, store).ok, "由事实生成的数据 JSON 通过检查")
    tampered = json.loads(json.dumps(payload))
    next(row for row in tampered["facts"] if row["object_key"] == "obj_N")["value"] = 1.02
    tampered_check = fb.validate_json_data(tampered, store)
    check(issue_for(tampered_check, "value_mismatch", "obj_N") is not None, "数据 JSON 被改写为 1.02 被拒绝")

    replay_v1 = fb.facts_from_result_file(
        REPLAY / "inputs_v1/second_input.json",
        source="04_five_round_replay/inputs_v1/second_input.json",
    )
    replay_text = fb.render_delivery_markdown(replay_v1, title="Replay Missing")
    check("0.00" in replay_text and "missing_kind=untested" in replay_text, "回放渲染保留真实零与未测")
    zero_tampered = "\n".join(
        line if not line.startswith("| obj_D |") else line.replace("0.00", "null (missing)")
        for line in replay_text.splitlines()
    )
    zero_check = fb.validate_text_bindings(zero_tampered, replay_v1)
    check(
        issue_for(zero_check, "zero_written_as_missing", "obj_D") is not None,
        "真实零被写成缺失被拒绝",
    )
    missing_omitted = "\n".join(
        line for line in replay_text.splitlines() if not line.startswith("| obj_A |")
    )
    omitted_check = fb.validate_text_bindings(missing_omitted, replay_v1)
    check(issue_for(omitted_check, "missing_row", "obj_A") is not None, "缺失对象整行省略被拒绝")
    fabricated_a = "\n".join(
        line if not line.startswith("| obj_A |") else line.replace(
            line.split("|")[3].strip(), "5.00", 1
        )
        for line in replay_text.splitlines()
    )
    fabricated_check = fb.validate_text_bindings(fabricated_a, replay_v1)
    check(issue_for(fabricated_check, "value_for_missing_fact", "obj_A") is not None, "为缺失对象补造数值被拒绝")
    bare_null = "\n".join(
        line if not line.startswith("| obj_A |") else "| obj_A | Synthetic Replay Site A | null |"
        for line in replay_text.splitlines()
    )
    bare_check = fb.validate_text_bindings(bare_null, replay_v1)
    check(issue_for(bare_check, "missing_explanation_missing", "obj_A") is not None, "只写 null 不给缺失说明被拒绝")

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        good_file = root / "result.txt"
        good_file.write_text("synthetic output\n", encoding="utf-8")
        good_answer = "\n".join(fb.fact_snippets(store_v1()))
        stale = fb.validate_delivery(
            store_v1(),
            text=good_answer,
            files=[{"path": str(good_file), "ref": "artifact#1", "attempt": 1, "task_id": "task_s05"}],
            required_outputs=["artifact#1"],
            current_task_id="task_s05",
            current_attempt=2,
        )
        check(
            issue_for(stale.result, "stale_attempt") is not None and stale.status == "blocked",
            "旧尝试 attempt=1 产物不能充当 attempt=2 新增交付",
        )
        fresh = fb.validate_delivery(
            store_v1(),
            text=good_answer,
            files=[{"path": str(good_file), "ref": "artifact#1", "attempt": 2, "task_id": "task_s05"}],
            required_outputs=["artifact#1"],
            current_task_id="task_s05",
            current_attempt=2,
        )
        check(fresh.status == "available" and fresh.complete, "当前尝试且归属正确的文件通过交付检查")
    note = fb.annotate_inference("obj_B 更可能参与结合", basis="没有实验数据")
    check(note.startswith("推断") and "没有实验数据" in note, "证据范围外解释标成推断")


def check_s05_3_block_and_protocol() -> None:
    """RT5-S05-3：不可读/重抄错阻断；纯文本可完成；必交 partial/blocked；可选不失败。"""
    store = store_v1()
    good_answer = "\n".join(fb.fact_snippets(store))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        empty = root / "empty.txt"
        empty.write_text("", encoding="utf-8")
        unreadable = fb.validate_delivery(
            store,
            text=good_answer,
            files=[{"path": str(empty), "ref": "artifact#1"}],
            required_outputs=["artifact#1"],
        )
        check(
            unreadable.status == "partial" and not unreadable.complete,
            "必交文件不可读（空文件）不能标为完整交付",
        )
        check(
            issue_for(unreadable.result, "missing_required_deliverable") is not None,
            "必交文件不可读记入缺口",
        )
        no_result = fb.validate_delivery(
            store,
            text="",
            files=[{"path": str(empty), "ref": "artifact#1"}],
            required_outputs=["artifact#1"],
        )
        check(no_result.status == "blocked" and not no_result.complete, "无结果且必交文件不可读判 blocked")

        missing_file = root / "never_written.txt"
        broken = fb.validate_delivery(
            store,
            text=good_answer,
            files=[{"path": str(missing_file)}],
        )
        check(
            broken.status == "blocked" and issue_for(broken.result, "deliverable_unreadable") is not None,
            "声称的交付物不可读判 blocked",
        )
        optional_missing = fb.validate_delivery(
            store,
            text=good_answer,
            optional_outputs=["artifact#2"],
        )
        check(
            optional_missing.status == "available" and optional_missing.complete,
            "可选信息缺失不自动判失败",
        )
        check(
            optional_missing.missing_optional == ("artifact#2",)
            and issue_for(optional_missing.result, "optional_deliverable_missing") is not None,
            "可选缺失只记警告",
        )
        optional_broken = fb.validate_delivery(
            store,
            text=good_answer,
            files=[{"path": str(missing_file), "ref": "artifact#2", "optional": True}],
        )
        check(optional_broken.status == "available", "可选交付物不可读不升级为失败")

        ok_file = root / "ok.txt"
        ok_file.write_text("synthetic output\n", encoding="utf-8")
        wrong_owner = fb.validate_delivery(
            store,
            text=good_answer,
            files=[{"path": str(ok_file), "ref": "artifact#1", "task_id": "task_other"}],
            required_outputs=["artifact#1"],
            current_task_id="task_s05",
        )
        check(
            issue_for(wrong_owner.result, "source_attribution") is not None
            and wrong_owner.status == "blocked",
            "别的任务文件不能冒充当前任务交付",
        )
        outside = fb.validate_delivery(
            store,
            text=good_answer,
            files=[{"path": str(ok_file), "ref": "artifact#1"}],
            required_outputs=["artifact#1"],
            allowed_root=root / "allowed",
        )
        check(
            issue_for(outside.result, "outside_allowed_root") is not None,
            "越出允许目录的文件被拒",
        )

    pure = fb.validate_delivery(None, text="这是纯解释回答，不需要文件。", pure_text=True)
    check(pure.status == "available" and pure.complete, "纯文本无文件任务仍可完成")
    check(
        pure.result.schema_state == "not_run" and pure.result.consistency_state == "not_run",
        "纯文本没有执行的事实检查标 not_run，不冒充 passed",
    )
    pure_built = reports.build(
        session_with_answer("这是纯解释回答，不需要文件。"), profile("pocket")
    )
    check(pure_built.report.task_status == "completed" and pure_built.acceptable, "现有报告链路纯文本完成不变")
    for bad_kwargs in (
        {"status": "done"},
        {"status": "available", "schema": "unknown"},
        {"status": "available", "missing_values": -1},
    ):
        try:
            fb.make_result_description("result_01", "source.json", **bad_kwargs)
        except fb.FactError:
            pass
        else:
            raise AssertionError("契约外结果描述应被拒")
    check(True, "结果描述枚举与非负缺失计数受校验")

    wrong_summary = "主控汇总：obj_B 的距离为 3.35 angstrom。"
    good_summary = "主控汇总：obj_B 的距离为 5.56 angstrom。"
    wrong_check = reports.recheck_principal_summary(wrong_summary, store)
    check(
        issue_for(wrong_check, "text_value_mismatch", "obj_B") is not None
        and wrong_check.status == "blocked",
        "主控重新抄错关键数值被拒绝",
    )
    good_check = reports.recheck_principal_summary(good_summary, store)
    check(good_check.ok and good_check.consistency_state == "passed", "主控正确引用关键事实通过复核")
    unbound = fb.recheck_principal_summary("两个对象分别是 5.56 和 3.35", store)
    check(
        unbound.status == "partial"
        and any(item["kind"] == "unbound_number" for item in unbound.review_required),
        "无法定位对象的数值标待复核，不按原文出现判定通过",
    )

    bad_report = reports.build(
        session_with_answer("结论：obj_B 的距离为 3.35 angstrom。"), profile("pocket"), facts=store
    )
    check(bad_report.report.task_status == "blocked" and not bad_report.acceptable, "正式回答错配阻断报告完成")
    bad_digest = reports.digest(bad_report.report, facts=store)
    check(
        "blocked（事实一致性未通过）" in bad_digest
        and "已确认事实" in bad_digest
        and "5.56" in bad_digest
        and "obj_B 的距离为 3.35" not in bad_digest,
        "主控摘要不传播错配正文，改为来源确认事实与阻断结论",
    )
    good_report = reports.build(session_with_answer(good_answer), profile("pocket"), facts=store)
    check(
        good_report.report.task_status == "completed" and good_report.acceptable
        and (good_report.validation or {}).get("status") == "available",
        "正式回答与事实一致时报告完成并可交",
    )
    good_digest = reports.digest(good_report.report, facts=store)
    check("已确认事实" in good_digest and "版本：v1" in good_digest and "5.56" in good_digest, "主控摘要引用同一事实来源与版本")
    tampered_digest = good_digest.replace("5.56", "3.35")
    check(
        not reports.recheck_principal_summary(tampered_digest, store).ok,
        "主控再组织后复核仍能发现转写错误",
    )
    check(
        reports.validate_answer(session_with_answer(good_answer), store).ok
        and not reports.validate_answer(session_with_answer("obj_B 为 3.35 angstrom。"), store).ok,
        "正式回答读取入口具备发布前复核",
    )

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        target = root / "delivery.md"
        failures = root / "failures"
        bad_text = (ABCD / "report_bad_v1.md").read_text(encoding="utf-8")
        blocked = fb.publish_checked(
            target,
            bad_text,
            facts=store,
            failure_dir=failures,
            version="v1",
            attempt=1,
        )
        check(blocked.published is False and blocked.status == "blocked", "失配版本阻止发布")
        check(not target.exists(), "失配版本不写入目标文件")
        record_path = Path(blocked.failure_record)
        failed_content = Path(blocked.failed_content)
        check(record_path.is_file() and failed_content.is_file(), "失败记录与失败正文保留")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        check(
            record["status"] == "blocked"
            and record["attempt"] == 1
            and record["version"] == "v1"
            and any(item.get("object_key") == "obj_B" for item in record["check"]["result"]["issues"]),
            "失败记录包含版本、尝试与对象错配证据",
        )
        check(failed_content.read_text(encoding="utf-8") == bad_text, "失败正文原样保留用于复核")
        regenerated = fb.publish_from_facts(
            target,
            store,
            title="Regenerated from confirmed facts",
            failure_dir=failures,
            attempt=2,
        )
        check(
            regenerated.published and regenerated.status == "available" and regenerated.complete,
            "从源重渲染后通过并发布",
        )
        check(target.is_file() and fb.validate_text_bindings(target.read_text(encoding="utf-8"), store).complete, "重渲染目标文件可读且通过校验")
        check(record_path.is_file(), "重渲染成功后失败记录仍保留")
        previous_content = target.read_text(encoding="utf-8")
        again_blocked = fb.publish_checked(
            target,
            bad_text,
            facts=store,
            failure_dir=failures,
            version="v1",
            attempt=3,
        )
        check(
            again_blocked.published is False
            and target.read_text(encoding="utf-8") == previous_content,
            "后续失配版本不覆盖已发布的好版本",
        )
        check(
            Path(again_blocked.failure_record).is_file()
            and json.loads(Path(again_blocked.failure_record).read_text())["attempt"] == 3,
            "再次失配保留新的失败记录",
        )

    result_desc = no_result.to_result_description("result_partial", "results_v1.json")
    check(
        set(result_desc) == {"result_id", "source", "status", "validation"}
        and set(result_desc["validation"]) == {"schema", "consistency", "missing_values"},
        "通用结果描述形状符合 C5.2",
    )
    check(
        result_desc["status"] in ("partial", "blocked")
        and result_desc["validation"]["missing_values"] == 1,
        "缺必交项按协议判 partial/blocked，missing_values 记 1（null）",
    )

    check_result = fb.validate_delivery(store, text=good_answer).result
    model_checks = [item["check"] for item in check_result.model_review]
    check(model_checks == list(fb.MODEL_REVIEW_CHECKS), "模型/人工复核项完整列出")
    check(
        all(item["status"] == "pending_review" for item in check_result.model_review),
        "程序不代替模型/人工判定解释合理性与证据边界",
    )
    check(
        "value_matches_source" in check_result.program_checks
        and "object_key_binding" in check_result.program_checks,
        "程序校验记录实际执行的检查",
    )
    check(
        not (set(fb.PROGRAM_CHECKS) & set(fb.MODEL_REVIEW_CHECKS)),
        "程序校验与模型复核边界不混用",
    )
    qualitative = fb.validate_delivery(store, text="整体结果合理，obj_B 偏高。")
    check(
        qualitative.result.consistency_state == "not_run"
        and qualitative.status == "partial"
        and not qualitative.complete,
        "无可定位绑定的自由文本标待复核，不声称语义自动通过",
    )
    multi = fb.validate_text_bindings("obj_B 和 obj_C 的数值为 5.56 和 3.35", store)
    check(
        any(item["kind"] == "multi_object_segment" for item in multi.review_required)
        and multi.status == "partial",
        "多对象多数值未声明对应关系时标待复核",
    )
    paired = fb.validate_text_bindings(
        "obj_B 和 obj_C 的距离分别是 5.56 和 3.35 angstrom", store
    )
    check(paired.ok and paired.consistency_state == "passed", "声明“分别”且顺序一致时可配对校验")
    paired_wrong = fb.validate_text_bindings(
        "obj_B 和 obj_C 的距离分别是 3.35 和 5.56 angstrom", store
    )
    check(
        issue_for(paired_wrong, "text_value_mismatch", "obj_B") is not None,
        "“分别”配对后对象错配仍被拒绝",
    )
    display_prose = fb.validate_text_bindings(
        "Synthetic Shared Site 的距离为 5.56 angstrom", store
    )
    check(
        any(item["kind"] == "ambiguous_display_name" for item in display_prose.review_required)
        and display_prose.status == "partial",
        "自由文本只出现重复显示名时标待复核，不按显示名绑定",
    )


def check_s05_4_positions_and_deletion() -> None:
    """RT5-S05-4：事实到 JSON/表格/正式回答/主控摘要的映射、分工与旧分支删除。"""
    store = store_v1()
    snippets = "\n".join(fb.fact_snippets(store))
    good_answer = snippets

    # 1) JSON 数据文件
    payload = store.to_payload()
    json_check = fb.validate_json_data(payload, store)
    check(json_check.ok and json_check.consistency_state == "passed", "事实生成的 JSON 数据文件通过校验")
    tampered_json = json.loads(json.dumps(payload))
    next(row for row in tampered_json["facts"] if row["object_key"] == "obj_B")["value"] = 3.35
    json_bad = fb.validate_json_data(tampered_json, store)
    check(issue_for(json_bad, "value_mismatch", "obj_B") is not None, "JSON 中 B 被写成 3.35 被拒绝")
    unit_bad = json.loads(json.dumps(payload))
    next(row for row in unit_bad["facts"] if row["object_key"] == "obj_B")["unit"] = "nm"
    check(issue_for(fb.validate_json_data(unit_bad, store), "unit_mismatch", "obj_B") is not None, "JSON 单位不一致被拒绝")

    # 2) 表格/报告
    markdown = fb.render_delivery_markdown(store, title="Canonical Report")
    report_check = fb.validate_text_bindings(markdown, store)
    check(report_check.complete, "从同一事实生成的报告表格通过校验")
    tampered_md = markdown.replace("| obj_B | Synthetic Shared Site | 5.56 |", "| obj_B | Synthetic Shared Site | 3.35 |")
    md_bad = fb.validate_text_bindings(tampered_md, store)
    check(issue_for(md_bad, "value_mismatch", "obj_B") is not None, "报告表格把 B 改成 3.35 被拒绝")
    missing_row_md = "\n".join(
        line for line in markdown.splitlines() if not line.startswith("| obj_D |")
    )
    check(issue_for(fb.validate_text_bindings(missing_row_md, store), "missing_row", "obj_D") is not None, "报告表格缺行被拒绝")
    truncated_row = "\n".join(
        line if not line.startswith("| obj_D |") else "| obj_D | Synthetic Site D |"
        for line in markdown.splitlines()
    )
    width_check = fb.validate_text_bindings(truncated_row, store)
    check(any(issue.code == "row_width" for issue in width_check.issues), "表格行缺列被拒绝")

    # 3) 正式回答与报告状态
    good_built = reports.build(
        session_with_answer(good_answer), profile("pocket"), facts=store
    )
    check(
        good_built.report.task_status == "completed"
        and good_built.acceptable
        and (good_built.validation or {}).get("status") == "available"
        and len(good_built.facts) == 4,
        "正式回答引用同一事实来源时报告完成并携带事实",
    )
    bad_built = reports.build(
        session_with_answer("obj_B 的距离为 3.35 angstrom。"),
        profile("pocket"),
        facts=store,
    )
    check(
        bad_built.report.task_status == "blocked"
        and not bad_built.acceptable
        and any("obj_B" in item and "3.35" in item for item in bad_built.problems),
        "正式回答错配写入问题清单并阻断完成",
    )
    good_answer_check = reports.validate_answer(session_with_answer(good_answer), store)
    bad_answer_check = reports.validate_answer(session_with_answer("obj_B 为 3.35 angstrom。"), store)
    check(good_answer_check.complete and not bad_answer_check.ok, "正式回答复核入口区分正确与错配")

    # 4) 主控摘要
    good_digest = reports.digest(good_built.report, facts=store)
    check(
        "已确认事实" in good_digest and "来源：03_abcd_mismatch/results_v1.json" in good_digest
        and "版本：v1" in good_digest and "obj_B distance = 5.56" in good_digest,
        "主控摘要展示同一来源/版本的事实片段",
    )
    check(
        reports.recheck_principal_summary(good_digest, store).ok
        and not reports.recheck_principal_summary(good_digest.replace("5.56", "3.35"), store).ok,
        "主控摘要再组织后复核可发现转写错误",
    )

    # 5) 程序校验与模型/人工复核分工
    check(
        isinstance(fb.PROGRAM_CHECKS, tuple) and isinstance(fb.MODEL_REVIEW_CHECKS, tuple)
        and len(fb.MODEL_REVIEW_CHECKS) == 5,
        "程序校验与模型复核分工常量化",
    )
    review_state = fb.validate_delivery(store, text=good_answer).result
    check(
        all(item["reviewer"] == "model_or_human" and item["status"] == "pending_review"
            for item in review_state.model_review),
        "模型复核项保持待复核状态，程序不自动批准",
    )

    # 6) 删除证据：旧字段别名不再被接受
    alias_artifact = Part(type=PartType.TOOL, tool_name="read", tool_meta={"artifact": "artifact#1"})
    alias_ref = Part(type=PartType.TOOL, tool_name="read", tool_meta={"ref": "receptor#2"})
    canonical = Part(type=PartType.TOOL, tool_name="read", tool_meta={"handle": "receptor#1"})
    check(
        reports._meta_handle(alias_artifact) == ""
        and reports._meta_handle(alias_ref) == ""
        and reports._meta_handle(canonical) == "receptor#1",
        "旧 meta 字段别名 ref/artifact 已删除，仅认规范 handle",
    )
    reused_alias = Part(type=PartType.TOOL, tool_name="read", tool_meta={"used": True})
    reused_canonical = Part(type=PartType.TOOL, tool_name="read", tool_meta={"reused": True})
    check(
        reports._tool_reused(reused_alias) is False
        and reports._tool_reused(reused_canonical) is True,
        "旧 used 别名已删除，仅认规范 reused",
    )
    fact_dict = store.facts[0].to_dict()
    check(set(fact_dict) == set(fb.FACT_FIELDS), "事实记录输出严格使用 C5 冻结字段")
    try:
        fb.FactStore.from_payload({"objects": [{"object_key": "o", "field": "f", "value": 1}], "version": ""})
    except fb.FactError:
        check(True, "缺少版本的结果不能构造事实")
    else:
        raise AssertionError("缺少版本应被拒")

    # 7) 会话分析报告（execution/report.py）汇总与明细一致
    session = session_with_answer("会话分析测试")
    data = session_report.build(session, [])
    check(
        data.get("reportVersion") == session_report.REPORT_SCHEMA_VERSION
        and data.get("validation", {}).get("consistency") == "passed",
        "会话分析报告带版本与一致性校验结果",
    )
    tampered_data = json.loads(json.dumps(data))
    tampered_data["session"]["steps"] = int(tampered_data["session"].get("steps") or 0) + 1
    tampered_validation = session_report.validate_report_data(tampered_data)
    check(
        tampered_validation["consistency"] == "failed"
        and any(issue["code"] == "steps_total_mismatch" for issue in tampered_validation["issues"]),
        "会话分析报告汇总数与明细不符被检出",
    )


def check_s05_3_fault_fixture() -> None:
    """P00 环境故障夹具：必交文件不存在按协议 partial/blocked，零退出不等于完成。"""
    scenarios = json.loads((FAULTS / "scenarios.json").read_text(encoding="utf-8"))
    scenario = next(
        item for item in scenarios["scenarios"] if item["id"] == "missing_required_file"
    )
    check(scenario["expected_semantics"]["process_exit_zero_is_not_completion"] is True, "故障夹具要求：零退出不等于完成")
    outputs = FAULTS / "outputs_missing_required"
    required = outputs / scenario["preconditions"]["required_deliverable"]
    check((outputs / "placeholder.txt").is_file() and not required.exists(), "故障夹具：必交文件确实缺失，仅占位文件存在")
    store = store_v1()
    good_answer = "\n".join(fb.fact_snippets(store))
    partial = fb.validate_delivery(
        store,
        text=good_answer,
        files=[{"path": str(required), "ref": "required_report.md"}],
        required_outputs=["required_report.md"],
    )
    check(
        partial.status in ("partial", "blocked")
        and not partial.complete
        and issue_for(partial.result, "missing_required_deliverable") is not None,
        "必交文件不存在按协议判 partial/blocked，不能标为完整交付",
    )
    optional = fb.validate_delivery(
        store,
        text=good_answer,
        files=[{"path": str(required), "ref": "required_report.md", "optional": True}],
        optional_outputs=["required_report.md"],
    )
    check(optional.status == "available" and optional.complete, "可选缺失不自动判失败（故障夹具语义）")


def check_s05_3_save_report_gate() -> None:
    """save_report 发布前门：失配版本不落地、保留失败记录，修正后正常归档。"""
    store = store_v1()
    original_root = reports.report_root
    with tempfile.TemporaryDirectory() as folder:
        reports.report_root = lambda: Path(folder)
        try:
            parent = Session(id="ses_parent_gate")
            child = Session(id="ses_child_gate", task_attempt=2)
            bad_text = (ABCD / "report_bad_v1.md").read_text(encoding="utf-8")
            try:
                reports.save_report(parent, child, bad_text, facts=store)
            except fb.FactConsistencyError as error:
                check("受影响版本未发布" in str(error), "save_report 失配时抛出阻断错误")
            else:
                raise AssertionError("失配报告不应写入")
            target = reports.report_path(parent, child)
            check(not target.exists(), "失配报告未写入目标路径")
            failures = list((target.parent / "failures").glob("*.json"))
            check(bool(failures), "save_report 失配保留失败记录")
            good_text = (ABCD / "report_good_v1.md").read_text(encoding="utf-8")
            saved = reports.save_report(parent, child, good_text, facts=store)
            check(Path(saved).is_file() and child.report_ref == saved, "修正后的报告正常归档")
        finally:
            reports.report_root = original_root


def main() -> None:
    check_s05_1_object_binding()
    check_s05_1_replay_and_long_table()
    check_s05_2_missing_precision_attempt()
    check_s05_3_block_and_protocol()
    check_s05_3_fault_fixture()
    check_s05_3_save_report_gate()
    check_s05_4_positions_and_deletion()


if __name__ == "__main__":
    main()
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"- {label}")
