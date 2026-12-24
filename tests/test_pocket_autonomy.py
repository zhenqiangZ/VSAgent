from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.domain import pockets, rsearch, script_artifact, structure  # noqa: E402
from vsagent.core.agent.domain.all_tools import all_names, domain_tools  # noqa: E402
from vsagent.core.agent.execution import reports  # noqa: E402
from vsagent.core.agent.execution.dispatcher import AgentDispatcher  # noqa: E402
from vsagent.core.agent.execution.loop import AgentLoop, READ_ONLY_TOOLS  # noqa: E402
from vsagent.core.agent.execution.pocket_scope import scope_for  # noqa: E402
from vsagent.core.agent.execution.projection import task_fingerprint  # noqa: E402
from vsagent.core.agent.research.workspace import Workspace  # noqa: E402
from vsagent.core.agent.roles import agents, catalog  # noqa: E402
from vsagent.core.agent.roles.contracts.agent import AgentTask  # noqa: E402
from vsagent.core.agent.roles.prompt import stable_prefix  # noqa: E402
from vsagent.core.agent.roles.profiles import profile  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_text  # noqa: E402
from vsagent.core.agent.tools import ReadTool, ToolRegistry  # noqa: E402
from vsagent.core.models import Message, Part, PartRole, PartType, Session, ToolStatus  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def pocket(name: str, task_id: str = "") -> Session:
    session = Session(id=name, depth=1, agent_role="pocket", task_id=task_id or name)
    session.add_message(Message(role="user", parts=[Part(type=PartType.TEXT, text="按已有资料回答")]))
    return session


def visible_specs(session: Session, root: Path) -> list[dict]:
    """按内核同一份名单过滤后的工具说明，用来核对实发清单。"""
    registry = ToolRegistry()
    registry.register(ReadTool(cwd=root))
    for tool in domain_tools():
        registry.register(tool)

    class _Loop:
        workspace_root = root

    _Loop.registry = registry
    return AgentLoop.tool_specs(_Loop(), session)


class _Host:
    """派发器只用到 spawn 与 children_of；这里给最小的那一份。"""

    def __init__(self) -> None:
        self.children: list[Session] = []
        self.calls: list[dict] = []

    def spawn(self, parent: Session, **kwargs) -> Session:
        self.calls.append(kwargs)
        child = Session(
            id=f"ses_pk5_d{len(self.children) + 1}",
            title=str(kwargs.get("title") or ""),
            parent_id=parent.id,
            depth=1,
            agent_role=str(kwargs.get("agent_role") or ""),
            task_id=str(kwargs.get("task_id") or ""),
        )
        self.children.append(child)
        return child

    def children_of(self, parent_id: str) -> list[Session]:
        return [child for child in self.children if child.parent_id == parent_id]


