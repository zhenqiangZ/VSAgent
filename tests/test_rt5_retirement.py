"""RT5-05：高级工具退役、导出迁移与跨角色正式结果交接。

覆盖 V09 / V10 / T9 / T10。所有对象、账本与工作区都用临时目录和合成夹具，
不读取真实用户历史。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-05-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from vsagent.core.agent.domain import export as export_module  # noqa: E402
from vsagent.core.agent.domain import pockets, products  # noqa: E402
from vsagent.core.agent.domain.all_tools import all_names, domain_tools  # noqa: E402
from vsagent.core.agent.domain.listing import SwitchReceptorTool  # noqa: E402
from vsagent.core.agent.execution.pocket_scope import scope_for  # noqa: E402
from vsagent.core.agent.roles import agents, templates  # noqa: E402
from vsagent.core.agent.roles.contracts.agent import AgentTask  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_text  # noqa: E402
from vsagent.core.agent.validators.inputs import unusable  # noqa: E402
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session, TaskState, ToolStatus  # noqa: E402
from vsagent.core.session_manager import SessionManager  # noqa: E402

CHECKS: list[str] = []
RETIRED = (
    "survey_structures",
    "assess_structure",
    "align_structures",
    "detect_pockets",
    "compare_pockets",
)
SOURCE = ROOT / "tests/fixtures/1iep.pdb"


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def _make_dirs(name: str) -> Path:
    base = WORK / name
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True, exist_ok=True)
    return base


def _ledger(base: Path, sid: str = "rt5-05") -> SessionLedger:
    return SessionLedger(session_id=sid, snapshot_path=base / "ledger.json")


def _receptor(ledger: SessionLedger, *, fingerprint: str | None = None, meta: dict | None = None):
    text = SOURCE.read_text(encoding="utf-8")
    return ledger.add(
        "receptor",
        path=SOURCE,
        summary="1IEP 隔离受体",
        fingerprint=fingerprint or fingerprint_text(text),
        meta=meta or {"stage": "raw", "pdb_id": "1IEP", "chains": [{"chain_id": "A"}]},
    )


def test_v09_cold_start() -> None:
    """V09：新进程加载生产/调试注册表与导出入口，旧名称与旧建议均不出现。"""
    code = r'''
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
from vsagent.core.agent.coretools import build_core_tools
from vsagent.core.agent.domain.all_tools import domain_tools, all_names
from vsagent.core.agent.domain.export import WriteRunTool, OpenViewerTool
from vsagent.core.agent.roles import agents
from vsagent.core.agent.tools import ToolRegistry
from vsagent.core.models import Session
import debug_tools

core = build_core_tools(root=root, memory=None, sessions=None, bash_timeout=120)
domain = domain_tools()
registry = ToolRegistry()
for tool in [*core, *domain]:
    registry.register(tool)
debug = [tool.spec.name for _m, tools in debug_tools._tool_modules() for tool in tools]
pocket = agents.role_tools("pocket", root)
session = Session(id="ses_rt5_cold_pocket", depth=1, parent_id="p", agent_role="pocket")
allowed = list(agents.allowed_tools(session, root) or ())
print(json.dumps({
    "production": list(registry.names()),
    "debug": debug,
    "domain": list(all_names()),
    "pocket_tools": list(pocket),
    "pocket_allowed": allowed,
    "write_run_desc": WriteRunTool.spec.description,
    "write_run_params": json.dumps(WriteRunTool.spec.parameters, ensure_ascii=False),
    "open_viewer_desc": OpenViewerTool.spec.description,
    "debug_calls": [name for name, _ in debug_tools.CALLS],
}, ensure_ascii=False))
'''
    env = {**os.environ, "VSA_TOOLSET": ""}
    result = subprocess.run(
        [sys.executable, "-c", code, str(ROOT)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    check(result.returncode == 0, f"新进程冷启动成功：{result.stderr[-300:]}")
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    for key in ("production", "debug", "domain", "pocket_tools", "pocket_allowed", "debug_calls"):
        check(not (set(RETIRED) & set(payload[key])), f"{key} 不含旧入口：{set(RETIRED) & set(payload[key])}")
    check("define_pocket" in payload["pocket_tools"], "Pocket 仍保留正式定义入口")
    for text in (payload["write_run_desc"], payload["write_run_params"], payload["open_viewer_desc"]):
        check(not any(name in text for name in RETIRED), "导出入口说明不再推荐旧工具")
    check("当前资料不足以核实所需对象" in payload["write_run_desc"] or "缺少有效数据" in payload["write_run_desc"],
          "导出说明写明缺少依据时的失败语义")



def test_v06_effective_tool_sets() -> None:
    """V06（全局退役部分）：默认业务集合、嵌套协议、其他角色与 full 装配。"""
    expected = [
        "read", "write", "patch", "bash", "registry",
        "search_pdb", "load_structure", "define_pocket", "register_artifact",
    ]
    check(list(agents.role_tools("pocket", ROOT)) == expected,
          f"Pocket 默认业务集合精确为九项：{agents.role_tools('pocket', ROOT)}")
    child = Session(id="ses_rt5_v06_child", depth=1, parent_id="p", agent_role="pocket")
    check(set(agents.allowed_tools(child, ROOT) or ()) == set(expected) | {"finish_task"},
          "嵌套 Pocket 增加 finish_task 协议口")
    for role in agents.known_roles(ROOT):
        if role == "pocket":
            continue
        check(not (set(RETIRED) & set(agents.role_tools(role, ROOT))),
              f"{role} 角色清单不含退役工具")
    saved = os.environ.get(agents.ENV)
    os.environ[agents.ENV] = "full"
    try:
        check(agents.allowed_tools(child, ROOT) is None, "full 调试档不做角色过滤")
    finally:
        if saved is None:
            os.environ.pop(agents.ENV, None)
        else:
            os.environ[agents.ENV] = saved

async def _test_t09_collection_validation() -> None:
    """T9：合法、重复、错误归属三类候选集合，失败不改变共享状态。"""
    base = _make_dirs("t09")
    ledger = _ledger(base)
    receptor = _receptor(ledger)
    other = _receptor(ledger, fingerprint="other-fp", meta={"stage": "raw", "pdb_id": "1IEP", "chains": [{"chain_id": "A"}]})
    original_dir = pockets.pockets_dir
    pockets.pockets_dir = lambda: base / "pockets"
    session = Session(id="ses_rt5_t09", depth=1, agent_role="pocket", task_id="task_rt5_t09")
    scope = scope_for(session, ROOT)
    scope.writable.mkdir(parents=True, exist_ok=True)
    file = scope.writable / "collection.json"
    file.write_text(json.dumps({
        "receptor": str(receptor.handle),
        "pockets": [
            {"center": [1, 2, 3], "size": [12, 12, 12], "source": "候选一"},
            {"center": [9, 8, 7], "size": [10, 10, 10], "source": "候选二"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    before_current = str(ledger.current_receptor())
    try:
        legal = await pockets.DefinePocketTool().execute(
            {"collection_file": str(file), "receptor": str(receptor.handle)},
            context=ledger, session=session, root=ROOT,
        )
        check(not legal.failed and ledger.get(legal.meta["handle"]).meta["kind"] == "pockets", "合法集合完成正式登记")
        duplicate = await pockets.DefinePocketTool().execute(
            {"collection_file": str(file), "receptor": str(receptor.handle)},
            context=ledger, session=session, root=ROOT,
        )
        check(not duplicate.failed and duplicate.meta["handle"] == legal.meta["handle"], "重复登记复用同一正式引用")
        duplicate_file = scope.writable / "duplicate.json"
        duplicate_file.write_text(json.dumps({
            "receptor": str(receptor.handle),
            "pockets": [
                {"center": [1, 2, 3], "size": [12, 12, 12], "source": "重复一"},
                {"center": [1, 2, 3], "size": [12, 12, 12], "source": "重复二"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        count = len(ledger.entries())
        repeated = await pockets.DefinePocketTool().execute(
            {"collection_file": str(duplicate_file), "receptor": str(receptor.handle)},
            context=ledger, session=session, root=ROOT,
        )
        check(repeated.failed and "重复" in repeated.output, "候选重复区域拒绝登记")
        wrong_file = scope.writable / "wrong-owner.json"
        wrong_file.write_text(json.dumps({
            "receptor": str(other.handle),
            "pockets": [{"center": [2, 2, 2], "size": [10, 10, 10], "source": "别的受体"}],
        }, ensure_ascii=False), encoding="utf-8")
        wrong = await pockets.DefinePocketTool().execute(
            {"collection_file": str(wrong_file), "receptor": str(receptor.handle)},
            context=ledger, session=session, root=ROOT,
        )
        check(wrong.failed and "不一致" in wrong.output, "错误归属集合拒绝登记")
        check(len(ledger.entries()) == count, "失败的集合登记不留下条目")
        check(str(ledger.current_receptor()) == before_current, "集合登记不自动改变当前受体")
    finally:
        pockets.pockets_dir = original_dir


async def _test_export_and_handoff() -> None:
    """V10 / 导出对照：正式集合与单口袋可导出；关闭上游后仍可用；失权与错误归属不泄露。"""
    base = _make_dirs("v10")
    original_pockets_dir = pockets.pockets_dir
    original_runs_dir = export_module.runs_dir
    durable_pockets = base / "durable-pockets"
    pockets.pockets_dir = lambda: durable_pockets
    export_module.runs_dir = lambda: base / "runs"
    ledger_path = base / "ledger.json"
    ledger = SessionLedger(session_id="rt5-upstream", snapshot_path=ledger_path)
    receptor = _receptor(ledger)
    other = _receptor(ledger, fingerprint="other-fp", meta={"stage": "raw", "pdb_id": "1IEP", "chains": [{"chain_id": "A"}]})
    session = Session(id="ses_rt5_upstream", depth=1, agent_role="pocket", task_id="task_rt5_upstream")
    scope = scope_for(session, ROOT)
    scope.writable.mkdir(parents=True, exist_ok=True)
    collection_file = scope.writable / "collection.json"
    collection_file.write_text(json.dumps({
        "receptor": str(receptor.handle),
        "pockets": [
            {"center": [1, 2, 3], "size": [12, 12, 12], "source": "候选一"},
            {"center": [9, 8, 7], "size": [10, 10, 10], "source": "候选二"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    try:
        defined = await pockets.DefinePocketTool().execute(
            {"collection_file": str(collection_file), "receptor": str(receptor.handle)},
            context=ledger, session=session, root=ROOT,
        )
        check(not defined.failed, f"正式集合登记成功：{defined.output[:120]}")
        collection_handle = defined.meta["handle"]
        single = await pockets.DefinePocketTool().execute(
            {"receptor": str(receptor.handle), "center": "5,6,7", "size": "14,14,14"},
            context=ledger,
        )
        check(not single.failed, f"单口袋正式定义成功：{single.output[:120]}")
        single_handle = single.meta["handle"]
        # 上游工作区关闭：删除任务工作区目录，正式对象仍在持久 pocket 目录。
        shutil.rmtree(scope.workspace, ignore_errors=True)
        # 用新账本重新加载，模拟新任务读取已登记结果。
        ledger2 = SessionLedger(session_id="rt5-downstream", snapshot_path=ledger_path)
        check(ledger2.load(), "新任务从当前格式账本快照恢复")
        check(ledger2.get(collection_handle).meta["kind"] == "pockets", "新任务可读取登记的正式集合引用")
        tool = export_module.WriteRunTool()
        collection_run = await tool.execute(
            {"receptor": str(receptor.handle), "pockets": collection_handle, "run_id": "collection-run"},
            context=ledger2, task_state=TaskState(),
        )
        check(not collection_run.failed and collection_run.meta.get("pockets") == 2, "正式集合可导出到运行目录")
        single_run = await tool.execute(
            {"receptor": str(receptor.handle), "pockets": single_handle, "run_id": "single-run"},
            context=ledger2, task_state=TaskState(),
        )
        check(not single_run.failed and single_run.meta.get("pockets") == 1, "显式单口袋可导出到运行目录")
        wrong_owner = await tool.execute(
            {"receptor": str(other.handle), "pockets": collection_handle, "run_id": "wrong-owner"},
            context=ledger2, task_state=TaskState(),
        )
        check(wrong_owner.failed and "不属于当前受体" in wrong_owner.output, "错误归属的口袋集不能导出")
        missing = await tool.execute(
            {"receptor": str(other.handle), "run_id": "missing"},
            context=ledger2, task_state=TaskState(),
        )
        check(missing.failed and "当前资料不足以核实所需对象" in missing.output,
              "缺少有效口袋数据时返回可解释错误，不隐式分析")
        # 元数据带 uniprot 也不能触发隐式复合物检索。
        with_uniprot = _receptor(
            ledger2, fingerprint="uniprot-fp",
            meta={"stage": "raw", "pdb_id": "1IEP", "uniprot": "P00519", "chains": [{"chain_id": "A"}]},
        )
        calls = {"complex": 0}
        original_complex = pockets.complex_pockets
        def spy(**kwargs):
            calls["complex"] += 1
            return original_complex(**kwargs)
        pockets.complex_pockets = spy
        try:
            implicit = await tool.execute(
                {"receptor": str(with_uniprot.handle), "run_id": "implicit-run"},
                context=ledger2, task_state=TaskState(),
            )
        finally:
            pockets.complex_pockets = original_complex
        check(implicit.failed and calls["complex"] == 0, "receptor 元数据里的 uniprot 不触发隐式分析")
        # 新任务失权：不能读取上游任务工作区文件。
        new_session = Session(id="ses_rt5_downstream", depth=1, agent_role="pocket", task_id="task_rt5_downstream")
        new_scope = scope_for(new_session, ROOT)
        permitted, reason = new_scope.permitted("read", {"path": str(collection_file)})
        check(not permitted, f"失权的新任务不能读取上游工作区文件：{reason}")
    finally:
        pockets.pockets_dir = original_pockets_dir
        export_module.runs_dir = original_runs_dir


async def _test_t10_prepare_and_contracts() -> None:
    """T10：公开制备 API 读取正式口袋，登记后对 Docking/Mechanism 做只读契约验证。"""
    base = _make_dirs("t10")
    ledger = _ledger(base)
    receptor = _receptor(ledger)
    original_pockets_dir = pockets.pockets_dir
    pockets.pockets_dir = lambda: base / "pockets"
    try:
        defined = await pockets.DefinePocketTool().execute(
            {"receptor": str(receptor.handle), "residues": "A:315,A:318,A:360"},
            context=ledger,
        )
        check(not defined.failed, "临时登记得到指定口袋对象")
        pocket_handle = defined.meta["handle"]
        pocket_entry = ledger.get(pocket_handle)
        pocket_payload = products.read_json(pocket_entry.path / pockets.POCKET_FILE)
        pocket_center = pocket_payload["center"]
        pocket_size = pocket_entry.meta["size"]

        from vsagent.core.agent.domain.registration import RegistrationService
        from vsagent.core.agent.execution.workspace import workspace_for
        from vsagent.core.preparation import products as prep_products
        from vsagent.core.preparation import receptor as prep_receptor

        session = Session(
            id="ses_rt5_t10", depth=1, parent_id="p",
            agent_role="prepare", task_id="task_rt5_t10",
            task_attempt=1, logical_task_id="task_rt5_t10",
            workspace_mode="task",
        )
        workspace = workspace_for(session, base, ledger=ledger)
        fake = prep_receptor.Parameterization(
            pdbqt="ATOM      1  CA  ALA A   1       0.000   0.000   0.000\n",
            atoms=1, monomers=1, ignored=(), residues_with_added_h=0,
            residues_with_excess_h=(), excess_bonds=(),
            chosen_by_fewest_missing_h=(),
        )
        prep = prep_receptor.prepare_receptor(
            SOURCE, chain="A", altloc="A", ligand="STI",
            pocket_box=(pocket_center, pocket_size),
            pocket_label=pocket_handle,
            parameterizer=lambda _text, _relax: fake,
        )
        fp = fingerprint_text(SOURCE.read_text(encoding="utf-8"))
        params = prep.build.plan.params(
            source_fingerprint=fp, meeko_version="test-meeko"
        )
        out_dir, _reused = prep_products.product_dir(
            workspace.work, "prepared", prep.build.plan.chains, "t10", params
        )
        prep_products.write_receptor_product(
            out_dir, build=prep.build, parameterization=prep.parameterization,
            source={
                "handle": str(receptor.handle), "summary": "1IEP 隔离受体",
                "fingerprint": fp, "stage": "raw", "frame": "1IEP:A",
            },
            params=params,
        )
        service = RegistrationService(store_root=base / "store")
        registered = service.register(
            {
                "path": out_dir.name, "kind": "receptor",
                "summary": "prepared receptor",
                "purpose": "prepared_receptor",
                "parents": [str(receptor.handle), pocket_handle],
            },
            session=session, ledger=ledger, root=base,
        )
        check(registered.ok, f"公开 API 产物正式登记成功：{registered.missing or registered.message}")
        prepared_entry = ledger.get(registered.handle)
        box_text = (prepared_entry.path / "box.txt").read_text(encoding="utf-8")
        check(
            f"center_x = {pocket_center[0]:.3f}" in box_text,
            f"公开制备 API 的盒子来自指定正式口袋：{box_text}",
        )
        # Docking / Mechanism 的只读契约：用正式引用构造 AgentTask，往返序列化且不改登记表。
        entries_before = len(ledger.entries(include_archived=True))
        for role, inputs, declared in (
            ("docking", {"prepared_receptor": str(prepared_entry.handle), "pocket": pocket_handle}, ()),
            ("mechanism", {"prepared_receptor": str(prepared_entry.handle), "pocket": pocket_handle}, ("MechanismReport",)),
        ):
            task = AgentTask(
                task_id=f"task_rt5_{role}",
                role=role,
                objective="只读契约验证",
                input_refs=inputs,
                required_outputs=templates.outputs_for(role, declared=declared),
            )
            restored = AgentTask.from_dict(task.to_dict())
            check(restored.input_refs == inputs, f"{role} 契约往返保留正式引用")
            check(bool(restored.required_outputs), f"{role} 模板给出可核对交付物")
            bad_refs = unusable(list(inputs.values()), ledger)
            check(bad_refs == (), f"{role} 引用的正式对象都可用：{bad_refs}")
        check(len(ledger.entries(include_archived=True)) == entries_before, "只读契约验证不改变登记表")
    finally:
        pockets.pockets_dir = original_pockets_dir


async def _test_current_format_restore() -> None:
    """当前格式状态恢复：历史记录里的旧工具文本仍保留，不因退役而损坏恢复。"""
    base = _make_dirs("restore")
    state_path = base / "state.toml"
    manager = SessionManager(state_path)
    session = manager.new_session("RT5 当前格式恢复")
    message = session.add_message(Message(role="assistant", session_id=session.id))
    message.add_part(Part(type=PartType.TOOL, tool_name="detect_pockets", tool_status=ToolStatus.COMPLETED, tool_output="旧记录保留"))
    message.add_part(Part(type=PartType.TEXT, text="历史结果"))
    manager.save_to_toml()
    reloaded = SessionManager(state_path)
    check(reloaded.load_from_toml(), "当前格式状态文件可重新载入")
    restored = reloaded.get_session(session.id)
    check(restored is not None, "恢复后能找回会话")
    check(
        restored is not None
        and any(part.tool_name == "detect_pockets" for msg in restored.messages for part in msg.parts),
        "历史记录中的旧名称文本原样保留",
    )
    # 现有结构全景产物仍可按当前格式读取。
    survey_dir = base / "Q15858-survey-current"
    survey_dir.mkdir()
    products.write_json_atomic(survey_dir / "survey.json", {
        "format": 1, "accession": "Q15858", "total": 1, "fetched": 1,
        "groups": [], "polymers": [], "additives": [], "apo": [], "missing": [], "entries": [],
    })
    payload = products.read_json(survey_dir / "survey.json")
    check(payload["format"] == 1 and payload["accession"] == "Q15858", "当前格式结构全景文件可读")


async def main() -> None:
    try:
        test_v09_cold_start()
        test_v06_effective_tool_sets()
        await _test_t09_collection_validation()
        await _test_export_and_handoff()
        await _test_t10_prepare_and_contracts()
        await _test_current_format_restore()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
