"""PR-05A 专用测试：六个旧工具退场、注册表与角色归属。

入口：``.venv/bin/python tests/test_prepare_toolset.py``
使用隔离 HOME、临时 tools.toml 与合成注册表；不联网、不写用户数据。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / ".probe" / "prepare" / "pr-05a"
EVIDENCE.mkdir(parents=True, exist_ok=True)
TMP_HOME = Path(tempfile.mkdtemp(prefix="home-", dir=EVIDENCE))
os.environ["HOME"] = str(TMP_HOME)
os.environ["USERPROFILE"] = str(TMP_HOME)
sys.path.insert(0, str(ROOT))

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


OLD_TOOLS = (
    "prepare_receptor",
    "prepare_ligands",
    "curate_ligands",
    "import_ligandset",
    "ingest_ligand_directory",
    "build_reference_set",
)
STATE_TOOLS = (
    "invalidate_artifact",
    "supersede_artifact",
    "archive_artifact",
    "revalidate_artifact",
)


def test_old_tool_classes_and_modules_removed() -> None:
    from vsagent.core.agent.domain import all_tools, ligand

    names = set(all_tools.all_names())
    for name in OLD_TOOLS:
        check(name not in names, f"领域注册表不含旧入口：{name}")
    check("register_product" in names, "领域注册表包含 register_product")
    check("align_ligands" in names, "保留 align_ligands")
    modules = {m.__name__.rsplit(".", 1)[-1] for m in all_tools.MODULES}
    check("artifacts" in modules, "artifacts 仍在 MODULES")
    check("script_artifact" in modules, "script_artifact 仍在 MODULES")
    module_names = [m.__name__.rsplit(".", 1)[-1] for m in all_tools.MODULES]
    check("receptor" not in module_names, "receptor 已从 MODULES 移除")
    check("registration" in module_names, "registration 已加入 MODULES")
    check(module_names.count("registration") == 1, "registration 只注册一次")
    check([tool.spec.name for tool in ligand.domain_tools()] == ["align_ligands"],
          "ligand 模块仅保留对齐工具")
    check(not (ROOT / "vsagent/core/agent/domain/receptor.py").exists(),
          "旧受体转发模块已删除")
    source = (ROOT / "vsagent/core/agent/domain/ligand.py").read_text(encoding="utf-8")
    for old_class in (
        "ImportLigandsetTool",
        "IngestLigandDirectoryTool",
        "PrepareLigandsTool",
        "CurateLigandsTool",
        "BuildReferenceSetTool",
    ):
        check(old_class not in source, f"旧类源码已删除：{old_class}")
    init_text = (ROOT / "vsagent/core/agent/domain/__init__.py").read_text(encoding="utf-8")
    check('"receptor"' not in init_text, "domain 包导出不含 receptor")
    check('"registration"' in init_text, "domain 包导出包含 registration")


def test_roles_configuration() -> None:
    from vsagent.core.agent.roles import agents

    prepare = agents.role_tools("prepare", ROOT)
    expected = (
        "read", "write", "patch", "bash", "registry",
        "grep", "job", "register_product",
    )
    check(prepare == expected, f"Prepare 角色 8 项且顺序稳定：{prepare}")
    check(len(prepare) == 8, "Prepare 业务能力为 8 项")
    check(agents.core_tools("python_worker", ROOT) == (
        "read", "write", "patch", "bash", "registry",
    ), "python_worker 保留五个基础工具")
    entry = agents.entry("prepare", ROOT)
    check(entry.core == "python_worker", "Prepare 使用 python_worker")
    check(entry.inputs == () and entry.prerequisites == () and entry.limits == (),
          "Prepare 输入、前置与限制显式为空")
    check(entry.outputs == ("prepared_receptor", "prepared_ligand_set"),
          "Prepare 保留两项交付声明")
    capability = agents.capability("prepare", ROOT)
    check(capability["prerequisites"] == (), "能力目录不继承固定 pocket 前置")

    nested = SimpleNamespace(agent_role="prepare", parent_id="parent", depth=1)
    assigned = agents.allowed_tools(nested, ROOT)
    check(assigned is not None and tuple(assigned) == (*expected, "finish_task"),
          "Prepare 嵌套会话默认另有 finish_task")
    root_like_role = SimpleNamespace(agent_role="prepare", parent_id="", depth=0)
    check(tuple(agents.allowed_tools(root_like_role, ROOT) or ()) == expected,
          "非嵌套 Prepare 不附带 finish_task")

    orchestrator = agents.core_tools("orchestrator", ROOT)
    for name in STATE_TOOLS:
        check(name in orchestrator, f"主控档包含状态工具：{name}")
        check(name not in prepare, f"状态工具已移出 Prepare：{name}")
    check(orchestrator[-len(STATE_TOOLS):] == STATE_TOOLS,
          "四个状态工具合入 orchestrator 尾部且顺序不变")
    check(len(orchestrator) == len(set(orchestrator)), "orchestrator 无重复工具")
    pocket = agents.role_tools("pocket", ROOT)
    check("load_structure" in pocket and "define_pocket" in pocket,
          "Pocket 配置保持不变")
    check(agents.entry("pocket", ROOT).core == "python_worker",
          "Pocket 仍使用 python_worker")

    all_assigned = set(orchestrator)
    for role in agents.known_roles(ROOT):
        names = agents.role_tools(role, ROOT)
        check(len(names) == len(set(names)), f"{role} 工具名单无重复")
        check(not (set(names) & set(OLD_TOOLS)), f"{role} 不含已退场入口")
        all_assigned.update(names)
    check(not (set(OLD_TOOLS) & all_assigned), "所有角色均不装配旧入口")
    for name in ("register_product", *STATE_TOOLS):
        check(name in all_assigned, f"保留工具都有角色归属：{name}")


def root_like() -> SimpleNamespace:
    return SimpleNamespace(agent_role="", parent_id="", depth=0)


def test_real_registry_and_disabled_config() -> None:
    from vsagent.core.agent.coretools import build_core_tools
    from vsagent.core.agent.domain.all_tools import all_names, domain_tools
    from vsagent.core.agent.execution.loop import missing_tool_reason
    from vsagent.core.agent.permission import load_disabled
    from vsagent.core.agent.roles import agents
    from vsagent.core.agent.tools import ToolRegistry

    def assemble(disabled: frozenset[str] = frozenset()) -> ToolRegistry:
        registry = ToolRegistry(disabled=disabled)
        for tool in build_core_tools(root=ROOT, memory=None, sessions=None, bash_timeout=120):
            registry.register(tool)
        for tool in domain_tools():
            registry.register(tool)
        return registry

    registry = assemble()
    names = registry.names()
    check(len(names) == len(set(names)), "真实注册表无重复名字")
    for name in all_names():
        check(name in names, f"领域工具已真实注册：{name}")
    for name in OLD_TOOLS:
        check(name not in names, f"真实注册表不含旧入口：{name}")
    for name in ("register_product", *STATE_TOOLS):
        check(registry.get(name) is not None, f"真实注册表可取得：{name}")
    specs = {
        item["function"]["name"]
        for item in registry.specs(only=agents.role_tools("prepare", ROOT))
    }
    check(specs == set(agents.role_tools("prepare", ROOT)),
          "Prepare 模型工具与角色名单一致")
    check("register_product" in specs and not (specs & set(OLD_TOOLS)),
          "Prepare 模型工具不出现旧名字")

    project = TMP_HOME / "project"
    (project / ".vsagent").mkdir(parents=True)
    (project / ".vsagent" / "tools.toml").write_text(
        "[tools]\nregister_product = false\nalign_ligands = false\n", encoding="utf-8"
    )
    disabled, _source = load_disabled(project)
    check({"register_product", "align_ligands"} <= set(disabled),
          "工具开关禁用配置可读取")
    filtered = assemble(disabled)
    check(filtered.get("register_product") is None, "被禁用工具不装配")
    check(filtered.get("align_ligands") is None, "被禁用的保留工具不装配")
    message = missing_tool_reason(filtered, "register_product", root_like())
    check("已被禁用" in message and ".vsagent/tools.toml" in message,
          "被禁用后告知真实原因且不教绕道")


def test_registration_permission_and_state_messages() -> None:
    from vsagent.core.agent.domain.all_tools import domain_tools
    from vsagent.core.agent.permission import DEFAULT_ASK, PermissionPolicy, Verdict
    from vsagent.core.agent.roles import agents

    registration = next(
        tool for tool in domain_tools() if tool.spec.name == "register_product"
    )
    policy = PermissionPolicy()
    decision = policy.check(
        registration,
        {"path": "out/product", "kind": "receptor", "summary": "s"},
        agent_name="Build",
    )
    check(decision.verdict == Verdict.ASK and "register_product" in DEFAULT_ASK,
          "正式登记默认要求明确批准")
    prep = set(agents.role_tools("prepare", ROOT))
    states = [tool for tool in domain_tools() if tool.spec.name in STATE_TOOLS]
    check(len(states) == 4, "四个共享状态工具均真实可装配")
    for tool in states:
        check(tool.spec.name not in prep,
              f"{tool.spec.name} 不可由 Prepare 调用")
        check(tool.primary_argument and tool.context_argument == "ledger",
              f"{tool.spec.name} 仍需明确对象 handle 与会话登记表")


def main() -> int:
    try:
        test_old_tool_classes_and_modules_removed()
        test_roles_configuration()
        test_real_registry_and_disabled_config()
        test_registration_permission_and_state_messages()
    except AssertionError as error:
        print(f"FAIL: {error}")
        return 1
    finally:
        shutil.rmtree(TMP_HOME, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