async def _report_checks(work: Path) -> SessionLedger:
    ledger = SessionLedger(session_id="", snapshot_path=work / "report-ledger.json")
    folder = work / "files"
    folder.mkdir(parents=True, exist_ok=True)
    table = folder / "table.csv"
    program = folder / "program.py"
    table.write_text("molecule,value\n", encoding="utf-8")
    program.write_text("print(1)\n", encoding="utf-8")
    mine = ledger.add("artifact", path=table, summary="本次汇总表", meta={"kind": "analysis_result"}, link_current_receptor=False, published_by="task_pk5_report")
    code = ledger.add("artifact", path=program, summary="本次程序", meta={"kind": "analysis_result"}, link_current_receptor=False, published_by="task_pk5_report")
    other = ledger.add("artifact", path=table, summary="别的任务的表", meta={"kind": "analysis_result"}, link_current_receptor=False, published_by="task_other")
    prior = ledger.add("artifact", path=program, summary="报告已有引用", meta={"kind": "analysis_result"}, link_current_receptor=False)
    child = pocket("ses_pk5_report", "task_pk5_report")
    child.add_message(
        Message(
            role="assistant",
            parts=[
                Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text="交付一张表与一份程序。"),
                Part(type=PartType.TOOL, tool_name="registry", tool_status=ToolStatus.COMPLETED,
                     tool_output=f"artifact#{other.handle.seq} 别的任务的表"),
                Part(type=PartType.TOOL, tool_name="read", tool_status=ToolStatus.COMPLETED,
                     tool_output=f"artifact#{other.handle.seq} 出现在正文里"),
                Part(type=PartType.TOOL, tool_name="register_artifact", tool_status=ToolStatus.COMPLETED,
                     tool_output=f"已登记 artifact#{mine.handle.seq}"),
                Part(type=PartType.TOOL, tool_name="register_artifact", tool_status=ToolStatus.COMPLETED,
                     tool_output=f"已登记 artifact#{code.handle.seq}"),
                Part(type=PartType.TOOL, tool_name="define_pocket", tool_status=ToolStatus.COMPLETED,
                     tool_output="这次没有产出任何对象"),
            ],
        )
    )
    child.input_refs = {"已有报告": str(prior.handle)}
    built = reports.build(child, profile("pocket"))
    refs = reports.returned_refs_for(child, built, ledger)
    check(set(refs) == {str(mine.handle), str(code.handle)},
          f"两份应交文件到达主控：{refs}")
    check(str(prior.handle) in built.report.used_refs, "输入引用记为用过")
    check(str(prior.handle) not in refs, "输入引用不算本次产出")
    check(str(other.handle) not in refs, "只在查询与正文里提到的其他任务文件不算交付")
    check(not reports.returned_refs_for(pocket("ses_pk5_text", "task_text"), reports.build(pocket("ses_pk5_text2", "task_text"), profile("pocket")), ledger),
          "纯文字答复没有伪造引用")
    check(reports.MENTION_ONLY_TOOLS == READ_ONLY_TOOLS,
          f"提到与产出的口径与循环层一致：{sorted(reports.MENTION_ONLY_TOOLS)}")
    return ledger


