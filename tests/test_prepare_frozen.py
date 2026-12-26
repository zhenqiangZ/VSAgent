"""PR-06B 专用测试：冻结包独立运行验收（直接执行脚本）。

入口（项目约定）：
    .venv/bin/python tests/test_prepare_frozen.py \
        --exe /tmp/.../distpath/VSAgent/VSAgent \
        --rules-manifest .probe/prepare/pr-06b/evidence/source-rules.sha256

检查范围（T20）：
- 冻结包布局与两份规则资源（包内 `_internal` 与可执行文件旁边）、AGENTS.md、
  agents.toml、参考文件、受保护 write-probe.txt 排除及原件摘要；
- 项目外临时目录中的 CLI help、参数/输入错误、缺依赖与真实合成输入往返；
- `--compute-worker` 分流与既有 probe / prepare_ligands 作业；
- 取消路径与降级转换输出；
- 冻结界面（隔离 HOME、回环假模型服务）真实加载规则、角色配置与参考入口；
- 无源码树路径（strace 可选）与旧工具/旧提示副本残留。

测试不联网、不调用外部模型、不使用真实用户数据或正式登记表；回环假模型服务只
监听 127.0.0.1。若未显式给 --exe，默认使用 `dist/VSAgent/VSAgent`。
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tomllib
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTECTED_WRITE_PROBE = "31d9a539007b57bac4c6bdbb93cccc2aea305246e15197141a3804aa549d348c"
RETIRED_TOOLS = frozenset({
    "prepare_receptor",
    "prepare_ligands",
    "curate_ligands",
    "import_ligandset",
    "ingest_ligand_directory",
    "build_reference_set",
})

CSV_TEXT = (
    "id,name,smiles,pchembl_value,unit\n"
    "A,ethanol,CCO,7.0,u\n"
    "B,butane,CCCC,8.0,u\n"
    "C,ethanol_dup,CCO,6.5,u\n"
)
LIGAND_PDB = (
    "HETATM    1  C1  LIG A   1       0.000   0.000   0.000  1.00  0.00           C\n"
    "HETATM    2  C2  LIG A   1       1.500   0.000   0.000  1.00  0.00           C\n"
    "HETATM    3  O1  LIG A   1       2.000   1.200   0.000  1.00  0.00           O\n"
    "CONECT    1    2\n"
    "CONECT    2    3\n"
    "END\n"
)
RECEPTOR_PDB = (
    "ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00  0.00           N\n"
    "ATOM      2  CA  ALA A   1       1.458   0.000   0.000  1.00  0.00           C\n"
    "ATOM      3  C   ALA A   1       2.009   1.420   0.000  1.00  0.00           C\n"
    "ATOM      4  O   ALA A   1       1.251   2.390   0.000  1.00  0.00           O\n"
    "END\n"
)

PREPARE_STATE = """version = 2
theme = "textual-dark"
current_session_id = "ses_prepare_fixture"
last_model_id = "fake-model"
last_agent = "Build"
show_thinking = true
rail_width = 30
side_width = 30
sessions = [
    { id = "ses_prepare_fixture" },
]
"""

PREPARE_SESSION = """id = "ses_prepare_fixture"
title = "Prepare frozen fixture"
title_source = "default"
messages = []
created_at = 1798159819.0
updated_at = 1798159819.0
model_id = ""
agent_name = "Build"
effort = "low"
compact_upto = 0
summary = ""
summary_upto = 0
events = []
event_seq = 0
step_seq = 0
parent_id = ""
root_id = ""
depth = 0
origin = "user"
agent_role = "prepare"
task_id = ""
task_dependencies = []
parent_task_id = ""
logical_task_id = ""
task_attempt = 0
input_fingerprint = ""
returned_refs = []
report_ref = ""
required_outputs = []
execution_status = ""
task_status = ""
workspace_mode = "task"
campaign_id = ""
campaign_state = ""
campaign_revision = 0
seed_start = 0
seed_end = 0
status = "idle"
status_note = ""
last_exit_reason = ""
spawned_at = 0.0
authorizations = []
invocation_id = ""

[task_state]
goal = ""
constraints = []
done = []
todo = []
blockers = []
completed = []
hypotheses = []
repair_round = 0
repair_attempts = []
version = 0

[input_refs]

[input_specs]

[finish_declaration]

[pending_approval]

