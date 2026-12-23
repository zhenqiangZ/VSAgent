from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.domain import pockets, products
from vsagent.core.agent.domain.all_tools import all_names
from vsagent.core.agent.execution.reports import build, returned_refs_for
from vsagent.core.agent.roles import agents
from vsagent.core.agent.roles.profiles import profile
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_text
from vsagent.core.models import Message, Part, PartType, Session, ToolStatus

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


async def main() -> None:
    root = ROOT / ".probe/pk3-04/baseline-paths"
    root.mkdir(parents=True, exist_ok=True)
    ledger = SessionLedger(session_id="", snapshot_path=root / "ledger.json")
    source = ROOT / "tests/fixtures/1iep.pdb"
    if not source.is_file():
        source = ROOT / "tests/fixtures/1IEP.pdb"
    check(source.is_file(), "真实受体夹具存在")
    receptor = ledger.add("receptor", path=source, summary="隔离受体", fingerprint=fingerprint_text(source.read_text()), meta={"stage":"raw", "chains":[{"chain_id":"A"}]})
    session = Session(id="ses_pk4_baseline", depth=1, agent_role="pocket")
    check(len(agents.allowed_tools(session, ROOT)) == 15, "三路交付与结束声明后 Pocket 默认十五项")
    check("register_artifact" in all_names(), "普通文件登记入口已经进入注册表")
    from vsagent.core.agent.execution.loop import closing_tools

    check("register_artifact" in closing_tools(session, ROOT) and "detect_pockets" not in closing_tools(session, ROOT),
          "收尾仍可登记文件且不能重新检测")
    result_file = root / "summary.txt"
    if not result_file.exists():
        result_file.write_text("基线已生成文件\n", encoding="utf-8")
    check(result_file.is_file(), "普通文件已生成，登记须独立执行")
    from vsagent.core.agent.domain import script_artifact
    from vsagent.core.agent.execution.pocket_scope import scope_for

    child = Session(id="ses_pk4_child", depth=1, agent_role="pocket", task_id="task_pk4")
    scope = scope_for(child, ROOT)
    scope.writable.mkdir(parents=True, exist_ok=True)
    table = scope.writable / "summary.txt"
    program = scope.writable / "analysis.py"
    table.write_text("两条来源的汇总\n", encoding="utf-8")
    program.write_text("print('核对版本')\n", encoding="utf-8")
    original_artifacts = script_artifact.artifact_root
    script_artifact.artifact_root = lambda: root / "published"
    try:
        register = script_artifact.RegisterArtifactTool()
        table_result = await register.execute({"path": str(table), "summary": "汇总表", "parents": [str(receptor.handle)]}, context=ledger, session=child, root=ROOT)
        code_result = await register.execute({"path": str(program), "summary": "计算程序"}, context=ledger, session=child, root=ROOT)
        check(not table_result.failed and not code_result.failed, "普通表格和程序各自完成登记")
        entry = ledger.get(table_result.meta["handle"])
        check(entry.meta["kind"] == "analysis_result" and entry.path.read_bytes() == table.read_bytes(), "普通文件持久副本可读取")
        check(ledger.get(code_result.meta["handle"]).path.read_bytes() == program.read_bytes(), "程序版本可读取")
        repeat = await register.execute({"path": str(table), "summary": "汇总表", "parents": [str(receptor.handle)]}, context=ledger, session=child, root=ROOT)
        check(repeat.meta.get("handle") == table_result.meta["handle"], "同一内容和来源重复登记复用引用")
        ledger.archive(table_result.meta["handle"], "隔离测试：归档旧版")
        restored = await register.execute({"path": str(table), "summary": "重新交付汇总表", "parents": [str(receptor.handle)]}, context=ledger, session=child, root=ROOT)
        check(not restored.failed and restored.meta["handle"] != table_result.meta["handle"] and ledger.get(restored.meta["handle"]).status == "active",
              "已归档同版不复用为可用引用")
        table_result = restored
        child.add_message(Message(role="assistant", parts=[Part(type=PartType.TEXT, text="已交汇总表与程序"), Part(type=PartType.TOOL, tool_name="register_artifact", tool_status=ToolStatus.COMPLETED, tool_output=table_result.output, tool_meta=table_result.meta), Part(type=PartType.TOOL, tool_name="register_artifact", tool_status=ToolStatus.COMPLETED, tool_output=code_result.output, tool_meta=code_result.meta)]))
        built = build(child, profile("pocket"))
        refs = returned_refs_for(child, built, ledger)
        check(table_result.meta["handle"] in refs and code_result.meta["handle"] in refs, "子报告与返回引用保留两份文件")
        from vsagent.core.agent.execution import reports

        prior = ledger.add("artifact", path=result_file, summary="已有报告引用", meta={"kind": "analysis_result"}, link_current_receptor=False)
        built.report.produced_refs = (str(prior.handle),)
        combined = reports.returned_refs_for(child, built, ledger)
        check({table_result.meta["handle"], code_result.meta["handle"]} <= set(combined),
              "已有报告引用不遮盖后来登记的两个文件")
        check(str(prior.handle) not in combined, "报告里自带的旧引用不算本次产出")
        bad_path = await register.execute({"path": str(source), "summary": "原件"}, context=ledger, session=child, root=ROOT)
        check(bad_path.failed, "原始输入不能冒充本次交付")
        wrong_source = await register.execute({"path": str(table), "summary": "错误来源", "parents": ["receptor#9999"]}, context=ledger, session=child, root=ROOT)
        check(wrong_source.failed, "来源不存在时拒绝登记")
        from vsagent.core.agent.state.ledger import STATUS_INVALIDATED

        invalid = ledger.add("receptor", path=source, summary="已失效来源", status=STATUS_INVALIDATED)
        invalid_source = await register.execute({"path": str(table), "summary": "失效来源", "parents": [str(invalid.handle)]}, context=ledger, session=child, root=ROOT)
        check(invalid_source.failed, "失效来源不能作为文件依据")
        empty = scope.writable / "empty.txt"
        empty.write_text("", encoding="utf-8")
        check((await register.execute({"path": str(empty), "summary": "空文件"}, context=ledger, session=child, root=ROOT)).failed, "空文件不发布引用")
        absent = await register.execute({"path": str(scope.writable / "missing-pk4.txt"), "summary": "不存在"}, context=ledger, session=child, root=ROOT)
        check(absent.failed and "handle" not in absent.meta, "文件缺失时没有可用引用")
        other_scope = scope_for(Session(id="ses_pk4_other", depth=1, agent_role="pocket"), ROOT)
        cross = await register.execute({"path": str(other_scope.writable / "summary.txt"), "summary": "跨任务"}, context=ledger, session=child, root=ROOT)
        check(cross.failed, "跨任务同名文件不能登记")
        snapshot = scope.writable / "saved-copy.txt"
        snapshot.write_text("持久内容", encoding="utf-8")
        persistent = await register.execute({"path": str(snapshot), "summary": "持久核对"}, context=ledger, session=child, root=ROOT)
        check(not persistent.failed, "另一个文件完成持久登记")
        snapshot.write_text("工作区后续改动", encoding="utf-8")
        check(ledger.get(persistent.meta["handle"]).path.read_text(encoding="utf-8") == "持久内容", "工作区后续改动不改变已登记版本")
        blocked = scope.writable / "blocked-root"
        blocked.write_text("占位文件：让交付目录建不出来", encoding="utf-8")
        before_count = len(ledger.entries())
        script_artifact.artifact_root = lambda: blocked / "published"
        persist_failed = await register.execute({"path": str(table), "summary": "持久化失败路径"}, context=ledger, session=child, root=ROOT)
        check(persist_failed.failed and "持久化失败" in persist_failed.output and "handle" not in persist_failed.meta,
              "持久化失败不发布引用")
        check(len(ledger.entries()) == before_count, "持久化失败不留下登记条目")
        script_artifact.artifact_root = lambda: root / "published"
        original_content_dir = products.content_dir

        def cancelled_content_dir(*_args, **_kwargs):
            raise asyncio.CancelledError()

        products.content_dir = cancelled_content_dir
        try:
            cancellation = False
            try:
                await register.execute({"path": str(program), "summary": "取消路径"}, context=ledger, session=child, root=ROOT)
            except asyncio.CancelledError:
                cancellation = True
            check(cancellation and len(ledger.entries()) == before_count, "取消时抛出取消且不登记成功")
        finally:
            products.content_dir = original_content_dir
        second_source = ledger.add("receptor", path=source, summary="第二份真实来源", fingerprint="second")
        third_source = ledger.add("receptor", path=source, summary="无关当前受体", fingerprint="third")
        check(str(ledger.current_receptor()) == str(receptor.handle), "测试不擅自切换正式受体")
        two_sources = await register.execute({"path": str(program), "summary": "两份来源", "parents": [str(receptor.handle), str(second_source.handle)]}, context=ledger, session=child, root=ROOT)
        check(not two_sources.failed, f"两份来源登记返回成功：{two_sources.output}")
        check(not two_sources.failed and [str(item) for item in ledger.get(two_sources.meta["handle"]).parents] == [str(receptor.handle), str(second_source.handle)],
              "两份来源登记不隐式挂接无关当前受体")
        check(not ledger.get(table_result.meta["handle"]).meta["sources"] == ledger.get(two_sources.meta["handle"]).meta["sources"],
              "相同任务可保留不同来源记录")
    finally:
        script_artifact.artifact_root = original_artifacts
    from vsagent.core.agent.domain import rsearch

    original_search = rsearch.search_entries
    original_detail = rsearch.fetch_ligands
    touched: list[str] = []
    def local_search(_body):
        touched.append("search")
        return ["1IEP"], 1, {}
    def forbidden_detail(_ids):
        touched.append("detail")
        raise AssertionError("编号模式不应取详情")
    rsearch.search_entries = local_search
    rsearch.fetch_ligands = forbidden_detail
    try:
        lightweight = await rsearch.SearchPdbTool().run({"query": "已有编号", "detail": "ids"})
        check(not lightweight.failed and lightweight.meta["ids"] == ["1IEP"] and touched == ["search"],
              "仅编号时不额外取详情")
    finally:
        rsearch.search_entries = original_search
        rsearch.fetch_ligands = original_detail
    original = pockets.pockets_dir
    pockets.pockets_dir = lambda: root / "pockets"
    try:
        collection_file = scope.writable / "collection.json"
        collection_file.write_text(json.dumps({"receptor": str(receptor.handle), "pockets": [{"center": [1,2,3], "size": [12,12,12], "source": "当前输入的显式范围"}]}, ensure_ascii=False), encoding="utf-8")
        direct = await pockets.DefinePocketTool().execute({"collection_file": str(collection_file), "receptor": str(receptor.handle)}, context=ledger, session=child, root=ROOT)
        check(not direct.failed and ledger.get(direct.meta["handle"]).meta["kind"] == "pockets", "不运行检测工具登记独立集合")
        direct_entry = ledger.get(direct.meta["handle"])
        check(products.read_json(direct_entry.path / pockets.POCKET_SET_FILE)["pockets"][0]["index"] == 1, "集合文件按索引持久化")
        parent = Session(id="ses_pk4_parent")
        collection_child = Session(id="ses_pk4_collection", depth=1, agent_role="pocket")
        collection_child.add_message(Message(role="assistant", parts=[Part(type=PartType.TEXT, text="已有完整候选集合，可供主控复核"), Part(type=PartType.TOOL, tool_name="define_pocket", tool_status=ToolStatus.COMPLETED, tool_output=direct.output, tool_meta=direct.meta)]))
        from vsagent.core.agent.execution import reports

        built_collection = reports.build(collection_child, profile("pocket"))
        collection_refs = reports.returned_refs_for(collection_child, built_collection, ledger)
        check(direct.meta["handle"] in collection_refs, "不依赖检测工具的集合进入子报告与返回引用")
        report_text = reports.digest(built_collection.report)
        check(direct.meta["handle"] in report_text, "主控摘要可见集合稳定引用")
        direct_item = await pockets.DefinePocketTool().execute({"pockets": direct.meta["handle"], "index": 1}, context=ledger)
        check(not direct_item.failed and ledger.get(direct_item.meta["handle"]).meta["kind"] == "pocket", "独立集合的一项可回读并登记")
        duplicate_collection = await pockets.DefinePocketTool().execute({"collection_file": str(collection_file), "receptor": str(receptor.handle)}, context=ledger, session=child, root=ROOT)
        check(not duplicate_collection.failed and duplicate_collection.meta["handle"] == direct.meta["handle"], "相同集合复用同一可用引用")
        bad_collection = await pockets.DefinePocketTool().execute({"collection_file": str(collection_file), "receptor": str(receptor.handle), "center": "1,2,3", "size": "2,2,2"}, context=ledger, session=child, root=ROOT)
        check(bad_collection.failed, "集合与单对象参数互斥")
        wrong_kind = await pockets.DefinePocketTool().execute({"pockets": table_result.meta["handle"], "index": 1}, context=ledger)
        check(wrong_kind.failed, "普通表不能冒充正式口袋集合")
        outside_collection = await pockets.DefinePocketTool().execute({"collection_file": str(result_file), "receptor": str(receptor.handle)}, context=ledger, session=child, root=ROOT)
        check(outside_collection.failed, "不能登记当前任务以外的集合文件")
        empty_file = scope.writable / "empty-collection.json"
        empty_file.write_text(json.dumps({"receptor": str(receptor.handle), "pockets": []}), encoding="utf-8")
        empty_result = await pockets.DefinePocketTool().execute({"collection_file": str(empty_file), "receptor": str(receptor.handle)}, context=ledger, session=child, root=ROOT)
        check(empty_result.failed and "至少一条" in empty_result.output, "空集合不冒充完整图谱")
        missing_collection = await pockets.DefinePocketTool().execute({"collection_file": str(scope.writable / "missing-collection.json"), "receptor": str(receptor.handle)}, context=ledger, session=child, root=ROOT)
        check(missing_collection.failed and not missing_collection.meta.get("handle"), "集合缺文件不能发布引用")
        invalid_receptor = ledger.add("receptor", path=source, summary="不可用受体", status=STATUS_INVALIDATED)
        inactive_collection = await pockets.DefinePocketTool().execute({"collection_file": str(collection_file), "receptor": str(invalid_receptor.handle)}, context=ledger, session=child, root=ROOT)
        check(inactive_collection.failed, "失效受体不能用于正式集合")
        duplicate_file = scope.writable / "duplicate-collection.json"
        duplicate_file.write_text(json.dumps({"receptor": str(receptor.handle), "pockets": [{"center": [1,2,3], "size": [12,12,12], "source": "相同区域"}, {"center": [1,2,3], "size": [12,12,12], "source": "重复区域"}]}, ensure_ascii=False), encoding="utf-8")
        repeated = await pockets.DefinePocketTool().execute({"collection_file": str(duplicate_file), "receptor": str(receptor.handle)}, context=ledger, session=child, root=ROOT)
        check(repeated.failed and "重复" in repeated.output, "集合重复区域拒绝登记")
        residues = await pockets.DefinePocketTool().execute({"receptor":str(receptor.handle), "residues":"A:315,A:318"}, context=ledger)
        check(not residues.failed and "profile" not in products.read_json(ledger.get(residues.meta["handle"]).path / pockets.POCKET_FILE),
              "残基单对象定义不附加画像计算")
        defined = await pockets.DefinePocketTool().execute({"receptor":str(receptor.handle), "center":"1,2,3", "size":"12,12,12"}, context=ledger)
        check(not defined.failed and ledger.get(defined.meta["handle"]).meta["kind"] == "pocket", "单对象中心与尺寸路径完成登记")
        check((ledger.get(defined.meta["handle"]).path / pockets.POCKET_FILE).is_file(), "单个对象文件可回读")
        found = await pockets.DetectPocketsTool().execute({"receptor":str(receptor.handle), "sources":"ligand"}, context=ledger)
        check(not found.failed and found.meta.get("count",0) > 0, "检测工具生成完整集合")
        collection = ledger.get(found.meta["handle"])
        check(collection.meta["kind"] == "pockets" and (collection.path / pockets.POCKET_SET_FILE).is_file(), "完整集合有独立类型及文件")
        selected = await pockets.DefinePocketTool().execute({"pockets":str(collection.handle), "index":1},context=ledger)
        check(not selected.failed, "集合第一项可选取为单个对象")
        report = Session(id="ses_pk4_report", depth=1, agent_role="pocket")
        report.add_message(Message(role="assistant", parts=[Part(type=PartType.TEXT,text="已完成集合与单项交付"), Part(type=PartType.TOOL,tool_name="detect_pockets",tool_status=ToolStatus.COMPLETED,tool_output=found.output,tool_meta=found.meta)]))
        built=build(report,profile("pocket"))
        refs=returned_refs_for(report,built,ledger)
        check(str(collection.handle) in refs, "报告返回的集合引用可用")
    finally:
        pockets.pockets_dir = original
    # 模型只从工具说明里知道能往哪写：登记与集合定义这两条新入口必须带上本次可写目录。
    from vsagent.core.agent.execution.loop import AgentLoop
    from vsagent.core.agent.tools import ToolRegistry

    items = ToolRegistry()
    items.register(script_artifact.RegisterArtifactTool())
    items.register(pockets.DefinePocketTool())

    class _Described:
        registry = items
        workspace_root = ROOT

    described = {
        row["function"]["name"]: row["function"]["description"]
        for row in AgentLoop.tool_specs(_Described(), child)
    }
    writable_text = scope.writable.relative_to(scope.workspace).as_posix()
    check(writable_text in described["register_artifact"], "登记文件说明写清本次可写目录")
    check(writable_text in described["define_pocket"], "口袋定义说明写清本次可写目录")
    print(f"通过 {len(CHECKS)} 项检查：")
    for item in CHECKS:
        print("  - " + item)


if __name__ == "__main__":
    asyncio.run(main())

