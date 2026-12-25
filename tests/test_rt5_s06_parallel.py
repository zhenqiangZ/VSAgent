from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import dependency
from vsagent.core.agent.execution.dispatcher import (
    AgentDispatcher,
    DispatcherError,
    _task_book,
)
from vsagent.core.agent.roles import delegation_scope as scope_mod
from vsagent.core.agent.roles import prompt as role_prompt
from vsagent.core.agent.roles import templates
from vsagent.core.agent.roles.contracts import AgentTask
from vsagent.core.agent.roles.profiles import profile
from vsagent.core.agent.state.ledger import SessionLedger
from vsagent.core.models import Message, Part, PartType, Session

PROBE = ROOT / ".probe" / "rt5-s06"
FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "rt5_parallel"
CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


class _Host:
    def __init__(self, ledger: SessionLedger | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.children: list[Session] = []
        self.ledger = ledger

    def ledger_for(self, session: Session) -> SessionLedger | None:
        return self.ledger

    def spawn(self, parent: Session, **kwargs: Any) -> Session:
        self.calls.append(kwargs)
        child = Session(
            id=f"ses_rt5s06_{len(self.children) + 1}",
            title=str(kwargs.get("title") or "子任务"),
            parent_id=parent.id,
            depth=1,
            agent_role=str(kwargs.get("agent_role") or ""),
            task_id=str(kwargs.get("task_id") or ""),
            input_fingerprint=str(kwargs.get("input_fingerprint") or ""),
            input_refs=dict(kwargs.get("input_refs") or {}),
            input_specs={
                str(k): dict(v)
                for k, v in (kwargs.get("input_specs") or {}).items()
                if isinstance(v, dict)
            },
        )
        self.children.append(child)
        return child

    def children_of(self, parent_id: str) -> list[Session]:
        return [child for child in self.children if child.parent_id == parent_id]


def _ledger(session_id: str) -> SessionLedger:
    PROBE.mkdir(parents=True, exist_ok=True)
    ledger = SessionLedger(
        session_id=session_id,
        snapshot_path=PROBE / f"ledger-{session_id}.json",
        link_current_receptor=False,
    )
    ledger.add("receptor", summary="合成结构 4HJO", fingerprint="synthetic-receptor")
    return ledger


def _overview_scope() -> scope_mod.DelegationScope:
    return scope_mod.DelegationScope(
        user_request="有哪些成药口袋？",
        confirmed_context={
            "receptor": {"ref": "receptor#1", "description": "合成结构 4HJO"},
        },
        explicit_requirements=("回答有哪些成药口袋",),
        inferred_requirements=("可说明口袋位置",),
        optional_extensions=("额外给出成药性评分", "绘制口袋图"),
        constraints=("只使用已给结构",),
    )


def _full_scope() -> scope_mod.DelegationScope:
    return scope_mod.DelegationScope(
        user_request="全面核查全部候选口袋，给出完整表格并独立复核。",
        confirmed_context={
            "receptor": {"ref": "receptor#1", "description": "合成结构 4HJO"},
        },
        explicit_requirements=(
            "全面核查全部候选口袋",
            "独立复核关键结论",
            "保留原文引用",
            "逐项给出位置与关键残基及编号",
            "提供可比较的完整表格文件",
            "按指定顺序输出",
            "排除不在授权范围的候选",
        ),
        necessary_preconditions=("使用已确认的合成结构 receptor#1",),
        inferred_requirements=("可补充已知配体或药物证据",),
        optional_extensions=("额外给出成药性评分",),
        required_outputs=("可比较的完整表格文件",),
        constraints=("按指定顺序输出", "排除不在授权范围的候选"),
    )


def test_scope_fields_and_validation() -> None:
    scope = _full_scope()
    data = scope.to_dict()
    check(tuple(data) == scope_mod.SCOPE_FIELDS, "C6 字段完整输出且顺序稳定")
    check(scope_mod.DelegationScope.from_dict(data).to_dict() == data, "C6 字段字典往返一致")
    check(scope.validate() == (), "可追溯必交输出通过校验")
    rows = scope.trace()
    check(any(row.field == "explicit_requirements" and row.mandatory for row in rows),
          "用户明确要求标记为必须")
    check(any(row.field == "inferred_requirements" and not row.mandatory for row in rows),
          "推断要求默认不作为完成门槛")
    check(any(row.field == "optional_extensions" and not row.mandatory
              and scope_mod.OPTIONAL_LABEL in row.note for row in rows),
          "可选扩展带仅影响主问题说明")

    untraceable = scope_mod.DelegationScope(
        user_request="只回答是什么",
        explicit_requirements=("只回答核心结论",),
        required_outputs=("未请求的图谱",),
    )
    problems = untraceable.validate()
    check(any("无法追溯" in item for item in problems), "无法追溯的必交输出被拒")

    promoted = scope_mod.DelegationScope(
        explicit_requirements=("回答核心问题",),
        inferred_requirements=("回答核心问题",),
        optional_extensions=("附加上报",),
        required_outputs=("回答核心问题", "附加上报"),
    )
    promoted_problems = promoted.validate()
    check(any("可选扩展" in item for item in promoted_problems), "可选扩展不得写成必交输出")
    check(any("推断要求" in item for item in promoted_problems), "推断要求不得成为必交门槛")

    empty = scope_mod.DelegationScope()
    check(empty.validate() == () and not empty.has_requirements, "空范围合法且无可渲染要求")
    task = AgentTask(
        task_id="scope-roundtrip",
        role="pocket",
        objective="核对",
        user_request="有哪些成药口袋？",
        confirmed_context={"note": "已确认事实"},
        explicit_requirements=("回答有哪些成药口袋",),
        necessary_preconditions=("使用已给结构",),
        inferred_requirements=("可给出位置",),
        optional_extensions=("额外打分",),
        required_outputs=("成药口袋清单",),
        constraints=("只使用已给结构",),
    )
    restored = AgentTask.from_dict(task.to_dict())
    check(restored.to_dict() == task.to_dict(), "AgentTask 往返保留范围字段")
    check(restored.scope().user_request == "有哪些成药口袋？", "scope() 读取用户原话")


def test_templates_and_task_book() -> None:
    rendered = templates.delegation_prompt(goal="核对", confirmed_context="receptor#1")
    check("已确认的事实\nreceptor#1" in rendered, "空白范围项不渲染占位")
    check("用户明确要求" not in rendered and "需要交付的结果" not in rendered,
          "空的可选段省略")
    check("{" not in rendered and "}" not in rendered, "模板无未替换占位符")

    overview_task = AgentTask(
        task_id="overview",
        role="pocket",
        objective="回答已知结构中的成药口袋",
        user_request="有哪些成药口袋？",
        confirmed_context={"structure": "receptor#1 合成结构 4HJO"},
        explicit_requirements=("回答有哪些成药口袋",),
        inferred_requirements=("可说明口袋位置",),
        optional_extensions=("额外给出成药性评分", "绘制口袋图"),
        constraints=("只使用已给结构",),
    )
    book = _task_book(overview_task, profile("pocket"))
    check("用户原话\n有哪些成药口袋？" in book, "子任务书保留用户原文")
    check("用户明确要求\n回答有哪些成药口袋" in book, "子任务书区分用户明确要求")
    check("可推断要求\n可说明口袋位置" in book, "子任务书列出可推断要求")
    check("可选扩展（仅在影响主问题时考虑）\n额外给出成药性评分\n绘制口袋图" in book,
          "可选扩展单独标注")
    check("需要交付的结果" not in book, "概览不强加必交输出")
    check("PocketAtlas" not in book and "完整画像" not in book and "必须先用" not in book,
          "概览不追加正式对象或固定流程")
    check(templates.DELEGATION_SCOPE_NOTE in book, "委派模板渲染提示词原文进入任务书")

    full_task = AgentTask(
        task_id="full",
        role="pocket",
        objective="核查全部候选口袋",
        user_request=_full_scope().user_request,
        confirmed_context={"structure": "receptor#1 合成结构 4HJO"},
        explicit_requirements=_full_scope().explicit_requirements,
        necessary_preconditions=_full_scope().necessary_preconditions,
        inferred_requirements=_full_scope().inferred_requirements,
        optional_extensions=_full_scope().optional_extensions,
        required_outputs=("可比较的完整表格文件",),
        constraints=_full_scope().constraints,
    )
    full_book = _task_book(full_task, profile("pocket"))
    for requirement in full_task.explicit_requirements:
        check(requirement in full_book, f"完整任务逐项保留：{requirement}")
    for constraint in full_task.constraints:
        check(constraint in full_book, f"限制与排除项保留：{constraint}")
    check("需要交付的结果\n可比较的完整表格文件" in full_book, "必交输出进入任务书")
    check("独立复核" in full_book and "保留原文引用" in full_book,
          "独立核查与原文要求不被摘要省略")
    check(full_book.index("可选扩展（仅在影响主问题时考虑）") < full_book.index("需要交付的结果"),
          "可选扩展与必交输出分区渲染")


def test_dispatch_decision_and_capture() -> None:
    scope = _overview_scope()
    answered = scope_mod.plan_dispatch(scope, evidence_sufficient=True)
    check(answered.action == "answer", "已有证据足够时直接回答")
    check(answered.scope is scope and not answered.questions, "直接回答不生成子问题或强制委派")

    partial = scope_mod.plan_dispatch(
        scope,
        missing=("补充第 2 个候选口袋的位置",),
    )
    check(partial.action == "delegate", "只缺局部信息时只委派缺口")
    check(partial.scope.explicit_requirements == ("补充第 2 个候选口袋的位置",),
          "窄化任务只传对应问题")
    check("receptor" in partial.scope.confirmed_context, "窄化任务保留获准引用")
    check(not partial.scope.optional_extensions and not partial.scope.required_outputs,
          "推断与可选扩展不自动进入窄化必交范围")
    check(partial.scope.constraints == scope.constraints, "窄化任务保留用户限制")

    clarified = scope_mod.plan_dispatch(
        scope,
        ambiguities=(scope_mod.Ambiguity("要分析哪一个合成结构？", significant=True),),
        independent_work=("统计已有候选口袋数量",),
    )
    check(clarified.action == "clarify_and_delegate", "显著歧义只追问必要项并保留独立部分")
    check(clarified.questions == ("要分析哪一个合成结构？",), "只追问必要问题")
    check(clarified.scope.explicit_requirements == ("统计已有候选口袋数量",),
          "独立可做部分独立保留")
    check(clarified.scope.confirmed_context.get("receptor"), "追问时保留已获准引用")

    parent = Session(id="ses_s06_capture_parent", title="合成总控")
    user = parent.add_message(Message(role="user", session_id=parent.id))
    user.add_part(Part(type=PartType.TEXT, text="有哪些成药口袋？"))
    ledger = _ledger(parent.id)
    task = AgentTask(
        task_id="task_s06_overview",
        role="pocket",
        objective="回答已知结构中的成药口袋",
        user_request=scope.user_request,
        confirmed_context={"structure": "receptor#1 合成结构 4HJO"},
        explicit_requirements=scope.explicit_requirements,
        inferred_requirements=scope.inferred_requirements,
        optional_extensions=scope.optional_extensions,
        input_refs={"receptor": "receptor#1"},
        input_specs={
            "receptor": {
                "description": "合成结构 4HJO",
                "assets": None,
                "required": True,
                "source": "delegation",
            }
        },
        constraints=scope.constraints,
    )
    host = _Host(ledger)
    dispatched = AgentDispatcher(host).dispatch(parent, task, run=False)
    check(dispatched.created and len(host.children) == 1, "单角色只生成一个子会话")
    call = host.calls[0]
    child_first = str(call.get("task") or "")
    check("有哪些成药口袋？" in child_first, "子角色首条消息包含用户原文")
    check("receptor#1" in child_first, "子角色首条消息包含已有对象引用")
    check("可选扩展（仅在影响主问题时考虑）" in child_first, "子角色看到可选扩展边界")
    check("需要交付的结果" not in child_first, "概览不强制文件或全量结果")
    check("打分" not in child_first.split("可选扩展（仅在影响主问题时考虑）")[0],
          "未请求的打分不进入必交正文")

    delivery = scope_mod.check_delivery(
        task.scope(),
        delivered_outputs=(),
        delivery_text="合成结构里已知两个候选口袋：口袋 A 与口袋 B。",
        attempted_optional=("额外给出成药性评分",),
        failed_optional=("绘制口袋图",),
    )
    check(delivery.status == "available", "可选扩展失败不阻塞概览回答")
    check(delivery.optional_failed == ("绘制口袋图",), "可选扩展失败单独记录")
    check("打分" not in "".join(delivery.problems), "可选扩展未变成完成门槛")

    trace_rows = []
    for row in task.scope().trace():
        trace_rows.append({
            "user_requirement": row.requirement,
            "field": row.field,
            "origin": row.origin,
            "mandatory": row.mandatory,
            "outputs": list(row.outputs),
            "task_book_present": row.requirement in child_first,
            "delivery_status": delivery.status,
        })
    capture = {
        "contract_version": "rt5-parallel-contracts/1.0.0",
        "synthetic": True,
        "user_text": user.parts[0].text,
        "existing_objects": ["receptor#1 (synthetic-receptor)"],
        "delegation_fields": task.to_dict(),
        "child_first_message": child_first,
        "completion_criteria": {
            "required_outputs": list(task.required_outputs),
            "acceptance_criteria": [dict(row) for row in task.acceptance_criteria],
            "trace": trace_rows,
        },
    }
    (PROBE / "capture_after.json").write_text(
        json.dumps(capture, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (PROBE / "trace_table.json").write_text(
        json.dumps(trace_rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    check(len(trace_rows) == 4, "用户要求到委派字段对应表可输出")
    check(all(row["task_book_present"] for row in trace_rows), "对应表要求均在子任务书出现")


def test_dependency_and_recompute() -> None:
    upstream = AgentTask(
        task_id="dep-up",
        role="pocket",
        objective="给出候选口袋清单",
        user_request="有哪些成药口袋？",
        explicit_requirements=("给出候选口袋清单",),
        required_outputs=("候选口袋清单",),
    )
    optional = AgentTask(
        task_id="dep-opt",
        role="analysis",
        objective="可选打分",
        explicit_requirements=("可选打分",),
    )
    downstream = AgentTask(
        task_id="dep-down",
        role="prepare",
        objective="按候选口袋准备输入",
        user_request="有哪些成药口袋？",
        explicit_requirements=("按候选口袋准备输入",),
        required_outputs=("准备后的输入",),
        dependencies=("dep-up", "dep-opt"),
    )
    graph = dependency.build([upstream, optional, downstream])
    check(graph.levels == (("dep-up", "dep-opt"), ("dep-down",)),
          "真实依赖按上游分层")
    before = [task.task_id for task in dependency.ready(graph)]
    check(before == ["dep-up", "dep-opt"], "上游完成前下游不就绪")
    after = [task.task_id for task in dependency.ready(graph, {"dep-up"})]
    check(after == ["dep-opt"] and "dep-down" not in after,
          "必需上游未完成时下游不启动")
    optional_failed_ready = [
        task.task_id
        for task in dependency.ready(
            graph,
            {"dep-up"},
            failed={"dep-opt"},
            optional_failed={"dep-opt"},
        )
    ]
    check(optional_failed_ready == ["dep-down"], "可选扩展失败不阻塞下游")
    blocked_required = dependency.blocked(graph, failed={"dep-up"})
    check("dep-down" in blocked_required, "必需上游失败阻塞下游")
    blocked_optional = dependency.blocked(
        graph, failed={"dep-opt"}, optional_failed={"dep-opt"}
    )
    check("dep-down" not in blocked_optional, "可选扩展失败不进入阻塞链")

    gaps = dependency.scope_gaps(
        downstream,
        delivered_outputs=("候选口袋清单",),
        satisfied_preconditions=(),
    )
    check([gap.key for gap in gaps] == ["准备后的输入"],
          "下游缺口只看必交输出与必要前提")
    optional_scope = scope_mod.DelegationScope(
        explicit_requirements=("回答核心问题",),
        required_outputs=("核心结果",),
        optional_extensions=("可选图谱",),
    )
    check(dependency.scope_gaps(optional_scope, delivered_outputs=("核心结果",)) == (),
          "可选扩展缺失不进入依赖缺口")
    notes = dependency.optional_notes(optional_scope)
    check(notes == ("可选图谱（仅在影响主问题时考虑）",), "可选扩展只给出提示")

    old_scope = scope_mod.DelegationScope(
        user_request="有哪些成药口袋？",
        explicit_requirements=("沿用已有候选口袋",),
        required_outputs=("候选口袋",),
    )
    new_scope = scope_mod.DelegationScope(
        user_request="有哪些成药口袋？",
        explicit_requirements=("重新计算并给出候选口袋",),
        required_outputs=("候选口袋",),
    )
    check(scope_mod.scope_fingerprint(old_scope) != scope_mod.scope_fingerprint(new_scope),
          "明确重算改变范围指纹")
    base_task = AgentTask(
        task_id="task_recompute",
        role="pocket",
        objective="给出候选口袋",
        user_request="有哪些成药口袋？",
        explicit_requirements=("沿用已有候选口袋",),
        required_outputs=("候选口袋",),
    )
    recompute_task = AgentTask(
        task_id="task_recompute",
        role="pocket",
        objective="给出候选口袋",
        user_request="有哪些成药口袋？",
        explicit_requirements=("重新计算并给出候选口袋",),
        required_outputs=("候选口袋",),
    )
    host = _Host()
    parent = Session(id="ses_s06_recompute_parent", title="重算父会话")
    first = AgentDispatcher(host).dispatch(parent, base_task, run=False)
    first.session.status = "done"
    second = AgentDispatcher(host).dispatch(
        parent, recompute_task, run=False, reuse_completed=True
    )
    check(second.created and len(host.children) == 2, "明确重算不复用已完成旧结果")
    check(second.session.task_id.endswith("#2"), "明确重算生成新的运行代号")
    check("重新计算" in str(host.calls[1].get("task") or ""), "重算要求随任务书传递")

    permission_task = AgentTask(
        task_id="task_optional_permission",
        role="pocket",
        objective="回答成药口袋",
        explicit_requirements=("回答有哪些成药口袋",),
        optional_extensions=("联网查询额外证据",),
        permissions=("network",),
    )
    check(profile("pocket").check_task(permission_task) != [], "可选扩展不扩大角色权限")
    check(profile("pocket").check_task(AgentTask(
        task_id="task_pocket_core",
        role="pocket",
        objective="回答成药口袋",
        explicit_requirements=("回答有哪些成药口袋",),
        optional_extensions=("联网查询额外证据",),
    )) == [], "拒绝可选权限不阻碍核心任务")


def test_delivery_and_c5_stub() -> None:
    fixture = json.loads(
        (FIXTURE_ROOT / "03_abcd_mismatch" / "results_v1.json").read_text(encoding="utf-8")
    )
    facts = [
        {
            "fact_id": f"fact_{index:03d}",
            "source": "03_abcd_mismatch/results_v1.json",
            "version": fixture["version"],
            "object_key": row["object_key"],
            "field": row["field"],
            "value": row["value"],
            "unit": row["unit"],
            "condition": row["condition"],
            "missing_kind": row["missing_kind"],
            "missing_reason": row["missing_reason"],
            "display_precision": row["display_precision"],
            "result_id": row["result_id"],
        }
        for index, row in enumerate(fixture["objects"], start=1)
    ]

    class _Validator:
        def __init__(self, result: dict[str, Any]) -> None:
            self.result = result
            self.calls: list[tuple[list[Any], str]] = []

        def validate(self, records: list[Any], delivery_text: str) -> dict[str, Any]:
            self.calls.append((list(records), delivery_text))
            return dict(self.result)

    good = _Validator({"schema": "passed", "consistency": "passed", "missing_values": 1})
    scope = _full_scope()
    passed = scope_mod.check_delivery(
        scope,
        delivered_outputs=("可比较的完整表格文件",),
        satisfied_preconditions=("使用已确认的合成结构 receptor#1",),
        facts=facts,
        delivery_text="合成完整表格",
        validator=good,
    )
    check(passed.status == "available", "C5 校验通过且必交项完整时可用")
    check(good.calls == [(facts, "合成完整表格")], "C5 校验接口被调用一次且传入事实记录")
    check(passed.validation["consistency"] == "passed", "C5 结果原样记录")

    bad = _Validator({"schema": "failed", "consistency": "failed", "missing_values": 1})
    failed = scope_mod.check_delivery(
        scope,
        delivered_outputs=("可比较的完整表格文件",),
        satisfied_preconditions=("使用已确认的合成结构 receptor#1",),
        facts=facts,
        delivery_text="合成完整表格",
        validator=bad,
    )
    check(failed.status != "available", "C5 失败不得标为可用")
    check(any("一致性" in item for item in failed.problems), "C5 失败原因进入问题清单")

    no_validator = scope_mod.check_delivery(
        scope,
        delivered_outputs=("可比较的完整表格文件",),
        satisfied_preconditions=("使用已确认的合成结构 receptor#1",),
    )
    check(no_validator.validation["consistency"] == "not_run",
          "未执行一致性校验时标 not_run 不冒充通过")

    missing = scope_mod.check_delivery(
        scope,
        delivered_outputs=(),
        satisfied_preconditions=("使用已确认的合成结构 receptor#1",),
        delivery_text="只有口头描述",
    )
    check(missing.status in ("partial", "blocked"), "必需条件不足时不得标为完成")
    check(missing.required_missing == ("可比较的完整表格文件",), "必交输出缺失单独列出")

    precondition_missing = scope_mod.check_delivery(
        scope,
        delivered_outputs=("可比较的完整表格文件",),
        satisfied_preconditions=(),
    )
    check(precondition_missing.status in ("partial", "blocked"),
          "必要前提不足时不得假完成")

    optional_failed = scope_mod.check_delivery(
        scope,
        delivered_outputs=("可比较的完整表格文件",),
        satisfied_preconditions=("使用已确认的合成结构 receptor#1",),
        failed_optional=("额外给出成药性评分",),
    )
    check(optional_failed.status == "available", "可选扩展失败不阻塞核心结果")
    summary = scope_mod.delivery_summary(scope, optional_failed)
    for required in (
        "全面核查全部候选口袋",
        "独立复核关键结论",
        "保留原文引用",
        "提供可比较的完整表格文件",
        "按指定顺序输出",
        "排除不在授权范围的候选",
    ):
        check(required in summary, f"摘要保留明确要求：{required}")


def test_prompts_and_no_depth_heuristics() -> None:
    source_doc = (ROOT / "docs" / "autonomy" / "supplement" / "RT5-S06.md").read_text(
        encoding="utf-8"
    )
    blocks = [item.strip() for item in re.findall(r"```text\n(.*?)```", source_doc, re.S)]
    runtime_rule = next(
        block for block in blocks
        if block.startswith("派发前保留用户原话中决定范围和交付形式的条件")
    )
    dispatch_prompt = next(
        block for block in blocks
        if block.startswith("派发任务时保留用户的原始问题和当前有效上下文")
    )
    render_prompt = next(
        block for block in blocks
        if block.startswith("本次委派分为用户明确要求、必要前提")
    )
    principal = (ROOT / "dist" / "rules" / "agents" / "principal.md").read_text(
        encoding="utf-8"
    )
    pocket = (ROOT / "dist" / "rules" / "agents" / "pocket.md").read_text(
        encoding="utf-8"
    )
    check(runtime_rule in principal, "主控规则装载运行时规则原文")
    check(dispatch_prompt in principal, "主控规则装载派发提示词原文")
    check(render_prompt == templates.DELEGATION_SCOPE_NOTE,
          "任务渲染提示词与任务书原文一致")
    check(render_prompt in pocket, "Pocket 规则保留委派范围边界")
    loaded_principal = role_prompt.agent_rules(ROOT, "principal")
    loaded_pocket = role_prompt.agent_rules(ROOT, "pocket")
    check(runtime_rule in loaded_principal and dispatch_prompt in loaded_principal,
          "主控规则经 agent_rules 实际装载运行时规则与派发提示词")
    check(render_prompt in loaded_pocket, "Pocket 规则经 agent_rules 实际装载范围提示词")
    check("不按固定关键词、句子长度或角色名决定任务深度" in principal,
          "主控规则明确禁止按关键词长度角色名决定深度")
    check("仅在影响主问题时考虑" in pocket, "Pocket 规则标注可选项边界")

    scope = _overview_scope()
    for role in ("pocket", "analysis", "prepare"):
        task = AgentTask(
            task_id=f"depth-{role}",
            role=role,
            objective="短问题" if role == "pocket" else "很长的目标文字，" * 20,
            user_request=scope.user_request,
            explicit_requirements=scope.explicit_requirements,
            inferred_requirements=scope.inferred_requirements,
            optional_extensions=scope.optional_extensions,
            constraints=scope.constraints,
        )
        decision = scope_mod.plan_dispatch(task.scope(), evidence_sufficient=False)
        check(decision.action == "delegate", f"相同范围不因角色或长度改变决策：{role}")

    dispatcher_source = (ROOT / "vsagent/core/agent/execution/dispatcher.py").read_text(
        encoding="utf-8"
    )
    check("len(task.objective" not in dispatcher_source and "len(task.user_request" not in dispatcher_source,
          "调度器不按任务文本长度决定深度")
    check("deliverables=" not in dispatcher_source, "旧 deliverables 字段别名已移除")


def main() -> None:
    PROBE.mkdir(parents=True, exist_ok=True)
    test_scope_fields_and_validation()
    test_templates_and_task_book()
    test_dispatch_decision_and_capture()
    test_dependency_and_recompute()
    test_delivery_and_c5_stub()
    test_prompts_and_no_depth_heuristics()
    print(f"RT5-S06 通过 {len(CHECKS)} 项检查")
    for label in CHECKS:
        print(f"- {label}")


if __name__ == "__main__":
    main()