[resource_budget]
"""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def note(message: str) -> None:
    print(f"INFO {message}")


def json_line(stdout: str) -> dict:
    lines = [line for line in stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise AssertionError(f"stdout 应是一条 JSON：{stdout[:400]!r}")
    return json.loads(lines[0])


def clean_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """无 PYTHONPATH / LD_LIBRARY_PATH / VSA_* 的隔离环境。"""
    path_parts = ["/usr/local/bin", "/usr/bin", "/bin"]
    obabel = shutil.which("obabel")
    if obabel:
        path_parts.insert(0, str(Path(obabel).parent))
    env = {
        "PATH": os.pathsep.join(dict.fromkeys(path_parts)),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    if extra:
        env.update(extra)
    return env


def run_raw(
    argv: list[str],
    *,
    cwd: Path,
    home: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float = 150.0,
) -> subprocess.CompletedProcess[str]:
    cwd.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        argv,
        cwd=str(cwd),
        env=clean_env(home, extra_env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_cli(
    exe: Path,
    args: list[str],
    *,
    cwd: Path,
    home: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float = 150.0,
) -> subprocess.CompletedProcess[str]:
    return run_raw(
        [str(exe), "--prepare", *args],
        cwd=cwd,
        home=home,
        extra_env=extra_env,
        timeout=timeout,
    )


def write_inputs(directory: Path) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    csv = directory / "ligands.csv"
    ligand = directory / "ligand.pdb"
    receptor = directory / "receptor.pdb"
    csv.write_text(CSV_TEXT, encoding="utf-8")
    ligand.write_text(LIGAND_PDB, encoding="utf-8")
    receptor.write_text(RECEPTOR_PDB, encoding="utf-8")
    return {"csv": csv, "ligand": ligand, "receptor": receptor}


def expected_from_manifest(path: Path) -> tuple[dict[str, str], str | None]:
    rules: dict[str, str] = {}
    agents_toml: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, rel = line.split(maxsplit=1)
        if rel == "dist/AGENTS.md":
            rules["AGENTS.md"] = digest
        elif rel.startswith("dist/rules/"):
            if rel.endswith("write-probe.txt"):
                continue
            rules[rel[len("dist/"):]] = digest
        elif rel == "vsagent/core/agent/roles/agents.toml":
            agents_toml = digest
    return rules, agents_toml


def expected_from_root(root: Path) -> tuple[dict[str, str], str | None]:
    rules = {"AGENTS.md": sha256_file(root / "AGENTS.md")}
    for path in sorted((root / "rules").rglob("*")):
        if not path.is_file() or path.name == "write-probe.txt":
            continue
        rules[path.relative_to(root).as_posix()] = sha256_file(path)
    toml_path = ROOT / "vsagent" / "core" / "agent" / "roles" / "agents.toml"
    return rules, sha256_file(toml_path) if toml_path.is_file() else None


def rule_tree(root: Path) -> dict[str, str]:
    tree = {"AGENTS.md": sha256_file(root / "AGENTS.md")}
    for path in sorted((root / "rules").rglob("*")):
        if path.is_file():
            tree[path.relative_to(root).as_posix()] = sha256_file(path)
    return tree


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip()


def t01_package_resources(exe: Path, expected: dict[str, str], expected_toml: str | None) -> None:
    dist = exe.parent
    inner = dist / "_internal"
    assert exe.is_file() and os.access(exe, os.X_OK), f"可执行文件不可用：{exe}"
    assert (dist / "AGENTS.md").is_file() and (inner / "AGENTS.md").is_file()
    side_rules, inner_rules = rule_tree(dist), rule_tree(inner)
    assert side_rules == inner_rules, "两份规则资源内容不一致"
    assert side_rules == expected, (
        f"规则与 05B 快照不一致：缺 {sorted(set(expected) - set(side_rules))[:5]}，"
        f"多 {sorted(set(side_rules) - set(expected))[:5]}"
    )
    assert not any("write-probe" in key for key in side_rules), "受保护 write-probe.txt 进了规则资源"
    assert not list(dist.rglob("*write-probe*")), "包内存在 write-probe 文件"
    references = [key for key in side_rules if key.startswith("rules/references/")]
    assert references and "rules/references/preparation_methods.md" in references
    note(f"规则资源 side={len(side_rules)} inner={len(inner_rules)} references={len(references)}")
    # agents.toml 及角色配置
    agents_toml = inner / "vsagent" / "core" / "agent" / "roles" / "agents.toml"
    assert agents_toml.is_file(), "包内缺 agents.toml"
    if expected_toml:
        assert sha256_file(agents_toml) == expected_toml, "agents.toml 与 05B 快照不一致"
    data = tomllib.loads(agents_toml.read_text(encoding="utf-8"))
    assert data.get("core", {}).get("orchestrator") and data.get("core", {}).get("worker")
    assert "prepare" in data.get("agents", {})
    prepare = data["agents"]["prepare"]
    assert prepare.get("core") == "python_worker", prepare
    assert "register_product" in (prepare.get("tools") or []), prepare
    listed: set[str] = set()
    for names in data.get("core", {}).values():
        listed.update(names)
    for body in data.get("agents", {}).values():
        listed.update(body.get("tools") or [])
    assert not (RETIRED_TOOLS & listed), f"agents.toml 仍列旧工具：{RETIRED_TOOLS & listed}"
    # 无 .env 凭据文件
    assert not [p for p in dist.rglob("*") if p.name == ".env" or p.name.startswith(".env.")]
    # PYZ 模块清单：旧 domain 模块不在包内，制备模块在
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(exe))
    assert "PYZ.pyz" in archive.toc, "冻结可执行文件缺 PYZ"
    modules = set(archive.open_embedded_archive("PYZ.pyz").toc)
    for old in (
        "vsagent.core.agent.domain.receptor",
        "vsagent.core.agent.domain.pocketcmp",
        "vsagent.core.agent.domain.survey",
    ):
        assert old not in modules, f"冻结包仍包含旧模块 {old}"
    for needed in (
        "vsagent.core.preparation.cli",
        "vsagent.core.preparation.receptor",
        "vsagent.core.preparation.reference",
        "vsagent.core.agent.roles.agents",
        "vsagent.core.agent.roles.prompt",
    ):
        assert needed in modules, f"冻结包缺模块 {needed}"
    note(f"pyz_modules={len(modules)}")
    # 包内规则与角色配置不含旧工具入口/旧确认参数
    for path in [dist / "AGENTS.md", agents_toml, *(dist / "rules").rglob("*.md")]:
        text = path.read_text(encoding="utf-8")
        for retired in RETIRED_TOOLS:
            assert retired not in text, f"{path.name} 含旧工具名 {retired}"
        assert "confirm=true" not in text, f"{path.name} 含旧确认参数"
    # 除规则目录与依赖自带文档外，不应出现旧提示副本
    extra_md = [
        p.relative_to(dist).as_posix()
        for p in dist.rglob("*.md")
        if not (
            p.name == "AGENTS.md"
            or p.relative_to(dist).as_posix().startswith("rules/")
            or p.relative_to(dist).as_posix().startswith("_internal/rules/")
            or p.relative_to(dist).as_posix().startswith("_internal/rdkit/")
        )
    ]
    assert not extra_md, f"出现预期外的 markdown 提示副本：{extra_md[:10]}"


def t02_cli_help_errors_and_dependency(exe: Path, work: Path) -> None:
    home = work / "home-cli"
    cwd = work / "cli"
    inputs = write_inputs(work / "inputs-cli")
    result = run_cli(exe, ["--help"], cwd=cwd, home=home)
    assert result.returncode == 0, (result.returncode, result.stderr[-500:])
    assert result.stdout.startswith("usage:") and result.stderr == ""
    for command in ("receptor", "ligand", "convert", "batch"):
        assert command in result.stdout, f"help 缺命令 {command}"
        sub = run_cli(exe, [command, "--help"], cwd=cwd, home=home)
        assert sub.returncode == 0 and "usage:" in sub.stdout and sub.stderr == "", (command, sub.stderr[-300:])
    bad = run_cli(exe, ["ligand", "read", str(inputs["csv"]), "--bogus"], cwd=cwd, home=home)
    assert bad.returncode == 2 and json_line(bad.stdout)["status"] == "usage", bad.stdout[:300]
    missing = run_cli(exe, ["ligand", "read", str(cwd / "missing.csv")], cwd=cwd, home=home)
    payload = json_line(missing.stdout)
    assert missing.returncode == 2 and payload["status"] == "input_error"
    assert payload.get("error") == "SourceNotFound" and missing.stderr.strip()
    # 缺依赖：显式指向不存在的 obabel，不得静默改用 PATH 或降级为成功
    for route in ("obabel", "auto"):
        outdir = work / f"cli-missing-{route}"
        outdir.mkdir(parents=True, exist_ok=True)
        blocked = run_cli(
            exe,
            [
                "convert",
                str(inputs["ligand"]),
                "--route",
                route,
                "--workdir",
                str(outdir),
                "--output",
                str(outdir / "out.pdbqt"),
            ],
            cwd=cwd,
            home=home,
            extra_env={"VSA_OBABEL_BIN": "/nonexistent/obabel"},
        )
        payload = json_line(blocked.stdout)
        assert blocked.returncode == 3, (route, blocked.returncode, blocked.stdout[:300])
        assert payload["status"] == "dependency_missing" and payload.get("error") == "DependencyError"
        assert not (outdir / "out.pdbqt").exists(), "缺依赖时仍写出了产物"
        assert blocked.stderr.strip(), "缺依赖诊断未写 stderr"
    note("help/usage/input_error/dependency_missing 均按退出码分流")


def t03_synthetic_roundtrip(exe: Path, work: Path) -> None:
    home = work / "home-roundtrip"
    cwd = work / "roundtrip"
    inputs = write_inputs(work / "inputs-roundtrip")
    hashes = {key: sha256_file(path) for key, path in inputs.items()}
    # 只读配体
    read = run_cli(exe, ["ligand", "read", str(inputs["csv"])], cwd=cwd, home=home)
    payload = json_line(read.stdout)
    assert read.returncode == 0 and read.stderr == ""
    assert payload["status"] == "ok" and payload["counts"]["raw"] == 3
    assert payload["counts"]["accepted"] == 3 and payload["provenance"]["raw_sha256"] == hashes["csv"]
    assert payload["records"][0]["smiles"] == "CCO"
    # 去重并写出
    deduped = cwd / "deduped.csv"
    dedupe = run_cli(
        exe,
        ["ligand", "dedupe", str(inputs["csv"]), "--output", str(deduped)],
        cwd=cwd,
        home=home,
    )
    payload = json_line(dedupe.stdout)
    assert dedupe.returncode == 0 and dedupe.stderr == ""
    assert payload["status"] == "ok" and payload["counts"]["flagged"] == 1
    assert len(payload["files"]) == 1
    record = payload["files"][0]
    assert Path(record["path"]).is_file() and record["sha256"] == sha256_file(deduped)
    text = deduped.read_text(encoding="utf-8")
    assert len(text.splitlines()) == 4 and "重复:" in text
    # 只读受体
    receptor = run_cli(exe, ["receptor", str(inputs["receptor"])], cwd=cwd, home=home)
    payload = json_line(receptor.stdout)
    assert receptor.returncode == 0 and receptor.stderr == ""
    assert payload["status"] == "ok" and payload["counts"]["atoms"] == 4 and payload["counts"]["residues"] == 1
    assert payload["provenance"]["raw_sha256"] == hashes["receptor"]
    # 真实转换往返（PDB -> mol2 -> Meeko PDBQT）；依赖内置 RDKit/Meeko 数据
    convdir = cwd / "convert"
    convdir.mkdir(parents=True, exist_ok=True)
    out = convdir / "out.pdbqt"
    convert = run_cli(
        exe,
        ["convert", str(inputs["ligand"]), "--workdir", str(convdir), "--output", str(out)],
        cwd=cwd,
        home=home,
        timeout=120,
    )
    payload = json_line(convert.stdout)
    assert convert.returncode == 0 and convert.stderr == "", (convert.returncode, convert.stderr[-500:])
    assert payload["status"] == "ok" and payload["quality"] == "normal" and payload["route"] == "meeko"
    assert out.is_file() and out.read_text(encoding="utf-8") == payload["pdbqt"]
    assert payload["files"][0]["sha256"] == sha256_file(out)
    pdbqt = payload["pdbqt"]
    assert "ROOT" in pdbqt and "TORSDOF" in pdbqt
    assert sum(1 for line in pdbqt.splitlines() if line.startswith(("ATOM", "HETATM"))) >= 3
    assert (convdir / "ligand.mol2").is_file()
    # 输入原件未改写
    for key, path in inputs.items():
        assert sha256_file(path) == hashes[key], f"输入原件被改写：{key}"
    note("ligand read/dedupe/receptor/convert 合成往返通过，原件摘要不变")


def t04_worker_dispatch(exe: Path, work: Path) -> None:
    home = work / "home-worker"
    cwd = work / "worker"
    # probe 作业：分流到 worker，不启动 UI
    probe_dir = cwd / "probe-job"
    probe_dir.mkdir(parents=True, exist_ok=True)
    (probe_dir / "job.json").write_text(
        json.dumps({"kind": "probe", "seed": 1, "items": [{"id": "p1"}]}), encoding="utf-8"
    )
    probe = run_raw(
        [str(exe), "--compute-worker", str(probe_dir / "job.json")],
        cwd=cwd,
        home=home,
        timeout=60,
    )
    assert probe.returncode == 0, (probe.returncode, probe.stderr[-500:])
    events = [json.loads(line) for line in probe.stdout.splitlines() if line.strip()]
    assert events[0]["event"] == "started" and events[0]["kind"] == "probe"
    assert any(item.get("event") == "unit" and item.get("status") == "ok" for item in events)
    finished = [item for item in events if item.get("event") == "finished"]
    assert finished and finished[0]["counts"]["prepared"] == 1
    assert (probe_dir / "records.jsonl").is_file() and (probe_dir / "progress.json").is_file()
    # 缺参数应落到 worker 用法错误而不是启动 UI
    noarg = run_raw([str(exe), "--compute-worker"], cwd=cwd, home=home, timeout=30)
    assert noarg.returncode == 1 and noarg.stdout == ""
    assert "用法：worker <job.json>" in noarg.stderr
    assert "Traceback" not in noarg.stderr and "Traceback" not in noarg.stdout
    # 既有 prepare_ligands 作业：真实调用内置 RDKit/Meeko 数据
    prep_dir = cwd / "prepare-job"
    prep_dir.mkdir(parents=True, exist_ok=True)
    (prep_dir / "job.json").write_text(
        json.dumps(
            {
                "kind": "prepare_ligands",
                "seed": 1,
                "items": [
                    {"id": "A", "smiles": "CCO", "heavy_atoms": 3},
                    {"id": "B", "smiles": "CCCC", "heavy_atoms": 4},
                ],
            }
        ),
        encoding="utf-8",
    )
    prep = run_raw(
        [str(exe), "--compute-worker", str(prep_dir / "job.json")],
        cwd=cwd,
        home=home,
        timeout=180,
    )
    assert prep.returncode == 0, (prep.returncode, prep.stderr[-800:])
    events = [json.loads(line) for line in prep.stdout.splitlines() if line.strip()]
    finished = [item for item in events if item.get("event") == "finished"]
    assert finished and finished[0]["counts"]["prepared"] == 2, events[-3:]
    for name in ("A", "B"):
        pdbqt = prep_dir / "ligands" / f"{name}.pdbqt"
        assert pdbqt.is_file() and pdbqt.stat().st_size > 0
        content = pdbqt.read_text(encoding="utf-8")
        assert "ROOT" in content and "TORSDOF" in content and "ATOM" in content
    note("worker probe / 缺参分流 / prepare_ligands 均通过")


def t05_cancel_and_degraded(exe: Path, work: Path) -> None:
    home = work / "home-cancel"
    cwd = work / "cancel"
    inputs = write_inputs(work / "inputs-cancel")
    source = cwd / "source"
    source.mkdir(parents=True, exist_ok=True)
    for name in ("a.pdb", "b.pdb"):
        (source / name).write_text(LIGAND_PDB, encoding="utf-8")
    source_hashes = {p.name: sha256_file(p) for p in sorted(source.iterdir())}
    workdir = cwd / "batch-work"
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "cancel").write_text("cancel\n", encoding="utf-8")
    output = cwd / "batch-out"
    secret = "pr06b-token-should-not-leak"
    cancelled = run_cli(
        exe,
        [
            "batch",
            "ingest",
            str(source),
            "--workdir",
            str(workdir),
            "--output",
            str(output),
            "--authorization",
            secret,
        ],
        cwd=cwd,
        home=home,
        timeout=90,
    )
    assert cancelled.returncode == 1, (cancelled.returncode, cancelled.stdout[:500], cancelled.stderr[-300:])
    payload = json_line(cancelled.stdout)
    assert payload["status"] == "partial" and payload["process_code"] == 6
    events = payload.get("events") or []
    assert any(item.get("event") == "cancelled" for item in events), events[-2:]
    assert payload.get("state", {}).get("status") == "cancelled"
    assert payload["state"]["authorization"] == "[redacted]"
    assert secret not in cancelled.stdout and secret not in cancelled.stderr
    out_files = [p for p in output.rglob("*") if p.is_file()] if output.exists() else []
    assert not out_files, f"取消后留下成品：{out_files}"
    assert (workdir / "attempt.json").is_file()
    for name, digest in source_hashes.items():
        assert sha256_file(source / name) == digest
    if (workdir / "progress.json").is_dir():
        note("取消路径既有异常：progress.json 被写成目录（progress.json/progress.json），交 02A/02C")
    # 降级路线：显式 obabel 直转产物标 degraded，CLI 为 partial 而非 ok
    degrade_dir = cwd / "degraded"
    degrade_dir.mkdir(parents=True, exist_ok=True)
    out = degrade_dir / "out.pdbqt"
    degraded = run_cli(
        exe,
        [
            "convert",
            str(inputs["ligand"]),
            "--route",
            "obabel",
            "--workdir",
            str(degrade_dir),
            "--output",
            str(out),
        ],
        cwd=cwd,
        home=home,
        timeout=90,
    )
    payload = json_line(degraded.stdout)
    assert degraded.returncode == 1 and payload["status"] == "partial"
    assert payload["quality"] == "degraded" and payload["route"] == "obabel"
    assert payload["warnings"] and out.is_file()
    assert payload["files"][0]["sha256"] == sha256_file(out)
    assert sha256_file(inputs["ligand"]) == sha256_file(work / "inputs-cancel" / "ligand.pdb")
    note("取消路径与显式降级转换通过")


# ----------------------------------------------------------------------
# 冻结界面（pty + 回环假模型）：真实加载规则、角色与参考入口
# ----------------------------------------------------------------------
def _fake_model_module():
    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    import fake_model_server

    return fake_model_server


def seed_prepare_home(home: Path) -> None:
    vs = home / ".vsagent"
    (vs / "sessions").mkdir(parents=True, exist_ok=True)
    (vs / "state.toml").write_text(PREPARE_STATE, encoding="utf-8")
    (vs / "sessions" / "ses_prepare_fixture.toml").write_text(PREPARE_SESSION, encoding="utf-8")


def ui_request(
    exe: Path,
    *,
    home: Path,
    cwd: Path,
    message: str = "请直接回复 OK。",
    extra_env: dict[str, str] | None = None,
    timeout: float = 35.0,
) -> dict:
    fake = _fake_model_module()
    home.mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    server = fake.FakeModelServer()
    server.start()
    try:
        vs = home / ".vsagent"
        vs.mkdir(parents=True, exist_ok=True)
        (vs / "connection.toml").write_text(
            "\n".join(
                [
                    "version = 1",
                    f'base_url = "{server.base_url}"',
                    'api_key = "verify-key"',
                    'model = "fake-model"',
                    "context_window = 1000000",
                    "price_in = 0.5",
                    "price_out = 1.5",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        server.script(
            fake.Reply(
                chunks=[
                    *fake.text_chunks("PR06B-UI-OK", size=4),
                    fake.delta_chunk(finish_reason="stop"),
                    fake.usage_chunk(12, 34),
                ]
            )
        )
        env = clean_env(
            home,
            {
                "TERM": "xterm-256color",
                "COLUMNS": "100",
                "LINES": "34",
                **(extra_env or {}),
            },
        )
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(str(cwd))
                os.execve(str(exe), [str(exe)], env)
            finally:
                os._exit(127)
        raw = bytearray()
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 34, 100, 0, 0))
            os.set_blocking(fd, False)

            def pump(seconds: float) -> None:
                end = time.monotonic() + seconds
                while time.monotonic() < end:
                    ready, _, _ = select.select([fd], [], [], 0.2)
                    if not ready:
                        continue
                    try:
                        data = os.read(fd, 65536)
                    except OSError:
                        return
                    if not data:
                        return
                    raw.extend(data)

            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and b"____/" not in raw:
                pump(0.2)
            if b"____/" not in raw:
                raise AssertionError(
                    "冻结界面未启动：" + raw.decode("utf-8", "replace")[-400:]
                )
            os.write(fd, message.encode("utf-8"))
            time.sleep(0.5)
            os.write(fd, b"\r")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and not server.requests:
                pump(0.2)
            pump(0.5)
            if not server.requests:
                raise AssertionError(
                    "未收到本地假模型请求：" + raw.decode("utf-8", "replace")[-400:]
                )
            request = json.loads(json.dumps(server.requests[0], ensure_ascii=False))
            rendered = raw.decode("utf-8", "replace")
            for marker in ("Traceback (most recent call last)", "ModuleNotFoundError", "ImportError"):
                if marker in rendered:
                    raise AssertionError(f"冻结界面输出出现 {marker}")
            return request
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                done, _ = os.waitpid(pid, os.WNOHANG)
                if done:
                    break
                time.sleep(0.05)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
    finally:
        server.stop()


def request_parts(request: dict) -> tuple[str, str, list[str]]:
    messages = request.get("messages") or []
    system = "\n".join(
        str(item.get("content") or "") for item in messages if item.get("role") == "system"
    )
    all_text = "\n".join(str(item.get("content") or "") for item in messages)
    tools = [
        str((item.get("function") or {}).get("name") or "")
        for item in (request.get("tools") or [])
        if isinstance(item, dict)
    ]
    return system, all_text, tools


def bundle_view(base: Path, exe: Path, *, with_rules: bool) -> Path:
    """硬链接可执行文件 + 符号链接 _internal，按需复制旁边规则。"""
    base.mkdir(parents=True, exist_ok=True)
    target = base / "VSAgent"
    try:
        os.link(exe, target)
    except OSError:
        shutil.copy2(exe, target)
    os.symlink(exe.parent / "_internal", base / "_internal")
    if with_rules:
        shutil.copy2(exe.parent / "AGENTS.md", base / "AGENTS.md")
        shutil.copytree(exe.parent / "rules", base / "rules")
    return target


def t06_actual_role_rule_reference_loads(exe: Path, work: Path) -> None:
    dist = exe.parent
    inner = dist / "_internal"
    agents = tomllib.loads(
        (inner / "vsagent" / "core" / "agent" / "roles" / "agents.toml").read_text(
            encoding="utf-8"
        )
    )
    orchestrator = list(agents["core"]["orchestrator"]["tools"])
    prepare_expected = sorted(
        set(agents["core"]["python_worker"]["tools"]) | set(agents["agents"]["prepare"]["tools"])
    )

    def rule(rel: str) -> str:
        return read_text(dist / "rules" / rel)

    global_files = [
        "global/scientific_integrity.md",
        "global/evidence_policy.md",
        "global/permission_policy.md",
    ]
    # 1) Principal：默认优先读可执行文件旁边的规则，工具清单来自 agents.toml
    home = work / "home-ui-principal"
    request = ui_request(exe, home=home, cwd=work / "ui-principal")
    system, all_text, tools = request_parts(request)
    for rel in global_files:
        assert rule(rel) in system, f"Principal 未加载全局规则 {rel}"
    assert rule("agents/principal.md") in system, "Principal 未加载角色规则"
    assert set(tools) == set(orchestrator), (sorted(set(tools) ^ set(orchestrator))[:10], len(tools))
    assert not (RETIRED_TOOLS & set(tools)), f"工具清单含旧工具：{RETIRED_TOOLS & set(tools)}"
    note(f"principal 实际加载：规则 {len(global_files) + 1} 份，工具 {len(tools)} 个")

    # 2) Prepare 角色：角色规则、8 个工具与参考入口（正文不注入）
    home = work / "home-ui-prepare"
    seed_prepare_home(home)
    request = ui_request(exe, home=home, cwd=work / "ui-prepare")
    system, all_text, tools = request_parts(request)
    for rel in (*global_files, "agents/prepare.md"):
        assert rule(rel) in system, f"Prepare 未加载规则 {rel}"
    assert sorted(tools) == prepare_expected, (sorted(tools), prepare_expected)
    assert "preparation_methods.md" in all_text, "Prepare 未列出参考入口"
    ref_text = rule("references/preparation_methods.md")
    other_rules = "\n".join(
        read_text(path)
        for path in (dist / "rules").rglob("*.md")
        if path.name != "preparation_methods.md"
    )
    body_lines = [
        line.strip()
        for line in ref_text.splitlines()
        if len(line.strip()) >= 25
        and not line.lstrip().startswith("#")
        and line.strip() not in other_rules
    ]
    assert body_lines, "测试无法选取参考正文标记"
    assert body_lines[0] not in all_text, "参考正文不应默认注入"
    note(f"prepare 实际加载：工具 {len(tools)} 个，参考入口 preparation_methods.md 已列出")

    # 3) 参考目录不可用：仍能发请求，只是不发布参考入口
    no_ref_rules = work / "rules-no-references"
    if no_ref_rules.exists():
        shutil.rmtree(no_ref_rules)
    (no_ref_rules / "rules").mkdir(parents=True)
    shutil.copy2(dist / "AGENTS.md", no_ref_rules / "AGENTS.md")
    shutil.copytree(dist / "rules" / "global", no_ref_rules / "rules" / "global")
    shutil.copytree(dist / "rules" / "agents", no_ref_rules / "rules" / "agents")
    home = work / "home-ui-no-ref"
    seed_prepare_home(home)
    request = ui_request(
        exe,
        home=home,
        cwd=work / "ui-no-ref",
        extra_env={"VSA_RULES_DIR": str(no_ref_rules)},
    )
    system, all_text, _tools = request_parts(request)
    assert rule("agents/prepare.md") in system, "VSA_RULES_DIR 覆盖时未加载角色规则"
    assert "preparation_methods.md" not in all_text, "参考目录不可用时仍列参考入口"
    note("参考目录不可用：Prepare 仍响应，仅省略参考入口")

    # 4) 旁边规则副本真实加载（用带哨兵的隔离 view，避免改真实构建产物）
    side_view_root = work / "bundle-side"
    side_exe = bundle_view(side_view_root, exe, with_rules=True)
    sentinel = "PR06B_SIDE_RULE_SENTINEL_4f2a"
    target = side_view_root / "rules" / "global" / "scientific_integrity.md"
    target.write_text(target.read_text(encoding="utf-8") + f"\n{sentinel}\n", encoding="utf-8")
    home = work / "home-ui-side"
    request = ui_request(side_exe, home=home, cwd=work / "ui-side")
    system, _all_text, _tools = request_parts(request)
    assert sentinel in system, "旁边规则副本未被真实加载"
    assert rule("agents/principal.md") in system
    note("旁边规则副本真实加载（哨兵命中）")

    # 5) 旁边规则缺失时回退包内规则副本
    inner_view_root = work / "bundle-inner"
    inner_exe = bundle_view(inner_view_root, exe, with_rules=False)
    home = work / "home-ui-inner"
    request = ui_request(inner_exe, home=home, cwd=work / "ui-inner")
    system, _all_text, _tools = request_parts(request)
    for rel in (*global_files, "agents/principal.md"):
        assert rule(rel) in system, f"包内回退规则未加载 {rel}"
    note("旁边规则缺失时回退加载包内 _internal 规则副本")


def t07_protected_and_no_source_tree(exe: Path, work: Path) -> None:
    protected = ROOT / "dist" / "rules" / "references" / "write-probe.txt"
    if protected.is_file():
        assert sha256_file(protected) == PROTECTED_WRITE_PROBE, "受保护 write-probe.txt 原件摘要改变"
        note(f"原件摘要 write-probe.txt={PROTECTED_WRITE_PROBE[:16]}...")
    inputs = write_inputs(work / "inputs-source")
    cwd = work / "source-trace"
    home = work / "home-source"
    assert not cwd.resolve().is_relative_to(ROOT), "CLI 工作目录必须在项目外"
    strace = shutil.which("strace")
    if not strace:
        note("SKIP strace：系统未提供 strace")
        return
    trace = work / "strace.log"
    result = run_raw(
        [
            strace,
            "-f",
            "-e",
            "trace=openat,execve",
            "-o",
            str(trace),
            str(exe),
            "--prepare",
            "ligand",
            "read",
            str(inputs["csv"]),
        ],
        cwd=cwd,
        home=home,
        timeout=60,
    )
    assert result.returncode == 0, (result.returncode, result.stderr[-500:])
    text = trace.read_text(encoding="utf-8", errors="replace")
    forbidden = (str(ROOT / "vsagent"), str(ROOT / ".venv"), str(ROOT / "tests"))
    for prefix in forbidden:
        assert prefix not in text, f"冻结 CLI 访问了开发树路径 {prefix}"
    assert str(exe) in text or str(exe.parent) in text
    assert str(exe.parent / "_internal") in text
    note(f"strace: repo_source_hits=0 package_path_hits={text.count(str(exe.parent))}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PR-06B 冻结包独立运行验收")
    parser.add_argument(
        "--exe",
        default=os.environ.get("VSA_FROZEN_EXE")
        or str(ROOT / "dist" / "VSAgent" / "VSAgent"),
        help="冻结可执行文件（默认 dist/VSAgent/VSAgent 或 VSA_FROZEN_EXE）",
    )
    parser.add_argument(
        "--rules-root",
        default=str(ROOT / "dist"),
        help="用于比对包内规则的源 dist 目录（AGENTS.md 与 rules/）",
    )
    parser.add_argument(
        "--rules-manifest",
        default="",
        help="可选的 sha256 清单（如 05B 快照 source-rules.sha256），优先于 --rules-root",
    )
    parser.add_argument("--workdir", default="", help="项目外临时工作目录；缺省自动创建")
    parser.add_argument("--keep", action="store_true", help="保留临时工作目录")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    exe = Path(args.exe).resolve()
    if not exe.is_file():
        print(f"FAIL 找不到冻结可执行文件：{exe}")
        return 2
    if args.rules_manifest:
        manifest = Path(args.rules_manifest)
        if not manifest.is_absolute():
            manifest = (ROOT / manifest).resolve()
        expected, expected_toml = expected_from_manifest(manifest)
    else:
        expected, expected_toml = expected_from_root(Path(args.rules_root))
    created = not bool(args.workdir)
    if args.workdir:
        base = Path(args.workdir)
        base.mkdir(parents=True, exist_ok=True)
    else:
        base = Path(tempfile.mkdtemp(prefix="pr06b-frozen-", dir="/tmp"))
    if base.resolve().is_relative_to(ROOT):
        print(f"FAIL 验收工作目录不能位于项目内：{base}")
        return 2
    note(f"exe={exe}")
    note(f"workdir={base}")
    tests = [
        ("package_resources", lambda: t01_package_resources(exe, expected, expected_toml)),
        ("cli_help_errors_dependency", lambda: t02_cli_help_errors_and_dependency(exe, base)),
        ("synthetic_roundtrip", lambda: t03_synthetic_roundtrip(exe, base)),
        ("worker_dispatch", lambda: t04_worker_dispatch(exe, base)),
        ("cancel_and_degraded", lambda: t05_cancel_and_degraded(exe, base)),
        ("actual_role_rule_reference_loads", lambda: t06_actual_role_rule_reference_loads(exe, base)),
        ("protected_and_no_source_tree", lambda: t07_protected_and_no_source_tree(exe, base)),
    ]
    failed: list[str] = []
    for name, func in tests:
        try:
            func()
        except Exception as error:  # noqa: BLE001 - 直接执行脚本保留完整回溯
            failed.append(name)
            print(f"FAIL {name}: {type(error).__name__}: {error}")
            traceback.print_exc()
        else:
            print(f"PASS {name}")
    if created and not args.keep:
        shutil.rmtree(base, ignore_errors=True)
    print(f"{len(tests) - len(failed)}/{len(tests)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
