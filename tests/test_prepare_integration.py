"""PR-05B 专用集成测试：接口、配置、提示词、注册表与正式交付作为同一可运行版本。

直接执行：``.venv/bin/python tests/test_prepare_integration.py``。
使用隔离 HOME、临时登记表和临时工作区；不联网、不调用模型、不复制真实用户数据。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="pr-05b-integration-", dir=ROOT / ".probe"))
HOME = WORK / "home"
HOME.mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(HOME)
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
os.environ.setdefault("VSA_SAR", "off")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

OLD_TOOLS = frozenset({
    "prepare_receptor", "prepare_ligands", "curate_ligands",
    "import_ligandset", "ingest_ligand_directory", "build_reference_set",
})
STATE_TOOLS = frozenset({
    "invalidate_artifact", "supersede_artifact", "archive_artifact",
    "revalidate_artifact",
})
CHECKS: list[str] = []


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def t01_registry_and_roles() -> None:
    from vsagent.core.agent.coretools import build_core_tools
    from vsagent.core.agent.domain.all_tools import all_names, domain_tools
    from vsagent.core.agent.roles import agents
    from vsagent.core.models import Session

    core = build_core_tools(root=ROOT, memory=None, sessions=None, bash_timeout=120)
    domain = domain_tools()
    registered = {tool.spec.name for tool in [*core, *domain]}
    check(len(registered) == 71, f"当前装配 71 个工具：{len(registered)}")
    check(set(all_names()) == {tool.spec.name for tool in domain}, "all_names 与领域注册表一致")
    check(not (OLD_TOOLS & registered), "六个旧 Prepare 工具均不在注册表")

    assigned: set[str] = set()
    for role in agents.known_roles(ROOT):
        names = agents.role_tools(role, ROOT)
        unknown = sorted(set(names) - registered)
        check(not unknown, f"{role} 的角色工具均有真实注册：{unknown}")
        assigned.update(names)
    for names in agents.all_core(ROOT).values():
        assigned.update(names)
    assigned.add("finish_task")
    check(not sorted(registered - assigned), "注册表无角色/内核孤儿工具")

    prepare_tools = set(agents.role_tools("prepare", ROOT))
    check(
        prepare_tools == {
            "read", "write", "patch", "bash", "registry",
            "grep", "job", "register_product", "product_contract",
        },
        f"Prepare 真实角色清单：{sorted(prepare_tools)}",
    )
    nested = Session(id="ses_pr05b_nested", depth=1, agent_role="prepare")
    allowed = set(agents.allowed_tools(nested, ROOT) or ())
    check("finish_task" in allowed and not (OLD_TOOLS & allowed), "Prepare 嵌套协议只追加 finish_task")
    check("register_product" in prepare_tools and "dock" not in prepare_tools, "Prepare 能登记但不持有下游工具")


def t02_permission_loop_and_labels() -> None:
    from vsagent.core.agent import permission
    from vsagent.core.agent.execution import loop as loop_module
    from vsagent.core.agent.state import event_log

    check(not (OLD_TOOLS & set(permission.DEFAULT_ASK)), "旧工具不在默认询问表")
    check(not (OLD_TOOLS & set(permission.PLAN_DENY)), "旧工具不在 Plan 拒绝表")
    check(not (OLD_TOOLS & set(permission.PATH_ARGUMENTS)), "旧工具不在路径参数表")
    check(set(permission.STATE_TOOLS) == STATE_TOOLS, "共享状态工具集合完整")
    for name in STATE_TOOLS | {"register_product"}:
        check(name in permission.DEFAULT_ASK and name in permission.PLAN_DENY,
              f"{name} 默认要求明确批准且 Plan 拒绝")
    check(not (OLD_TOOLS & set(loop_module.EXECUTE_TOOLS)), "旧工具不在执行放行表")
    check(
        {"register_product", *STATE_TOOLS} <= set(loop_module.EXECUTE_TOOLS),
        "登记与共享状态工具进入执行放行表",
    )
    check(not (OLD_TOOLS & set(event_log._TOOL_LABELS)), "旧工具无展示标签")


def t03_prompt_and_generated_docs() -> None:
    from gen_tools_doc import render
    from vsagent.core.agent.roles import prompt
    from vsagent.core.models import Session

    prepare_text = prompt.agent_rules(ROOT, "prepare")
    check(not any(name in prepare_text for name in OLD_TOOLS), "Prepare 规则无旧工具名")
    check("自主选择方法" in prepare_text and "无需先尝试某个专用工具" in prepare_text, "Prepare 规则按任务选方法")
    principal = prompt.agent_rules(ROOT, "principal")
    check("向 Prepare 派发分子与数据处理任务" in principal, "Principal 含新委派段")
    check("confirm=true" not in prepare_text and "prepare_receptor" not in prepare_text, "Prepare 规则无旧确认示例")
    check(
        prompt.prepare_guidance(Session(id="p", depth=1, agent_role="prepare"), []) == "",
        "无命令/API 可见时不发布动态句",
    )
    bash_only = [{"function": {"name": "bash"}}]
    guided = prompt.prepare_guidance(Session(id="p", depth=1, agent_role="prepare"), bash_only)
    check("--prepare 命令帮助" in guided and "Python API 或" not in guided, "仅命令可见时保留命令帮助")
    check(
        prompt.prepare_guidance(
            Session(id="p", depth=1, agent_role="prepare"),
            bash_only, api_available=True,
        ) == prompt.PREPARE_GUIDANCE,
        "API 已核验时发布完整动态句",
    )
    topics = dict(prompt.all_reference_topics())
    check("preparation_methods.md" in topics and (ROOT / "dist/rules/references" / "preparation_methods.md").is_file(),
          "Prepare 参考资料入口存在")
    rendered, core_count, domain_count = render()
    check((core_count, domain_count) == (21, 50), f"生成器计数：{core_count}+{domain_count}")
    check(rendered == (ROOT / "docs" / "tools.md").read_text(encoding="utf-8"), "docs/tools.md 与注册表逐字节一致")
    check("#### register_product" in rendered and not any(name in rendered for name in OLD_TOOLS),
          "生成文档含登记工具且无旧工具名")


async def t04_public_api_and_formal_delivery() -> None:
    from vsagent.core.agent.domain import downstream
    from vsagent.core.agent.domain.registration import (
        RegisterProductTool,
        RegistrationCancelled,
        RegistrationService,
    )
    from vsagent.core.agent.execution.workspace import workspace_for
    from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_text
    from vsagent.core.models import Session
    from vsagent.core.preparation import products as prep_products
    from vsagent.core.preparation import receptor as prep_receptor
    from vsagent.core.preparation import validation as prep_validation
    from vsagent.core.preparation import io as prep_io
    from vsagent.core.preparation.types import SourceNotFound, ValueContractError

    root = WORK / "delivery"
    root.mkdir(parents=True, exist_ok=True)
    csv_path = root / "ligands.csv"
    csv_path.write_text(
        "id,name,smiles,pchembl_value\nL1,one,CCO,7\nL2,two,,8\n",
        encoding="utf-8",
    )
    batch = prep_io.read_ligands(csv_path)
    check(len(batch.records) == 2 and len(batch.invalid) == 1, "只读保留原始与无效记录")
    check(batch.invalid[0].reason == "empty_smiles" and len(batch.issues) == 1, "坏记录带原因并投影到 issues")
    record_fields = batch.records[0].as_dict()
    check(
        all(key in record_fields for key in ("source_id", "record_id", "status", "reason", "output_refs")),
        "记录公开字段齐全",
    )
    check(bool(batch.provenance.get("raw_sha256")) and bool(batch.counts), "批次带来源摘要与计数")
    try:
        prep_io.read_ligands(root / "missing.csv")
        check(False, "不存在来源应报错")
    except SourceNotFound:
        check(True, "不存在来源报 SourceNotFound")

    source = ROOT / "tests/fixtures/1iep.pdb"
    try:
        prep_receptor.build_receptor(source, padding=99)
        check(False, "非法 padding 应拒绝")
    except ValueContractError as error:
        check("0 到" in str(error), f"非法参数报明确错误：{error}")

    fake = prep_receptor.Parameterization(
        pdbqt="ATOM      1  CA  ALA A   1       0.000   0.000   0.000\nROOT\nENDROOT\nTORSDOF 0\n",
        atoms=1, monomers=1, ignored=(), residues_with_added_h=0,
        residues_with_excess_h=(), excess_bonds=(), chosen_by_fewest_missing_h=(),
    )
    prep = prep_receptor.prepare_receptor(
        source, chain="A", altloc="A", ligand="STI",
        box_center="10,20,30", box_size="26,26,26",
        parameterizer=lambda _text, _relax: fake,
    )
    fp = fingerprint_text(source.read_text(encoding="utf-8"))
    params = prep.build.plan.params(source_fingerprint=fp, meeko_version="test-meeko")
    session = Session(
        id="ses_pr05b_delivery", depth=1, parent_id="parent",
        agent_role="prepare", task_id="task_pr05b",
        task_attempt=1, logical_task_id="task_pr05b", workspace_mode="task",
    )
    ledger = SessionLedger(session_id=session.id, snapshot_path=root / "ledger.json")
    workspace = workspace_for(session, ROOT, ledger=ledger)
    raw = ledger.add(
        "receptor", path=source, summary="1IEP raw",
        fingerprint=fp, frame="1IEP:A",
        meta={"stage": "raw", "pdb_id": "1IEP", "frame": "1IEP:A"},
        published_by="task_pr05b",
    )
    current_before = ledger.current_receptor
    out_dir, reused = prep_products.product_dir(
        workspace.work, "prepared", prep.build.plan.chains, "abc12345", params
    )
    check(not reused, "首次受体产物目录不复用旧目录")
    written = prep_products.write_receptor_product(
        out_dir, build=prep.build, parameterization=prep.parameterization,
        source={
            "handle": str(raw.handle), "summary": "1IEP raw",
            "fingerprint": fp, "stage": "raw", "frame": "1IEP:A",
        },
        params=params,
    )
    check(written["ok"] and prep_products.has_product(out_dir), "公开 API 写入完整受体产物")
    validation = prep_validation.validate_receptor_product(
        out_dir, expected_frame="1IEP:A", expected_source_fingerprint=fp
    )
    check(validation.ok and validation.applicable["docking"].ok, "公开验证器接受产物")

    tool = RegisterProductTool()
    registered = await tool.run({
        "path": out_dir.name, "kind": "receptor", "summary": "prepared receptor",
        "purpose": "prepared_receptor", "parents": [str(raw.handle)],
        "ledger": ledger, "session": session, "root": ROOT,
    })
    check(not registered.failed, f"register_product 正式登记成功：{registered.output}")
    entry = ledger.get(registered.meta["handle"])
    check(entry.meta.get("stage") == "prepared" and entry.meta.get("purpose") == "prepared_receptor",
          "正式产物保存 prepared 身份")
    check(ledger.current_receptor == current_before, "登记不切换当前受体")
    files = downstream.read_receptor_inputs(
        entry, require_pdbqt=True, require_pdb=True, require_ligand=True
    )
    check(files.pdbqt is not None and files.box_file is not None, "下游可按正式引用读取受体产物")
    box_text = Path(files.box_file).read_text(encoding="utf-8")
    check("center_x = 10.000" in box_text and "size_x = 26.000" in box_text, "登记产物保留公开计算盒子")

    entries_before = len(ledger.entries(include_archived=True))
    bad = workspace.work / "bad_receptor"
    bad.mkdir()
    (bad / "receptor.pdb").write_text("ATOM      1  CA  ALA A   1\n", encoding="utf-8")
    rejected = await tool.run({
        "path": bad.name, "kind": "receptor", "summary": "bad receptor",
        "purpose": "prepared_receptor", "parents": [str(raw.handle)],
        "ledger": ledger, "session": session, "root": ROOT,
    })
    check(
        rejected.failed and "pdbqt" in (rejected.output + str(rejected.meta)).lower(),
        f"不完整产物被拒绝并说明缺项：{rejected.output[:120]}",
    )
    check(len(ledger.entries(include_archived=True)) == entries_before, "拒绝登记不改变登记表")

    cancel = threading.Event()
    cancel.set()
    service = RegistrationService(store_root=root / "cancel-store")
    try:
        service.prepare({
            "path": out_dir.name, "kind": "receptor", "summary": "cancel",
            "purpose": "prepared_receptor", "parents": [str(raw.handle)],
        }, session=session, ledger=ledger, root=ROOT, cancel=cancel)
        check(False, "已取消登记应停止")
    except RegistrationCancelled:
        check(True, "登记取消路径明确抛出 RegistrationCancelled")
    check(len(ledger.entries(include_archived=True)) == entries_before, "取消登记不写新条目")


def t05_debug_fixture() -> None:
    import debug_tools
    from vsagent.core.agent.coretools import build_core_tools
    from vsagent.core.agent.domain.all_tools import domain_tools

    registered = {
        tool.spec.name for tool in [
            *build_core_tools(root=ROOT, memory=None, sessions=None, bash_timeout=120),
            *domain_tools(),
        ]
    }
    names = [name for name, _arguments in debug_tools.CALLS]
    check(not (OLD_TOOLS & set(names)), "debug_tools 不含已退役旧工具")
    unknown = sorted(set(names) - registered)
    check(not unknown, f"debug_tools 调用均有真实注册：{unknown}")
    package_tools = {
        tool.spec.name
        for _module_name, tools in debug_tools._tool_modules()
        for tool in tools
    }
    check(not sorted(package_tools - set(names)), "debug_tools 覆盖全部领域包工具")
    check(names.count("register_product") == 1, "debug_tools 含正式登记入口")
    check(names.index("dock") < names.index("validate_docking"), "对接覆盖顺序保留")
    plan = debug_tools._plan(debug_tools._tool_modules())
    check(len(plan) == len(debug_tools.CALLS), "CALLS 每条按位置生成一次调用")
    check(all(arguments is not None for _label, _tool, arguments in plan), "CALLS 参数完整")


async def run() -> None:
    t01_registry_and_roles()
    t02_permission_loop_and_labels()
    t03_prompt_and_generated_docs()
    await t04_public_api_and_formal_delivery()
    t05_debug_fixture()


def main() -> int:
    try:
        asyncio.run(run())
    except Exception as error:  # noqa: BLE001 - 直接执行脚本保留完整回溯
        import traceback
        traceback.print_exc()
        print(f"FAIL: {type(error).__name__}: {error}")
        return 1
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