async def main() -> None:
    work = ROOT / ".probe/pk3-05/autonomy"
    work.mkdir(parents=True, exist_ok=True)
    root = ROOT
    source = root / "tests/fixtures/1iep.pdb"
    if not source.is_file():
        source = root / "tests/fixtures/1IEP.pdb"
    ledger = await _report_checks(work)

    # T01：简单咨询按规则直接回答；默认 Pocket 规则里已有这条，不需要再加提示。
    rules_text = (root / "dist/rules/agents/pocket.md").read_text(encoding="utf-8")
    check("概念问题和已有证据足够的问题可以直接回答" in rules_text, "Pocket 规则允许已有证据时直接回答")
    check("需要新增计算时，优先编写和执行可复核的 Python 程序" in rules_text, "计算任务优先考虑可复核程序")
    prefix = stable_prefix(Workspace("ses_pk5_prefix", root), pocket("ses_pk5_prefix"))
    check("全局规则" in prefix and "Pocket" in prefix, "稳定前缀按角色装配")

    # T02：对象明确但没有数据库编号也允许派发；任务书不逼问编号。
    host = _Host()
    dispatcher = AgentDispatcher(host)
    parent = Session(id="ses_pk5_parent", title="父会话")
    parent.add_message(Message(role="user"))
    task = AgentTask(task_id="task_pk5_dispatch", role="pocket", objective="检查这份已给结构的口袋能否容纳配体")
    dispatched = dispatcher.dispatch(parent, task, run=False)
    check(dispatched.created, "明确对象但无数据库号仍可派发")
    book = str(host.calls[0]["task"])
    check("已给结构" in book and "编号" not in book.split("边界：")[0], f"任务书保留原话且不索要编号：{book[:80]}…")

    # T05：用户限制随任务书与指纹一起传下去，执行侧不擅自替换方法。
    constrained = AgentTask(
        task_id="task_pk5_method",
        role="pocket",
        objective="只比较用户列出的两个口袋",
        constraints=("禁止联网", "只比较 1 与 2"),
    )
    host2 = _Host()
    AgentDispatcher(host2).dispatch(Session(id="ses_pk5_parent2"), constrained, run=False)
    book2 = str(host2.calls[0]["task"])
    check("禁止联网" in book2 and "只比较 1 与 2" in book2, "用户限制进入任务书")
    check(
        task_fingerprint("pocket", "只比较用户列出的两个口袋", constraints=("禁止联网", "只比较 1 与 2"))
        != task_fingerprint("pocket", "只比较用户列出的两个口袋"),
        "限制变化会改变内容指纹",
    )

    # T11：本地 mmCIF 能被当资料读出，但不能当受体导入；损坏文件不登记。
    store = work / "structures"
    store.mkdir(parents=True, exist_ok=True)
    original_structure_dir = structure.structure_dir
    structure.structure_dir = lambda: store
    try:
        cif = work / "big.cif"
        cif.write_text("data_x\n_entry.id X\n", encoding="utf-8")
        importer = structure.LoadStructureTool()
        cif_result = await importer.execute({"source": "file", "path": str(cif)}, context=ledger)
        check(cif_result.failed and "读不了 mmCIF" in cif_result.output and "转成 .pdb" in cif_result.output,
              "mmCIF 不给受体导入，并给出可走的路")
        raw = await ReadTool(cwd=root).run({"path": str(cif)})
        check(not raw.failed and "data_x" in raw.output, "mmCIF 作为原始资料仍可读取")
        damaged = work / "broken.pdb"
        damaged.write_text("HEADER 这不是坐标\nEND\n", encoding="utf-8")
        bad = await importer.execute({"source": "file", "path": str(damaged)}, context=ledger)
        check(bad.failed and "坐标" in bad.output, f"损坏文件被拒：{bad.output[:80]}")
        check(not [item for item in ledger.entries() if "broken" in item.summary], "失败文件没有留下受体")
    finally:
        structure.structure_dir = original_structure_dir

    # T12：三种单对象定义仍在；残基路径不算画像；已有画像仍能读出来。
    original_pockets_dir = pockets.pockets_dir
    pockets.pockets_dir = lambda: work / "pockets"
    try:
        receptor = ledger.add("receptor", path=source, summary="隔离受体", fingerprint=fingerprint_text(source.read_text()),
                              meta={"stage": "raw", "chains": [{"chain_id": "A"}]})
        define = pockets.DefinePocketTool()
        # 只查「字段不在」不够：把画像函数换成计数器，证明残基路径压根没调它。
        original_profile = pockets.build_profile
        calls: list[str] = []

        def counting_profile(*args, **kwargs):
            calls.append("profile")
            return original_profile(*args, **kwargs)

        pockets.build_profile = counting_profile
        try:
            residues = await define.execute({"receptor": str(receptor.handle), "residues": "A:315,A:318"}, context=ledger)
            check(not residues.failed, f"残基路径完成定义：{residues.output[:60]}")
            check(not calls, f"残基定义路径没有调用画像：{len(calls)} 次")
        finally:
            pockets.build_profile = original_profile
        residue_file = pockets.products.read_json(ledger.get(residues.meta["handle"]).path / pockets.POCKET_FILE)
        check("profile" not in residue_file, "残基定义产物里没有画像字段")
        centered = await define.execute({"receptor": str(receptor.handle), "center": "1,2,3", "size": "12,12,12"}, context=ledger)
        check(not centered.failed and ledger.get(centered.meta["handle"]).meta["kind"] == "pocket", "中心与尺寸路径完成登记")
        check("盒子 12×12×12" in centered.output, f"局部尺寸带单位口径：{centered.output.splitlines()[1]}")
        # 当前格式的既有口袋集（带旧画像）仍可读出，不要求重新计算。
        from vsagent.core.agent.state.ledger import fingerprint_path as _fingerprint_path
        existing_dir = work / "existing-set"
        existing_dir.mkdir(parents=True, exist_ok=True)
        pockets.products.write_json_atomic(existing_dir / pockets.POCKET_SET_FILE, {
            "kind": "pockets", "receptor": {"handle": str(receptor.handle)},
            "pockets": [{
                "index": 1, "center": [1, 2, 3], "radius": 5.0, "source": "ligand",
                "layer": "ligand", "residues": [], "box": {"center": [1, 2, 3], "size": [12, 12, 12], "source": "radius"},
                "profile": {"residues": 1, "walls": {"named": 1}, "verdict": "保持原样"},
            }],
        })
        existing = ledger.add(
            "artifact", path=existing_dir, summary="既有口袋集",
            fingerprint=_fingerprint_path(existing_dir), parents=[receptor.handle],
            meta={"kind": "pockets", "receptor": str(receptor.handle)},
        )
        picked = await define.execute({"pockets": str(existing.handle), "index": 1}, context=ledger)
        picked_json = pockets.products.read_json(ledger.get(picked.meta["handle"]).path / pockets.POCKET_FILE)
        check(not picked.failed and picked_json.get("profile"), "已有画像的当前格式对象仍可读出")
    finally:
        pockets.pockets_dir = original_pockets_dir

    # T13：未启用检测时用 collection_file 登记合法集合；普通表不能冒充。
    session = pocket("ses_pk5_collect", "task_pk5_collect")
    scope = scope_for(session, root)
    scope.writable.mkdir(parents=True, exist_ok=True)
    collection_file = scope.writable / "collection.json"
    collection_file.write_text(json.dumps({"receptor": str(receptor.handle), "pockets": [
        {"center": [1, 2, 3], "size": [12, 12, 12], "source": "候选一"},
        {"center": [9, 9, 9], "size": [10, 10, 10], "source": "候选二"},
    ]}, ensure_ascii=False), encoding="utf-8")
    pockets.pockets_dir = lambda: work / "collection-pockets"
    try:
        collected = await pockets.DefinePocketTool().execute(
            {"collection_file": str(collection_file), "receptor": str(receptor.handle)},
            context=ledger, session=session, root=root,
        )
        check(not collected.failed and ledger.get(collected.meta["handle"]).meta["kind"] == "pockets",
              "不跑检测也能登记完整集合")
        first = await pockets.DefinePocketTool().execute({"pockets": str(collected.meta["handle"]), "index": 2}, context=ledger)
        check(not first.failed, "集合可按索引取单项")
        fake = scope.writable / "fake.json"
        fake.write_text(json.dumps({"receptor": str(receptor.handle), "pockets": [{"center": [1, 2], "size": [1, 1, 1], "source": "缺一维"}]}), encoding="utf-8")
        bad_shape = await pockets.DefinePocketTool().execute({"collection_file": str(fake), "receptor": str(receptor.handle)},
                                                             context=ledger, session=session, root=root)
        check(bad_shape.failed, "字段不完整的集合不能被登记")
    finally:
        pockets.pockets_dir = original_pockets_dir

    # T14：只预演不切换；确认后才改变当前对象。
    from vsagent.core.agent.domain.listing import SwitchReceptorTool

    switch_ledger = SessionLedger(session_id="", snapshot_path=work / "switch-ledger.json")
    first_receptor = switch_ledger.add("receptor", path=source, summary="第一份", fingerprint="a")
    second_receptor = switch_ledger.add("receptor", path=source, summary="第二份", fingerprint="b")
    switch = SwitchReceptorTool()
    preview = await switch.execute({"receptor": str(second_receptor.handle)}, context=switch_ledger)
    check(not preview.failed and switch_ledger.current_receptor() == first_receptor.handle,
          "只给建议时当前受体不变")
    refused = await switch.execute({"receptor": "receptor#99"}, context=switch_ledger)
    check(refused.failed and switch_ledger.current_receptor() == first_receptor.handle, "无效对象不改变当前状态")
    switched = await switch.execute({"receptor": str(second_receptor.handle), "confirm": True}, context=switch_ledger)
    check(not switched.failed and switch_ledger.current_receptor() == second_receptor.handle, "明确确认后才切换")

    # T15：项目配置覆盖生效；禁用项不进实发清单。
    override = work / "override-root"
    (override / ".vsagent").mkdir(parents=True, exist_ok=True)
    (override / ".vsagent/agents.toml").write_text(
        '[core.python_worker]\ntools = ["read"]\n\n[agents.pocket]\ncore = "python_worker"\ntools = ["register_artifact"]\n',
        encoding="utf-8",
    )
    overridden = agents.role_tools("pocket", override)
    check("read" in overridden and "register_artifact" in overridden, "项目配置覆盖生效")
    registry = ToolRegistry(disabled=frozenset({"read"}))
    registry.register(ReadTool(cwd=root))
    check(not registry.specs(only={"read"}), "禁用项不会出现在实发清单")
    check("write" not in overridden and "bash" not in overridden, "覆盖后不会带回未写出的工具")

    # T16：只取编号不拉详情；零命中、服务失败、截断三种状态分开。
    original_search = rsearch.search_entries
    original_fetch = rsearch.fetch_ligands

    def no_fetch(ids):
        raise AssertionError("detail=ids 不应再取详情")

    try:
        rsearch.search_entries = lambda body: (["1ABC", "2DEF", "3GHI"], 5, [])
        rsearch.fetch_ligands = no_fetch
        search = rsearch.SearchPdbTool()
        ids = await search.run({"uniprot": "P00533", "detail": "ids", "limit": 2})
        check(not ids.failed and ids.meta["detail"] == "ids" and ids.meta["entries"] == [], "只取编号时不拉详情")
        check("本次未取详情" in ids.output and "尚未展示 3 条" in ids.output, "截断与未取详情都写明")
        rsearch.search_entries = lambda body: ([], 0, [])
        empty = await search.run({"uniprot": "P00533"})
        check(not empty.failed and empty.meta["reason"] == "checked" and "查了，确实没有" in empty.output,
              "零命中与失败分开")
        rsearch.search_entries = lambda body: (_ for _ in ()).throw(rsearch.SearchError("模拟 502"))
        failed = await search.run({"uniprot": "P00533"})
        check(failed.failed and failed.meta["reason"] == "failed" and "这次没搜成" in failed.output,
              "服务失败不伪装成零命中")
    finally:
        rsearch.search_entries = original_search
        rsearch.fetch_ligands = original_fetch

    # T17：五个旧入口已全局退役；默认 Pocket 只保留正式定义能力。
    after = list(agents.role_tools("pocket", root))
    retired = {"survey_structures", "assess_structure", "detect_pockets", "compare_pockets", "align_structures"}
    from vsagent.core.agent.coretools import build_core_tools
    registered = set(all_names()) | {item.spec.name for item in domain_tools()} | {
        tool.spec.name for tool in build_core_tools(root=root, memory=None, sessions=None, bash_timeout=120)
    }
    check(not (retired & registered), f"五个旧入口均从全局注册表消失：{sorted(retired & registered)}")
    check(not (retired & set(after)) and "define_pocket" in after, "定义入口保留、旧高层入口退出默认名单")
    visible = json.dumps(visible_specs(session, root), ensure_ascii=False)
    check(all(name not in visible for name in retired), "默认 Pocket 的工具定义不含任何旧入口")

    # T18：源码运行的参考按需读取；打包启动需要另一次真实构建才能声称通过。
    reader = pocket("ses_pk5_reference", "task_pk5_reference")
    reader_scope = scope_for(reader, root)
    allowed, _reason = reader_scope.permitted("read", {"path": "references/pocket_geometry.md"})
    check(allowed, "源码运行可直读指定主题")
    geometry = await ReadTool(cwd=root).run({"path": str(reader_scope.references / "pocket_geometry.md"), "offset": 1, "limit": 2})
    check(not geometry.failed and geometry.output.strip(), "主题正文能读出来")
    check((root / "vsagent.spec").is_file() and "collect" in (root / "vsagent.spec").read_text(encoding="utf-8").lower(),
          "打包入口存在，但本阶段没有真实构建")

    # T19：一份文件只算一份，两份各算一份。
    one_ledger = SessionLedger(session_id="", snapshot_path=work / "one-ledger.json")
    one_folder = work / "one"
    one_folder.mkdir(parents=True, exist_ok=True)
    one_file = one_folder / "answer.csv"
    one_file.write_text("a,b\n", encoding="utf-8")
    one_entry = one_ledger.add("artifact", path=one_file, summary="一份", meta={"kind": "analysis_result"}, link_current_receptor=False, published_by="task_one")
    one_child = pocket("ses_pk5_one", "task_one")
    one_child.add_message(Message(role="assistant", parts=[
        Part(type=PartType.TEXT, role=PartRole.FINAL_ANSWER, text="交一份表。"),
        Part(type=PartType.TOOL, tool_name="register_artifact", tool_status=ToolStatus.COMPLETED, tool_output=f"已登记 {one_entry.handle}"),
    ]))
    one_built = reports.build(one_child, profile("pocket"))
    check(reports.returned_refs_for(one_child, one_built, one_ledger) == [str(one_entry.handle)], "一份文件只算一份交付")
    check(reports.returned_refs_for(pocket("ses_pk5_zero", "task_zero"), reports.build(pocket("ses_pk5_zero2", "task_zero"), profile("pocket")), one_ledger) == [],
          "只给回答时零文件交付")

    print(f"通过 {len(CHECKS)} 项检查：")
    for item in CHECKS:
        print("  - " + item)


if __name__ == "__main__":
    asyncio.run(main())

