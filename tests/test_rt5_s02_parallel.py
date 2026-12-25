"""RT5-S02 parallel contract tests: unified task environment and capabilities."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="rt5-s02-", dir=ROOT / ".probe"))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "fixtures" / "rt5_parallel"))

from rt5_contract_stubs import CONTRACT_VERSION  # noqa: E402
from vsagent.core.agent.execution import environment_context as ec  # noqa: E402
from vsagent.core.agent.execution.pocket_scope import scope_for  # noqa: E402
from vsagent.core.agent.execution.scientific_runtime import RuntimeState  # noqa: E402
from vsagent.core.agent.execution.spawn import task_preamble  # noqa: E402
from vsagent.core.agent.execution.workspace import workspace_for  # noqa: E402
from vsagent.core.models import Message, Part, PartType, Session  # noqa: E402

CHECKS: list[str] = []
FIXTURES = ROOT / "tests" / "fixtures" / "rt5_parallel"
OLD_PHRASE = "你与父会话共享工作目录、runs/ 与登记表，handle 可以直接引用。"
OLD_EN = ("shares the parent working directory", "runs/ and registry are shared")


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def fixture_json(rel: str) -> dict:
    return json.loads((FIXTURES / rel).read_text(encoding="utf-8"))


def inputs_fixture() -> list[dict]:
    return fixture_json("01_mixed_input/input_declaration.json")["inputs"]


def verified_state(**changes):
    base = dict(
        code="ok", interpreter="/opt/vsagent/runtime/bin/python",
        python_version="3.12.11", interpreter_ready=True, environment_ok=True,
        verification_status="PASS",
        verified_packages={"numpy": "1.26.4", "pandas": "2.2.3"},
        unavailable_packages={}, verified_executables=("bash",),
        capabilities={"backend": "bwrap", "directory": True, "network": True,
                      "process": True, "resources": False, "home_isolated": True,
                      "inputs_readable": True, "inputs_readonly": True},
        limits={"cpu": "unknown", "memory": "unknown", "pids": "unknown",
                "disk_quota": "unknown", "runtime_timeout_seconds": 600},
        checked_at=1766570000.0,
    )
    base.update(changes)
    return RuntimeState(**base)


def fake_workspace(entry_id: str = "task_subrole", topics: tuple[str, ...] = ()) -> SimpleNamespace:
    base = f"/tmp/rt5-synthetic/{entry_id}"
    return SimpleNamespace(
        root=f"{base}/root", work=f"{base}/work", outputs=f"{base}/outputs",
        inputs=f"{base}/inputs", tmp=f"{base}/tmp",
        references=f"{base}/references",
        reference_names=lambda: topics,
    )


def session_for(mode: str, role: str, entry_id: str) -> Session:
    workspace_mode = {"principal_session": "project", "task_subrole": "task",
                      "maintenance": "maintenance", "no_tools": "task"}[mode]
    depth = 0 if mode in ("principal_session", "maintenance") else 1
    return Session(
        id=f"ses_s02_{entry_id}", title=entry_id, depth=depth,
        parent_id="" if depth == 0 else "ses_s02_parent",
        agent_role=role, workspace_mode=workspace_mode,
        task_id=f"task_{entry_id}", task_attempt=1,
    )


def render_checks(text: str, locale: str, label: str) -> None:
    check(OLD_PHRASE not in text, f"{label}: 旧共享中文文案为零")
    for phrase in OLD_EN:
        check(phrase not in text, f"{label}: 旧共享英文文案为零 ({phrase})")
    check("{" not in text and "}" not in text, f"{label}: 无未替换变量/占位符")
    check("None" not in text and "null" not in text, f"{label}: 无空占位符")
    final = ec._FINAL_LINE_ZH if locale == "zh" else ec._FINAL_LINE_EN
    check(text.count(final) == 1, f"{label}: 环境块结束标记恰好一次")
    starts = ec._START_ZH if locale == "zh" else ec._START_EN
    check(text.count(starts[0]) == 1 or any(text.count(s) == 1 for s in starts),
          f"{label}: 环境块起始标记恰好一次")
    check("共享工作目录" not in text and "上级目录" not in text and "父会话工作目录" not in text,
          f"{label}: 不暗示可访问上级目录或父会话工作目录")


def test_c2_contract_and_capabilities() -> None:
    session = session_for("task_subrole", "pocket", "task_subrole")
    ws = fake_workspace("task_subrole", ("pocket_overview.md",))
    ctx = ec.build_task_environment_context(
        session, ws, inputs=inputs_fixture(), runtime_state=verified_state(),
        tools_available=True, sandbox_capabilities=SimpleNamespace(backend="bwrap", version="0.6.1"),
    )
    for key in ("work_directory", "output_directory", "available_inputs",
                "runtime_identity", "capabilities", "dynamic_lines_version"):
        check(key in ctx, f"C2 必填字段存在：{key}")
    check(ctx["contract_version"] == CONTRACT_VERSION == ec.CONTRACT_VERSION, "契约版本一致")
    check(ctx["work_directory"] == "/tmp/rt5-synthetic/task_subrole/work", "任务工作目录来自实际 workspace")
    check(ctx["output_directory"] == "/tmp/rt5-synthetic/task_subrole/outputs", "交付目录来自实际 workspace")
    caps = ctx["capabilities"]
    check(caps["interpreter"]["status"] == "verified", "解释器实测已验证")
    check(caps["verified_packages"] == {"numpy": "1.26.4", "pandas": "2.2.3"}, "只列实测通过库")
    check(caps["isolation_backend"]["status"] == "verified" and caps["isolation_backend"]["directory"] is True,
          "隔离后端按实测结果表达")
    check(caps["isolation_backend"]["resources"] is False, "资源限制未验证时不为 true")
    check(caps["resource_limits"]["cpu"] == "unknown", "CPU 限制未验证为 unknown")
    check(caps["verified_at"].endswith("Z"), "verified_at 为 UTC ISO 字符串")
    check("attempt" in ctx["runtime_identity"] and ctx["runtime_identity"]["workspace_mode"] == "task",
          "运行身份含模式与尝试标识")
    check(str(session.id) not in json.dumps(ctx, ensure_ascii=False), "运行身份标识脱敏")
    check(all(k in ctx["runtime_identity"] for k in ("user", "home", "workspace_mode", "sandbox_backend")),
          "runtime_identity 必填键齐全")

    report = {
        "interpreter": {"status": "verified", "path": "/opt/vsagent/runtime/bin/python",
                        "version": "3.12.11", "reason": ""},
        "verified_packages": {"numpy": "1.26.4"},
        "unprobed_packages": ["matplotlib"],
        "probe_failed_packages": [{"name": "scipy", "reason": "probe timeout"}],
        "unavailable_packages": {"rdkit": "ModuleNotFoundError"},
        "isolation_backend": {"status": "verified", "backend": "bwrap", "version": "0.6.1",
                              "directory": True, "network": True, "process": True, "resources": False},
        "resource_limits": {"cpu": "unknown", "memory": "unknown", "pids": "unknown",
                            "disk_quota": "unknown", "runtime_timeout_seconds": 600},
    }
    ctx2 = ec.build_task_environment_context(session, ws, inputs=[], probe_report=report)
    caps2 = ctx2["capabilities"]
    check(caps2["verified_packages"] == {"numpy": "1.26.4"}, "显式报告只验证 numpy")
    check(caps2["unprobed_packages"] == ["matplotlib"], "未探测库单独列出")
    check(caps2["probe_failed_packages"][0]["name"] == "scipy", "探测失败库单独列出")
    check("rdkit" in caps2["unavailable_packages"], "明确不可用库单独列出")
    text2 = ec.render_task_environment_context(ctx2)
    for marker in ("已验证库：numpy 1.26.4", "未探测库：matplotlib", "探测失败库：scipy",
                   "不可用库：rdkit", "资源限制未验证"):
        check(marker in text2, f"渲染区分能力状态：{marker}")

    manifest = SimpleNamespace(packages=(
        SimpleNamespace(name="numpy", version="1.26.4"),
        SimpleNamespace(name="rdkit", version="2026.9.3"),
    ))
    partial = verified_state(verified_packages={"numpy": "1.26.4"},
                             unavailable_packages={"rdkit": "ModuleNotFoundError"},
                             manifest=manifest)
    ctx3 = ec.build_task_environment_context(session, ws, inputs=[], runtime_state=partial)
    text3 = ec.render_task_environment_context(ctx3)
    check("rdkit 2026.9.3" not in text3 and "已验证库：numpy 1.26.4" in text3,
          "安装声明版本不被冒充为功能验证")
    check("rdkit" in ctx3["capabilities"]["unavailable_packages"], "导入失败的库进入不可用集合")

    failed = verified_state(code="runtime_missing", interpreter="", interpreter_ready=False,
                            environment_ok=False, verified_packages={},
                            capabilities={"backend": "bwrap", "directory": True, "network": True,
                                          "process": True, "resources": False},
                            reason="受控解释器缺失")
    ctx4 = ec.build_task_environment_context(session, ws, inputs=[], runtime_state=failed)
    text4 = ec.render_task_environment_context(ctx4)
    check(ctx4["dynamic_lines_version"] != ctx["dynamic_lines_version"], "能力变化改变动态版本")
    check("numpy 1.26.4" not in text4 and "Python 不可用" in text4, "故障后无过期已验证能力")


def test_inputs_projection_and_unauthorized_hidden() -> None:
    session = session_for("task_subrole", "pocket", "task_subrole")
    ws = fake_workspace("task_subrole", ("pocket_overview.md",))
    raw = inputs_fixture()
    extra = dict(raw[0], path="/host/private/secret.txt", host_path="/home/ubuntu/.vsagent/structures")
    abnormal = [
        {"ref": "artifact#9", "kind": "report_dir", "purpose": "changed", "access": "read_only",
         "members": ["report.md", "appendix.csv"],
         "entrypoint": "report.md", "version": "v2", "readonly": True,
         "state": "changed", "reason": "成员 appendix.csv 缺失", "impact": "依赖附表的工作受阻"},
        {"ref": "artifact#10", "kind": "file", "purpose": "denied", "access": "read_only",
         "members": [], "entrypoint": "", "version": "v1", "readonly": False,
         "state": "denied", "reason": "未授权读取", "impact": "不可用"},
        {"ref": "", "kind": "file", "state": "ready"},
    ]
    provider = ec.StaticInputProvider([extra, *raw[1:], *abnormal])
    ctx = ec.build_task_environment_context(session, ws, input_provider=provider,
                                            runtime_state=verified_state())
    refs = [row["ref"] for row in ctx["available_inputs"]]
    check(refs == sorted(refs), "输入按稳定引用排序")
    check("artifact#1" in refs and "artifact#2" in refs and "artifact#9" in refs,
          "可用与异常输入都保留为对象级条目")
    check("artifact#10" in refs, "拒绝对象仍以对象级异常表达")
    check(all(ref for ref in refs), "空占位符输入被丢弃")
    payload = json.dumps(ctx, ensure_ascii=False)
    check("/host/private" not in payload and "/home/ubuntu" not in payload,
          "结构化上下文不保留输入宿主路径字段")
    check("unlisted_sibling.txt" not in payload and "unlisted_notes.txt" not in payload,
          "未授权对象不进入提示")
    report_dir = next(row for row in ctx["available_inputs"] if row["ref"] == "artifact#2")
    check(report_dir["entrypoint"] == "report.md" and report_dir["members"] == ["appendix.csv", "report.md"],
          "报告目录只列已声明成员与入口")
    changed = next(row for row in ctx["available_inputs"] if row["ref"] == "artifact#9")
    check(changed["state"] == "changed" and "appendix.csv" in changed["reason"],
          "异常对象保留对象级状态与原因")
    text = ec.render_task_environment_context(ctx)
    check("artifact#2（report_dir，只读，入口 report.md，成员 appendix.csv、report.md）" in text,
          "目录报告渲染指向声明入口")
    check("artifact#9（report_dir，只读，状态 changed）" in text and "原因：成员 appendix.csv 缺失" in text and "影响：依赖附表的工作受阻" in text,
          "异常输入在渲染中明确说明")
    check("unlisted_notes.txt" not in text and "/host/private" not in text,
          "渲染隐藏未授权成员与宿主路径")
    check("artifact#10（file，只读，已拒绝）" in text and "原因：未授权读取" in text and "成员" not in text.split("artifact#10")[1].split("；")[0],
          "拒绝对象不泄露成员细节")


def test_role_modes_zh_en_and_exactly_once() -> None:
    matrix = fixture_json("07_role_modes/role_mode_matrix.json")
    inputs = inputs_fixture()[:2]
    for entry in matrix["entries"]:
        mode = entry["mode"]
        locale = entry["locale"]
        session = session_for(mode, entry["role"], entry["id"])
        topics = ("pocket_overview.md",) if mode == "task_subrole" else ()
        expected_work = entry["expected_visibility"]["synthetic_work_directory"]
        expected_out = entry["expected_visibility"]["synthetic_output_directory"]
        base_path = expected_work.rsplit("/", 1)[0]
        ws = SimpleNamespace(
            root=f"{base_path}/root", work=expected_work, outputs=expected_out,
            inputs=f"{base_path}/inputs", tmp=f"{base_path}/tmp",
            references=f"{base_path}/references",
            reference_names=(lambda topics=topics: topics),
        )
        if mode == "no_tools":
            ctx = ec.build_task_environment_context(
                session, ws, inputs=inputs, runtime_state=None,
                tools_available=False, locale=locale,
            )
        else:
            ctx = ec.build_task_environment_context(
                session, ws, inputs=inputs, runtime_state=verified_state(), locale=locale,
            )
        text = ec.render_task_environment_context(ctx, locale=locale)
        render_checks(text, locale, entry["id"])
        if mode == "task_subrole":
            check("你正在独立的任务工作空间中执行当前委派。" in text if locale == "zh"
                  else "isolated task workspace" in text, f"{entry['id']}: 独立任务工作区说明")
            check(entry["expected_visibility"]["synthetic_work_directory"] in text,
                  f"{entry['id']}: 工作目录为实际 workspace")
            check(entry["expected_visibility"]["synthetic_output_directory"] in text,
                  f"{entry['id']}: 交付目录为实际 outputs")
        elif mode == "principal_session":
            check("当前为主会话。" in text if locale == "zh" else "You are in the main session." in text,
                  f"{entry['id']}: 主会话说明")
            check(entry["expected_visibility"]["synthetic_work_directory"] in text,
                  f"{entry['id']}: 主会话真实范围")
        elif mode == "maintenance":
            check("当前为维护模式，工作范围以本次授权为准。" in text if locale == "zh"
                  else "Maintenance mode is active" in text, f"{entry['id']}: 维护模式说明")
            check("独立的任务工作空间" not in text, f"{entry['id']}: 维护模式不宣称独立任务工作区")
            check("资源限制未验证" in text or "resource limits unverified" in text,
                  f"{entry['id']}: 资源限制未验证时不声明已启用")
        else:
            check("当前角色未启用工具" in text if locale == "zh" else "Tools are disabled" in text,
                  f"{entry['id']}: 无工具角色说明")
            check(entry["expected_visibility"]["synthetic_work_directory"] not in text,
                  f"{entry['id']}: 无工具角色不展示可访问路径")
            check("仅作为对话上下文引用" in text or "conversation context only" in text,
                  f"{entry['id']}: 输入仅作为上下文引用")
        check("Pocket" not in text and "pocket_tool" not in text,
              f"{entry['id']}: 非 Pocket 专属说明不泄漏")
        check(entry["expected_context_fields"] == [
            "work_directory", "output_directory", "available_inputs",
            "runtime_identity", "capabilities", "dynamic_lines_version",
        ], f"{entry['id']}: 夹具字段契约未改")
        for key in entry["expected_context_fields"]:
            check(key in ctx, f"{entry['id']}: 上下文含 {key}")
        old = [s for s in entry["must_not_contain"] if s in text]
        check(not old, f"{entry['id']}: 不含夹具禁止旧文案 {old}")


def test_dynamic_replacement_version_and_revocation() -> None:
    session = session_for("task_subrole", "pocket", "task_subrole")
    ws = fake_workspace("task_subrole", ("pocket_overview.md",))
    first = inputs_fixture()[:1]
    second = inputs_fixture()[:2]
    ctx_a = ec.build_task_environment_context(session, ws, inputs=first, runtime_state=verified_state())
    ctx_b = ec.build_task_environment_context(session, ws, inputs=second, runtime_state=verified_state())
    check(ctx_a["dynamic_lines_version"] != ctx_b["dynamic_lines_version"], "新增输入改变动态版本")
    block_a = ec.render_task_environment_context(ctx_a)
    block_b = ec.render_task_environment_context(ctx_b)
    combined = ec.replace_environment_block(block_a + "\n\n用户任务说明", block_b)
    render_checks(combined, "zh", "动态替换")
    check("artifact#2" in combined and combined.count(block_b) == 1, "新增输入替换动态段而不是追加旧段")
    check(ec.strip_environment_blocks(combined).strip() == "用户任务说明", "旧环境段已被移除")

    revoked = [dict(first[0], state="denied", reason="已撤权", impact="依赖该输入的工作受阻")]
    ctx_revoked = ec.build_task_environment_context(session, ws, inputs=revoked, runtime_state=verified_state())
    check(ctx_revoked["dynamic_lines_version"] != ctx_a["dynamic_lines_version"], "撤权改变动态版本")
    block_revoked = ec.render_task_environment_context(ctx_revoked)
    check("已拒绝" in block_revoked and "已撤权" in block_revoked, "撤权后不再显示过期可用状态")
    replaced = ec.replace_environment_block(combined, block_revoked)
    render_checks(replaced, "zh", "撤权替换")
    check("artifact#2" not in replaced, "撤权后旧输入从动态段消失")

    retry = session_for("task_subrole", "pocket", "task_subrole")
    retry.task_attempt = 2
    ctx_retry = ec.build_task_environment_context(retry, ws, inputs=first, runtime_state=verified_state())
    check(ctx_retry["dynamic_lines_version"] != ctx_a["dynamic_lines_version"], "重试尝试变化改变动态版本")
    check(ctx_retry["runtime_identity"]["attempt"] == 2, "重试身份记录新尝试")

    # recovery replaces stale block with exactly one current block
    restored = ec.replace_environment_block(replaced, block_b)
    restored = ec.replace_environment_block(restored, block_b)
    render_checks(restored, "zh", "恢复幂等")
    check(sum(1 for line in restored.splitlines() if line.strip() in ec._START_ZH) == 1,
          "恢复后环境块恰好出现一次")
    check(restored.count(block_b) == 1, "重复替换不产生多份环境块")

    # change capability snapshot -> version changes and old capability gone
    ctx_cap = ec.build_task_environment_context(
        session, ws, inputs=first, probe_report={
            "verified_packages": {}, "unprobed_packages": ["numpy"],
            "interpreter": {"status": "unprobed", "path": "", "version": "", "reason": "未探测"},
        })
    check(ctx_cap["dynamic_lines_version"] != ctx_a["dynamic_lines_version"], "能力状态变化改变版本")
    text_cap = ec.render_task_environment_context(ctx_cap)
    check("numpy 1.26.4" not in text_cap and "未探测库：numpy" in text_cap,
          "能力刷新后不保留过期已验证版本")


def test_access_capabilities_are_three_separate_abilities() -> None:
    session = session_for("task_subrole", "pocket", "task_subrole")
    ws = fake_workspace("task_subrole")
    ctx = ec.build_task_environment_context(session, ws, inputs=inputs_fixture(),
                                            runtime_state=verified_state())
    access = ctx["access_capabilities"]
    check(set(access) == {"reference_resolution", "file_read", "shared_state_write"},
          "引用解析/文件读取/共享状态修改三项分离")
    check(access["shared_state_write"]["status"] == "unavailable",
          "未授权时共享状态修改明确不可用")
    text = ec.render_task_environment_context(ctx)
    check("引用解析=" in text and "文件读取=" in text and "共享状态修改=不可用" in text,
          "渲染区分三项能力")
    check("未授予共享状态修改能力" in text, "明确说明未授予共享状态能力")
    explicit = {
        "reference_resolution": {"status": "verified", "reason": "本次引用可解析"},
        "file_read": {"status": "probe_failed", "reason": "读取探测失败"},
        "shared_state_write": {"status": "unavailable", "reason": "未授予共享状态修改能力"},
    }
    ctx2 = ec.build_task_environment_context(session, ws, inputs=inputs_fixture(),
                                             runtime_state=verified_state(), access=explicit)
    text2 = ec.render_task_environment_context(ctx2)
    check("引用解析=已验证" in text2 and "文件读取=探测失败" in text2 and "共享状态修改=不可用" in text2,
          "三项能力按实际授权分别渲染")
    broken = verified_state(
        code="input_unreadable", environment_ok=False, verification_status="FAIL",
        capabilities={"backend": "bwrap", "directory": True, "network": True,
                      "process": True, "resources": False, "home_isolated": True,
                      "inputs_readable": True, "inputs_readonly": False},
        reason="只读输入在隔离环境内可写",
    )
    ctx3 = ec.build_task_environment_context(session, ws, inputs=inputs_fixture(),
                                             runtime_state=broken)
    text3 = ec.render_task_environment_context(ctx3)
    check(ctx3["capabilities"]["isolation_backend"]["status"] == "probe_failed",
          "只读性破坏时隔离后端标探测失败")
    check(ctx3["access_capabilities"]["file_read"]["status"] == "probe_failed"
          and "文件读取=已验证" not in text3, "只读性破坏时不宣称文件读取已验证")
    check("输入只读校验未通过" in text3 or "隔离探测未通过" in text3,
          "只读性破坏在渲染中明确表达")


def test_spawn_old_shared_wording_removed() -> None:
    parent = Session(id="ses_s02_parent", title="父会话", workspace_mode="project")
    notice = task_preamble(parent, 0, 0, 0)
    check(OLD_PHRASE not in notice and "共享工作目录" not in notice, "task_preamble 删除旧共享目录文案")
    check("runs/ 与登记表" not in notice, "task_preamble 不再声称共享 runs/ 与登记表")
    fresh = task_preamble(parent, 0, 0, 0, "当前引用：receptor#1")
    check("receptor#1" in fresh and "仅用于定位" in fresh, "fresh 引用说明只用于定位")
    check("文件能否读取、共享状态能否修改以本次任务授权为准" in fresh,
          "引用解析与读取/修改能力分开说明")
    check("工作目录" not in fresh and "交付目录" not in fresh, "task_preamble 不手写第二份工作目录说明")
    source = (ROOT / "vsagent/core/agent/execution/spawn.py").read_text(encoding="utf-8")
    check(OLD_PHRASE not in source, "spawn.py 源码中旧共享文案为零")
    check("共享工作目录" not in source, "spawn.py 源码中旧共享目录句式为零")


def test_real_workspace_access_matches_rendered_paths() -> None:
    """Real temp dirs + real PocketScope permission logic (no shared workspace state)."""
    from vsagent.core.agent.execution.pocket_scope import PocketScope

    root = WORK / "access_case"
    inputs_dir = root / "inputs"
    work = root / "work"
    outputs = root / "outputs"
    tmp = root / "tmp"
    references = root / "references"
    for folder in (inputs_dir, work, outputs, tmp, references):
        folder.mkdir(parents=True, exist_ok=True)
    input_file = inputs_dir / "input.txt"
    input_file.write_text("SYNTHETIC-RT5-S02\n", encoding="utf-8")
    session = Session(
        id="ses_s02_access", title="访问核对", depth=1, parent_id="ses_s02_parent",
        agent_role="pocket", workspace_mode="task", task_id="task_access", task_attempt=1,
    )
    ws = SimpleNamespace(
        root=root, inputs=inputs_dir, work=work, outputs=outputs, tmp=tmp,
        references=references, reference_names=lambda: (),
    )
    scope = PocketScope(
        workspace=root, writable=work, references=references,
        inputs=(input_file,), outputs=outputs, tmp=tmp, role="pocket",
    )
    check(scope.permitted("read", {"path": str(input_file)})[0], "实际读取入口允许读取输入")
    check(not scope.permitted("write", {"path": str(input_file)})[0], "原始输入实际只读")
    check(not scope.permitted("read", {"path": str(ROOT / "README.md")})[0],
          "未授权项目路径实际不可读")
    check(not scope.permitted("read", {"path": str(inputs_dir)})[0],
          "只有获准输入对象可读，未声明目录不整体放行")
    check(not scope.permitted("write", {"path": str(inputs_dir / "new.txt")})[0],
          "输入目录不可写")
    check(scope.permitted("write", {"path": str(work / "tmp.py")})[0], "工作目录可写")
    ctx = ec.build_task_environment_context(
        session, ws, inputs=[{
            "ref": "artifact#1", "kind": "file", "purpose": "input",
            "access": "read_only", "members": [], "entrypoint": "", "version": "v1",
            "readonly": True, "state": "ready", "reason": "", "impact": "",
        }], runtime_state=verified_state(),
    )
    text = ec.render_task_environment_context(ctx)
    check(ctx["work_directory"] == str(work) and ctx["output_directory"] == str(outputs),
          "渲染目录取自真实工作空间")
    check(ctx["work_directory"] in text and ctx["output_directory"] in text,
          "渲染路径与真实工作空间一致")
    render_checks(text, "zh", "真实访问场景")


def main() -> None:
    tests = [
        test_c2_contract_and_capabilities,
        test_inputs_projection_and_unauthorized_hidden,
        test_role_modes_zh_en_and_exactly_once,
        test_dynamic_replacement_version_and_revocation,
        test_access_capabilities_are_three_separate_abilities,
        test_spawn_old_shared_wording_removed,
        test_real_workspace_access_matches_rendered_paths,
    ]
    for test in tests:
        test()
        print("PASS", test.__name__)
    print(f"PASS {len(CHECKS)} checks")


if __name__ == "__main__":
    main()
