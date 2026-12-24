"""PR-04A 专用测试：角色合同（配置语义）与任务调度。

直接执行：`.venv/bin/python tests/test_prepare_autonomy.py`

全部使用临时目录、隔离 HOME 与合成会话；不访问真实登记表、不联网、不付费。
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="pr-04a-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
os.environ["HOME"] = str(WORK / "home")
Path(os.environ["HOME"]).mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import dependency  # noqa: E402
from vsagent.core.agent.execution.dispatcher import (  # noqa: E402
    AgentDispatcher,
    DispatcherBlocked,
    DispatcherError,
)
from vsagent.core.agent.execution.projection import Delegation  # noqa: E402
from vsagent.core.agent.execution.spawn import _light_delegation  # noqa: E402
from vsagent.core.agent.roles import agents, catalog, profiles, templates  # noqa: E402
from vsagent.core.agent.roles.contracts import AgentTask  # noqa: E402
from vsagent.core.agent.state.ledger import SessionLedger  # noqa: E402
from vsagent.core.models import Session  # noqa: E402

CHECKS: list[str] = []


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


class Host:
    """最小 host：只实现 dispatcher 用到的 spawn / children_of。"""

    def __init__(self) -> None:
        self.children: list[Session] = []
        self.calls: list[dict[str, Any]] = []
        self.ledger: Any = None

    def spawn(self, parent: Session, **kwargs: Any) -> Session:
        self.calls.append(kwargs)
        item = Session(
            id=f"ses_dispatch_{len(self.children) + 1}",
            parent_id=parent.id,
            depth=1,
            agent_role=str(kwargs.get("agent_role") or ""),
            task_id=str(kwargs.get("task_id") or ""),
            status="done",
            task_status="completed",
        )
        self.children.append(item)
        return item

    def children_of(self, parent_id: str) -> list[Session]:
        return [item for item in self.children if item.parent_id == parent_id]

    def ledger_for(self, _session: Session) -> Any:
        return self.ledger

    def wait(self, _ids: Any, timeout: float | None = None) -> None:
        return None

    def cancel(self, _sid: str) -> None:
        return None


def write_config(root: Path, body: str) -> Path:
    path = root / ".vsagent" / "agents.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _reset() -> None:
    agents.reset()
    for module in list(sys.modules.values()):
        cache = getattr(module, "_table", None)
        if hasattr(cache, "cache_clear"):
            cache.cache_clear()



def t01_four_fields() -> None:
    """四字段：缺失继承、空列表取消、非法类型报错。"""
    with tempfile.TemporaryDirectory(dir=WORK) as raw:
        root = Path(raw)
        write_config(root, '[agents.docking]\ncore = "worker_ro"\ntools = ["dock"]\n')
        _reset()
        got = agents.capability("docking", root)
        check(got["inputs"] == ("prepared_receptor", "prepared_ligand_set"), "T01 缺字段继承角色目录（inputs）")
        check(got["outputs"] == ("docking_result",), "T01 缺字段继承角色目录（outputs）")
        check(got["prerequisites"] == ("prepare",), "T01 缺字段继承角色目录（prerequisites）")
        check(got["limits"] == ("prepared_inputs_required",), "T01 缺字段继承角色目录（limits）")

        write_config(
            root,
            '[agents.docking]\ncore = "worker_ro"\ntools = ["dock"]\n'
            'inputs = []\noutputs = []\nprerequisites = []\nlimits = []\n',
        )
        _reset()
        got = agents.capability("docking", root)
        check(got["inputs"] == (), "T01 显式空列表取消 inputs，不回退默认")
        check(got["outputs"] == (), "T01 显式空列表取消 outputs，不回退默认")
        check(got["prerequisites"] == (), "T01 显式空列表取消 prerequisites，不回退默认")
        check(got["limits"] == (), "T01 显式空列表取消 limits，不回退默认")

        write_config(root, '[agents.docking]\ncore = "worker_ro"\ntools = ["dock"]\ninputs = "pocket"\n')
        _reset()
        try:
            agents.capability("prepare", root)
        except agents.ConfigError as error:
            check("inputs" in str(error) and "字符串数组" in str(error), f"T01 非法类型报错：{error}")
        else:
            check(False, "T01 非法类型必须报错")

        write_config(root, '[agents.docking]\ncore = "worker_ro"\ntools = ["dock"]\ninputs = ["pocket", 3]\n')
        _reset()
        try:
            agents.capability("prepare", root)
        except agents.ConfigError as error:
            check("inputs" in str(error), f"T01 非法元素报错：{error}")
        else:
            check(False, "T01 非法元素必须报错")

        write_config(root, '[agents.docking]\ncore = "worker_ro"\ntools = ["dock"]\nprerequisites = ["pocket"]\n')
        _reset()
        check(
            agents.capability("docking", root)["prerequisites"] == ("pocket",),
            "T01 只写 prerequisites 时其余字段仍继承",
        )
        check(
            agents.capability("docking", root)["inputs"] == ("prepared_receptor", "prepared_ligand_set"),
            "T01 只写 prerequisites 时 inputs 仍继承默认",
        )
        _reset()


def t02_defaults_and_overrides() -> None:
    """默认与覆盖：包默认 → 项目 → 用户，整段覆盖，缓存重载。"""
    with tempfile.TemporaryDirectory(dir=WORK) as raw:
        root = Path(raw) / "proj"
        home = Path(raw) / "home"
        (home / ".vsagent").mkdir(parents=True)
        root.mkdir()
        original_home = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        _reset()
        try:
            check(
                agents.capability("docking")["inputs"] == ("prepared_receptor", "prepared_ligand_set"),
                "T02 包默认 Docking 需要准备好的受体与配体集",
            )
            write_config(root, '[agents.docking]\ncore = "worker_ro"\ntools = ["dock"]\ninputs = []\n')
            _reset()
            check(agents.capability("docking", root)["inputs"] == (), "T02 项目覆盖取消 inputs")
            check(
                agents.capability("docking", root)["outputs"] == ("docking_result",),
                "T02 项目覆盖未写的字段仍继承默认",
            )
            (home / ".vsagent" / "agents.toml").write_text(
                '[agents.docking]\ncore = "worker_ro"\ntools = ["dock"]\n'
                'inputs = ["prepared_receptor"]\nprerequisites = []\n',
                encoding="utf-8",
            )
            _reset()
            check(
                agents.capability("docking", root)["inputs"] == ("prepared_receptor",),
                "T02 用户覆盖压过项目覆盖",
            )
            check(agents.capability("docking", root)["prerequisites"] == (), "T02 用户覆盖显式空 prerequisites")
            check(
                agents.capability("docking", root)["limits"] == ("prepared_inputs_required",),
                "T02 用户覆盖未写 limits 仍继承",
            )
            # 缓存重载：同 root 改文件后 reset 生效（用户层在，仍以用户整段为准）
            write_config(root, '[agents.docking]\ncore = "worker_ro"\ntools = ["dock"]\nlimits = []\n')
            _reset()
            check(
                agents.capability("docking", root)["limits"] == ("prepared_inputs_required",),
                "T02 用户整段覆盖项目段（未写 limits 继承默认）",
            )
            (home / ".vsagent" / "agents.toml").unlink()
            _reset()
            check(agents.capability("docking", root)["limits"] == (), "T02 缓存重载后读到新值")
        finally:
            os.environ["HOME"] = original_home or ""
            _reset()


def t03_templates() -> None:
    """模板：Prepare 无默认必交、无固定确认点；outputs_for 交集与报错。"""
    prepare = templates.template_for("prepare")
    check(prepare.required_outputs == (), "T03 Prepare 模板 required_outputs 置空")
    check(prepare.approval_points == (), "T03 Prepare 模板 approval_points 置空")
    check(
        templates.supported_outputs_for("prepare") == ("PreparedReceptor", "PreparedLigandSet"),
        "T03 Prepare 仍支持两种正式交付",
    )
    check(templates.outputs_for("prepare") == (), "T03 Prepare 无声明时不默认交任何正式对象")
    check(
        templates.outputs_for("prepare", declared=("PreparedLigandSet",)) == ("PreparedLigandSet",),
        "T03 只声明配体集时只交配体集",
    )
    check(
        templates.outputs_for("prepare", declared=("PreparedReceptor", "PreparedLigandSet"))
        == ("PreparedReceptor", "PreparedLigandSet"),
        "T03 两种都声明时按支持顺序交全",
    )
    try:
        templates.outputs_for("prepare", declared=("Nope",))
    except ValueError as error:
        check("不支持的交付物" in str(error), f"T03 未知交付报错：{error}")
    else:
        check(False, "T03 未知交付必须报错")
    check(templates.outputs_for("docking") == ("DockingRun",), "T03 其他角色默认交付不变")
    check(
        templates.outputs_for("mechanism", [{"agent": "mechanism", "inputs": ["docking_result"]}])
        == ("InteractionKnowledge",),
        "T03 机制默认仍按输入依赖追加 InteractionKnowledge",
    )
    check(templates.outputs_for("research") == (), "T03 调研默认不强制文档")
    check(templates.outputs_for("pocket") == (), "T03 Pocket 默认不强制 Atlas")


def t04_catalog() -> None:
    """目录：Prepare 产品原文、旧范围表移除、提供者映射保留。"""
    check(catalog.TITLES["prepare"] == "分子与科研输入制备", "T04 Prepare 名称同步")
    check(
        catalog.NOTES["prepare"].startswith("根据科研任务和下游计算要求处理分子、结构与数据"),
        "T04 Prepare 说明同步",
    )
    check(len(catalog.DUTIES["prepare"]) == 6, "T04 Prepare 职责六项")
    check(
        catalog.WHEN["prepare"].startswith("用户需要处理已有分子、结构或数据文件"),
        "T04 Prepare 路由说明同步",
    )
    for retired in ("PREPARE_SCOPES", "PREPARE_DEFAULT_SCOPE", "PREPARE_SCOPE_INPUTS", "PREPARE_SCOPE_PRODUCES"):
        check(not hasattr(catalog, retired), f"T04 旧范围常量已移除：{retired}")
    for retired in ("PREPARE_SCOPE_OUTPUTS", "PREPARE_APPROVAL"):
        check(not hasattr(templates, retired), f"T04 旧模板范围/确认点已移除：{retired}")
    check(
        catalog.INPUT_PRODUCERS["prepared_receptor"] == ("prepare",)
        and catalog.INPUT_PRODUCERS["prepared_ligand_set"] == ("prepare",),
        "T04 正式提供者映射保留",
    )
    check(
        catalog.ROLE_CAPABILITIES["prepare"]["prerequisites"] == ()
        and catalog.ROLE_CAPABILITIES["prepare"]["inputs"] == (),
        "T04 Prepare 能力表无固定前置与固定输入",
    )
    check(catalog.validate() == [], "T04 角色目录自检通过")
    check(profiles.validate() == [], "T04 说明书自检通过")


def t05_dependency() -> None:
    """依赖判定：Prepare 无固定 Pocket 前置；Docking 按实际输入。"""
    ledger = SessionLedger(session_id="pr04a", snapshot_path=WORK / "ledger.json")
    check(dependency.role_gaps("prepare", ledger=ledger) == (), "T05 Prepare 无固定前置（缺 Pocket 不算缺）")
    check(
        dependency.role_gaps("prepare", ledger=ledger, declared=("prepared_receptor",))[0].key
        == "prepared_receptor",
        "T05 Prepare 只在显式声明时才检查该输入",
    )
    gaps = dependency.role_gaps("docking", ledger=ledger)
    check(
        tuple(g.key for g in gaps) == ("prepared_receptor", "prepared_ligand_set"),
        "T05 Docking 缺两个准备好的输入时都列出",
    )
    check(
        dependency.missing_dependencies(
            "docking",
            input_refs={"prepared_receptor": "receptor#1", "prepared_ligand_set": "ligandset#2"},
        )
        == (),
        "T05 输入齐全时不再缺依赖",
    )
    check(dependency.missing_dependencies("pocket") == (), "T05 Pocket 无必需输入")


def t06_dispatch() -> None:
    """计划执行入口：dispatcher 判定。"""
    parent = Session(id="ses_pr04a_parent", depth=0, agent_role="principal")
    host = Host()
    dispatcher = AgentDispatcher(host)
    result = dispatcher.dispatch(
        parent,
        AgentTask(task_id="t-prepare", role="prepare", objective="prepare the ligand set"),
        run=False,
    )
    check(result.created and len(host.children) == 1, "T06 Prepare 无 Pocket 也能派发")
    check(result.session.agent_role == "prepare", "T06 派发到 prepare 角色")
    blocked: DispatcherBlocked | None = None
    try:
        dispatcher.dispatch(parent, AgentTask(task_id="t-docking", role="docking", objective="dock"), run=False)
    except DispatcherBlocked as error:
        blocked = error
    check(blocked is not None, "T06 Docking 缺准备好的输入时被拦下")
    check(blocked is not None and "prepared_receptor" in str(blocked), "T06 阻塞消息点出真正缺少的键")
    # 登记表：为用户给定的准备就绪输入合成有效条目，验证「满足即不再缺」
    ledger = SessionLedger(session_id="pr04a_dispatch", snapshot_path=WORK / "dispatch.json")
    entry = ledger.add(
        "artifact",
        summary="合成已准备输入（仅测试元数据）",
        meta={"input_key": "prepared_receptor"},
        link_current_receptor=False,
    )
    host.ledger = ledger
    handle = str(entry.handle)
    check(ledger.get(handle) is not None, "T06 合成登记表有一条可用条目")
    ok = dispatcher.dispatch(
        parent,
        AgentTask(
            task_id="t-docking-ok",
            role="docking",
            objective="dock",
            input_refs={"prepared_receptor": handle, "prepared_ligand_set": handle},
        ),
        run=False,
    )
    check(ok.created, "T06 输入齐全后 Docking 可派发")
    prompt = host.calls[-1].get("task", "")
    check("PreparedReceptor" not in prompt, "T06 任务书不替 Prepare 强加固定交付")


def t07_light_delegation() -> None:
    """直接委派入口：_light_delegation 判定与计划执行一致。"""
    parent = Session(id="ses_pr04a_light_parent", depth=0, agent_role="principal")

    class LightHost(Host):
        """最小 host：直接委派要起一场 campaign；这里只记录子会话，不起真模型。"""

        def campaign_running(self, _pid: str) -> bool:
            return False

        def start_campaign(self, session: Session, campaign: Any, **_kwargs: Any) -> bool:
            # 不跑模型：只按 Coordinator.run 的调用方参数建一条子会话，记下派发。
            close = getattr(campaign, "close", None)
            if callable(close):
                close()
            self._campaign_started = True
            return True

        async def wait_campaign(self, _pid: str) -> tuple[Any, str, bool]:
            return None, "", False

        def is_running(self, _sid: str) -> bool:
            return False

    light_host = LightHost()
    light_ledger = SessionLedger(session_id="pr04a_light", snapshot_path=WORK / "light.json")
    light_ledger.add(
        "artifact",
        summary="合成已准备输入（仅测试元数据）",
        meta={"input_key": "prepared_receptor"},
        link_current_receptor=False,
    )
    light_ledger.add(
        "artifact",
        summary="合成已准备配体集（仅测试元数据）",
        meta={"input_key": "prepared_ligand_set"},
        link_current_receptor=False,
    )
    handles = [str(row.handle) for row in light_ledger.entries()]
    check(len(handles) == 2, "T07 合成登记表有两条可用输入")

    async def _light() -> None:
        args = {
            "agent": "prepare",
            "task": "prepare the ligand set",
            "session": parent,
            "spawner": light_host,
            "ledger": light_ledger,
            "invocation": "inv-prepare",
        }
        result = await _light_delegation(args, parent, light_host, light_ledger)
        status = (result.meta or {}).get("status")
        check(
            status != "blocked" or "缺少的输入" not in result.output,
            f"T07 直接委派 Prepare 不再因缺 Pocket 被前置拦截（status={status}）",
        )
        args_dock = {
            "agent": "docking",
            "task": "dock",
            "session": parent,
            "spawner": light_host,
            "ledger": light_ledger,
            "invocation": "inv-docking",
        }
        blocked_result = await _light_delegation(args_dock, parent, light_host, light_ledger)
        check(
            blocked_result.failed and (blocked_result.meta or {}).get("status") == "blocked",
            "T07 直接委派 Docking 缺输入时按 blocked 返回",
        )
        check("prepared_receptor" in blocked_result.output, "T07 直接委派阻塞消息点出缺的键")
        args_dock_ok = dict(args_dock)
        args_dock_ok["invocation"] = "inv-docking-ok"
        args_dock_ok["inputs"] = [
            {"slot": "prepared_receptor", "ref": handles[0]},
            {"slot": "prepared_ligand_set", "ref": handles[1]},
        ]
        ok_result = await _light_delegation(args_dock_ok, parent, light_host, light_ledger)
        check(
            "缺少的输入" not in ok_result.output,
            f"T07 输入齐全后直接委派 Docking 不再被缺输入拦截：{ok_result.output[:120]}",
        )

    asyncio.run(_light())


def t08_exceptions() -> None:
    """异常路径：非法角色 / 未知交付 / 取消。"""
    parent = Session(id="ses_pr04a_bad_parent", depth=0, agent_role="principal")
    host = Host()
    dispatcher = AgentDispatcher(host)
    try:
        dispatcher.dispatch(parent, AgentTask(task_id="t-bad", role="not-a-role", objective="x"), run=False)
    except DispatcherError as error:
        check("没有这个角色" in str(error), f"T08 未知角色报错：{error}")
    else:
        check(False, "T08 未知角色必须报错")

    try:
        Delegation(
            role="prepare",
            objective="x",
            input_refs={},
            required_outputs=("UnknownDeliverable",),
        ).build(invocation_id="inv-bad", session_id="ses_bad")
    except ValueError as error:
        check("不支持的交付物" in str(error), f"T08 未知交付在 build 时报错：{error}")
    else:
        check(False, "T08 未知交付必须报错")

    cancelled = Session(id="ses_pr04a_cancel", depth=0, agent_role="principal", status="cancelled")
    try:
        dispatcher.dispatch(cancelled, AgentTask(task_id="t-cancel", role="prepare", objective="x"), run=False)
    except DispatcherError as error:
        check("已取消" in str(error), f"T08 取消的父会话不能再派发：{error}")
    else:
        check(False, "T08 取消的父会话必须拒绝派发")


def t09_capability_directory() -> None:
    """能力目录用新名称、配置值来自 agents.toml、交付来自模板支持清单。"""
    rows = profiles.capability_directory(ROOT, available=agents.all_core(ROOT).get("worker_ro", ()))
    prepare_row = next(row for row in rows if row.role == "prepare")
    check(prepare_row.title == "分子与科研输入制备", "T09 能力目录用新名称")
    check(prepare_row.inputs == (), "T09 能力目录输入来自配置")
    check(prepare_row.prerequisites == (), "T09 能力目录前置来自配置")
    check(prepare_row.deliverables == ("PreparedReceptor", "PreparedLigandSet"),
          "T09 能力目录交付来自模板支持清单")


def run() -> None:
    t01_four_fields()
    t02_defaults_and_overrides()
    t03_templates()
    t04_catalog()
    t05_dependency()
    t06_dispatch()
    t07_light_delegation()
    t08_exceptions()
    t09_capability_directory()


def main() -> int:
    try:
        run()
    except AssertionError as error:
        print(f"FAIL: {error}")
        return 1
    finally:
        _reset()
    print(f"通过 {len(CHECKS)} 项检查：")
    for item in CHECKS:
        print(f"  - {item}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
