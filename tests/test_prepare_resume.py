"""PR-02A 专用测试：批量服务与旧入口迁移。

直接执行：``.venv/bin/python tests/test_prepare_resume.py``（隔离 HOME，临时登记表）。
覆盖：首次运行 / resume / retry 调同一服务、逐条进度、错误码、质量常量、
停止条件（熔断、取消无半成品）、新尝试重核输入版本与方法版本、旧类不可用时仍能恢复。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VSA_SAR", "off")

import vsagent.core.preparation.batch as batch_service
import vsagent.core.preparation.conversion as conversion
from vsagent.core.agent.domain import jobs as jobs_module
from vsagent.core.agent.domain import ligand as ligand_module
from vsagent.core.agent.domain.jobs import JobTool
from vsagent.core.agent.state.ledger import SessionLedger

CHECKS: list[tuple[str, Any]] = []


def check(name: str):
    def wrap(fn):
        CHECKS.append((name, fn))
        return fn

    return wrap


def fake_conversion_ok(path: Path, *, obabel: str, workdir: Path, route: str = "auto"):
    pdbqt = f"ATOM      1  C1  UNL     1       0.000   0.000   0.000  1.00  0.00           C\nROOT\nENDROOT\nTORSDOF 0\n"
    if path.stem.startswith("bad"):
        raise conversion.PdbConversionError("bad molecule", kind=conversion.ERROR_MOLECULE)
    if path.stem.startswith("env"):
        raise conversion.PdbConversionError("env broken", kind=conversion.ERROR_ENVIRONMENT)
    return conversion.PdbConversion(
        pdbqt=pdbqt, route="meeko", quality="normal", heavy_atoms=1, warnings=()
    )


def patch_conversion():
    conversion.convert_pdb = fake_conversion_ok
    conversion.obabel_version = lambda b: "test-obabel"
    def fake_preflight(obabel, version, sample, workdir):
        # 预检真转一个代表性 PDB；与逐条转换同一条路径（不重复计入 calls）。
        fake_conversion_ok(Path(sample), obabel=obabel, workdir=Path(workdir))
        return "", ""

    conversion.preflight_conversion = fake_preflight
    conversion.resolve_obabel = lambda: "obabel"


def make_pdbs(root: Path, names: list[str]) -> Path:
    src = root / "pdbs"
    src.mkdir(parents=True, exist_ok=True)
    for name in names:
        (src / f"{name}.pdb").write_text("HETATM    1  C1  UNL     1\n", encoding="utf-8")
    return src


async def wait_job(job_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = jobs_module.read_job(job_id)
        if record.get("status") in jobs_module.FINAL_STATUSES:
            task = jobs_module._TASKS.get(job_id)
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), 2.0)
                except Exception:  # noqa: BLE001
                    pass
            return jobs_module.read_job(job_id)
        await asyncio.sleep(0.05)
    return jobs_module.read_job(job_id)


_LAST_WORK: list[Path] = []


def work_dir_name() -> str:
    return str(_LAST_WORK[-1]) if _LAST_WORK else ""


def isolated_env():
    work = Path(tempfile.mkdtemp(prefix="vsagent-pr02a-"))
    _LAST_WORK.append(work)
    jobs_module.jobs_dir = lambda: work / "jobs"
    ligand_module.ligands_dir = lambda: work / "ligands"
    ligand_module.prepared_ligandset_dir = lambda: work / "ligands" / "prepared"
    return work


@check("首次运行：逐条进度、质量常量、原子提交、登记")
async def test_first_run() -> None:
    work = isolated_env()
    ligand_module.INGEST_WORKERS = 1
    src = make_pdbs(work, ["aaa", "bbb"])
    ledger = SessionLedger(session_id="s", snapshot_path=work / "ledger.json")
    plan = batch_service.plan_batch(src)
    result = ligand_module.run_ingest_direct(plan, ledger=ledger, name="first_set")
    assert not result.failed, result.output
    manifest_path = next((work / "ligands" / "prepared").glob("*/manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["stage"] == "prepared"
    assert len(manifest["records"]) == 2
    assert all(
        r["status"] == "ok" and r["quality_status"] == batch_service.QUALITY_OK
        for r in manifest["records"]
    )
    assert manifest["counts"]["prepared"] == 2
    assert list(ledger.entries())


@check("中断后只继续剩余记录：旧类不可用时仍能恢复目录导入")
async def test_resume_without_old_class() -> None:
    work = isolated_env()
    ligand_module.INGEST_WORKERS = 1
    src = make_pdbs(work, ["aaa", "env0", "env1", "env2", "env3", "env4", "zzz"])
    ledger = SessionLedger(session_id="s", snapshot_path=work / "ledger.json")
    calls: list[str] = []
    original = conversion.convert_pdb
    env_on = {"value": True}

    def flaky(path, *, obabel, workdir, route="auto"):
        calls.append(path.stem)
        if path.stem.startswith("env") and env_on["value"]:
            raise conversion.PdbConversionError("env broken", kind=conversion.ERROR_ENVIRONMENT)
        return fake_conversion_ok(path, obabel=obabel, workdir=workdir, route=route)

    conversion.convert_pdb = flaky
    assert not hasattr(ligand_module, "IngestLigandDirectoryTool")
    try:
        try:
            jobs_module._tool_for("ingest")
        except ValueError:
            pass
        else:
            raise AssertionError("_tool_for 仍会为 ingest 构造旧 Tool 类")
        plan = batch_service.plan_batch(src)
        record = jobs_module.create_job(
            "ingest", "fp-resume", {"source": str(src)},
            {"source": str(src), "confirm": True, "name": "resumable"},
        )
        job_id = record["job_id"]
        jobs_module.update_job(job_id, status="running")
        first = ligand_module.run_ingest_direct(
            plan, ledger=ledger, name="resumable", job_id=job_id
        )
        assert first.meta.get("paused") is True, first.meta
        jobs_module.finish_from_result(job_id, first)
        record = jobs_module.read_job(job_id)
        assert record["status"] == "partial", record["status"]
        progress = record["progress"]
        assert progress["next_offset"] == 6 and progress["done"] == 6, progress
        prepared_dirs = list((work / "ligands" / "prepared").glob("*/manifest.json"))
        assert len(prepared_dirs) == 1, prepared_dirs
        target = prepared_dirs[0].parent
        manifest = json.loads(prepared_dirs[0].read_text(encoding="utf-8"))
        by_id = {row["id"]: row for row in manifest["records"]}
        assert by_id["aaa"]["status"] == "ok"
        for index in range(5):
            row = by_id[f"env{index}"]
            assert row["status"] == "failed", row
            assert row["error_kind"] == conversion.ERROR_ENVIRONMENT
        assert by_id["zzz"]["conversion_status"] == "not_attempted"
        assert manifest["counts"]["paused"] is True
        assert manifest["counts"]["not_attempted"] == 1
        assert sorted(p.name for p in (target / "ligands").glob("*.pdbqt")) == ["aaa.pdbqt"]
        before = list(calls)
        assert before == ["aaa", "env0", "env1", "env2", "env3", "env4"]
        # 模拟进程重启：内存任务丢失，旧类不存在；resume 仍走同一批处理服务。
        jobs_module._TASKS.pop(job_id, None)
        env_on["value"] = False
        resumed = await JobTool().execute({"action": "resume", "job_id": job_id}, context=ledger)
        assert not resumed.failed, resumed.output
        final = await wait_job(job_id)
        assert final["status"] == "done", final["status"]
        assert final["progress"]["next_offset"] == 7
        after = calls[len(before):]
        assert after == ["zzz"], (before, after)
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        assert len(list((work / "ligands" / "prepared").glob("*/manifest.json"))) == 1
        rows = {row["id"]: row for row in manifest["records"]}
        assert rows["aaa"]["status"] == "ok" and rows["zzz"]["status"] == "ok"
        for index in range(5):
            row = rows[f"env{index}"]
            assert row["status"] == "failed" and row["error"], row
        assert manifest["counts"]["prepared"] == 2
        assert manifest["counts"]["failed"] == 5
        assert manifest["counts"]["next_offset"] == 7
        assert manifest["counts"]["remaining"] == 0
        assert sorted(p.name for p in (target / "ligands").glob("*.pdbqt")) == [
            "aaa.pdbqt", "zzz.pdbqt"
        ]
        assert any(
            item.get("attempt_id") != final.get("attempt", {}).get("attempt_id")
            for item in final.get("attempts", [])
        ), final.get("attempts")
    finally:
        conversion.convert_pdb = original


@check("参数变化拒绝旧进度：输入变化创建新尝试")
async def test_params_change_rejected() -> None:
    work = isolated_env()
    src = make_pdbs(work, ["aaa", "bbb"])
    attempt = {
        "attempt_id": "att-1",
        "source": str(src),
        "params": {
            "listing_sha256": "x",
            "source_sha256": "y",
            "offset": 0,
            "limit": 1,
            "conversion": batch_service.CONVERSION_METHOD,
            "obabel": "v1",
            "rdkit": "r",
            "meeko": "m",
        },
        "engine": {"conversion": batch_service.CONVERSION_METHOD, "obabel": "v1", "rdkit": "r", "meeko": "m"},
        "authorization": "auth",
        "target": str(work / "out"),
        "records": [],
    }
    problem = batch_service.revalidate_attempt(
        attempt,
        source=src,
        params={**attempt["params"], "limit": 2},
        engine=attempt["engine"],
        authorization="auth",
    )
    assert "limit" in problem
    problem = batch_service.revalidate_attempt(
        attempt,
        source=src,
        params={**attempt["params"], "source_sha256": "changed"},
        engine=attempt["engine"],
        authorization="auth",
    )
    assert "输入已变化" in problem
    problem = batch_service.revalidate_attempt(
        attempt,
        source=src,
        params=attempt["params"],
        engine={**attempt["engine"], "rdkit": "r2"},
        authorization="auth",
    )
    assert "方法版本变化" in problem
    problem = batch_service.revalidate_attempt(
        attempt,
        source=src,
        params=attempt["params"],
        engine=attempt["engine"],
        authorization="",
    )
    assert "授权" in problem

    # 已完成输出被改动：不能复用旧进度。
    out = work / "out"
    (out / "ligands").mkdir(parents=True)
    (out / "ligands" / "aaa.pdbqt").write_text("original", encoding="utf-8")
    records = [
        {
            "id": "aaa",
            "status": "ok",
            "pdbqt": "ligands/aaa.pdbqt",
            "conversion_status": "success",
        }
    ]
    attempt_ok = {
        **attempt,
        "target": str(out),
        "stage_dir": "",
        "records": records,
        "output_digest": batch_service.output_digest(out, records),
    }
    assert batch_service.revalidate_attempt(
        attempt_ok,
        source=src,
        params=attempt["params"],
        engine=attempt["engine"],
        authorization="auth",
    ) == ""
    (out / "ligands" / "aaa.pdbqt").write_text("tampered", encoding="utf-8")
    problem = batch_service.revalidate_attempt(
        attempt_ok,
        source=src,
        params=attempt["params"],
        engine=attempt["engine"],
        authorization="auth",
    )
    assert "已完成输出" in problem, problem


@check("取消路径：作业取消后不写半成品、不留完成记录")
async def test_cancel() -> None:
    work = isolated_env()
    ligand_module.INGEST_WORKERS = 1
    src = make_pdbs(work, ["aaa", "bbb", "ccc"])
    ledger = SessionLedger(session_id="s", snapshot_path=work / "ledger.json")
    import threading as _threading

    calls = []
    start_evt = _threading.Event()
    release = _threading.Event()

    def blocking(path, *, obabel, workdir, route="auto"):
        calls.append(path.stem)
        start_evt.set()
        release.wait(5.0)
        return fake_conversion_ok(path, obabel=obabel, workdir=workdir, route=route)

    conversion.convert_pdb = blocking
    plan = batch_service.plan_batch(src)
    record = jobs_module.create_job(
        "ingest", "fp-cancel", {"source": str(src)},
        {"source": str(src), "confirm": True, "name": "cancel_set"},
    )
    job_id = record["job_id"]
    jobs_module.update_job(job_id, status="running")
    task = asyncio.create_task(asyncio.to_thread(
        ligand_module.run_ingest_direct, plan, ledger=ledger,
        name="cancel_set", job_id=job_id,
    ))
    for _ in range(200):
        if start_evt.is_set():
            break
        await asyncio.sleep(0.02)
    assert start_evt.is_set()
    job_tool = JobTool()
    await job_tool.execute({"action": "cancel", "job_id": job_id}, context=ledger)
    release.set()
    result = await task
    assert result.failed and result.meta.get("cancelled") is True, result.output
    final = jobs_module.read_job(job_id)
    assert final["status"] == "cancelled", final["status"]
    assert not (work / "ligands" / "prepared").exists() or not list((work / "ligands" / "prepared").glob("*/manifest.json"))
    assert final.get("cancel_requested") is True
    assert calls == ["aaa"], calls
    assert final.get("attempt", {}).get("status") == "cancelled"
    stages = work / "jobs" / "stages"
    assert not stages.exists() or not list(stages.glob("*")), list(stages.glob("*") if stages.exists() else [])
    conversion.convert_pdb = fake_conversion_ok
    retried = await job_tool.execute({"action": "retry", "job_id": job_id}, context=ledger)
    assert not retried.failed, retried.output
    retry_final = await wait_job(job_id)
    assert retry_final["status"] == "done", retry_final["status"]
    manifest = json.loads(
        next((work / "ligands" / "prepared").glob("*/manifest.json")).read_text()
    )
    assert [row["status"] for row in manifest["records"]] == ["ok", "ok", "ok"]
    assert any(
        item.get("status") == "cancelled"
        for item in retry_final.get("attempts", [])
    ), retry_final.get("attempts")
    assert retry_final["attempt"]["status"] == "done"


@check("质量常量与错误码来自 PR-01 单一来源")
def test_constants() -> None:
    from vsagent.core.agent.compute.jobs import prepare as prepare_job
    from vsagent.core.agent.domain import jobs as jobs_mod

    assert ligand_module.QUALITY_OK is batch_service.QUALITY_OK
    assert ligand_module.QUALITY_DEGRADED == batch_service.QUALITY_DEGRADED
    assert ligand_module.QUALITY_FAILED == batch_service.QUALITY_FAILED
    assert ligand_module.QUALITY_SKIPPED == batch_service.QUALITY_SKIPPED
    assert ligand_module.QUALITY_UNVERIFIED == batch_service.QUALITY_UNVERIFIED
    assert ligand_module.ERROR_MOLECULE == conversion.ERROR_MOLECULE
    assert ligand_module.ERROR_FORMAT == conversion.ERROR_FORMAT
    assert ligand_module.ERROR_TOOL == conversion.ERROR_TOOL
    assert ligand_module.ERROR_ENVIRONMENT == conversion.ERROR_ENVIRONMENT
    assert ligand_module.ERROR_RESOURCE == conversion.ERROR_RESOURCE
    assert ligand_module.BREAKER_KINDS == batch_service.BREAKER_KINDS
    assert ligand_module.INGEST_BREAKER_THRESHOLD == batch_service.INGEST_BREAKER_THRESHOLD
    assert ligand_module.MAX_INGEST_LIMIT == batch_service.MAX_INGEST_LIMIT
    assert ligand_module.DEFAULT_INGEST_LIMIT == batch_service.DEFAULT_INGEST_LIMIT
    for name in (
        "ERROR_MOLECULE", "ERROR_FORMAT", "ERROR_TOOL", "ERROR_ENVIRONMENT",
        "ERROR_RESOURCE", "QUALITY_OK", "QUALITY_DEGRADED", "QUALITY_FAILED",
        "QUALITY_SKIPPED", "QUALITY_UNVERIFIED",
    ):
        assert getattr(prepare_job, name) == getattr(batch_service, name), name
    # 被 PR-01/批量服务替代的旧转换重复实现已删除。
    for name in (
        "_convert_pdb", "_prepare_from_mol2", "_run_obabel", "_pdb_sources",
        "_reusable_manifest", "_listing_sha256", "_selected_sha256",
        "_ingest_limit", "_ingest_offset", "_preflight_conversion",
        "_render_ingested",
    ):
        assert not hasattr(ligand_module, name), name
    # _tool_for 只保留 dock 分支，不再为 ingest 构造旧 Tool 类。
    try:
        jobs_mod._tool_for("ingest")
    except ValueError:
        pass
    else:
        raise AssertionError("_tool_for 仍在构造 ingest 旧类")


@check("恢复需要本次调用持有登记表：缺失授权直接拒绝")
async def test_resume_requires_ledger() -> None:
    work = isolated_env()
    src = make_pdbs(work, ["aaa"])
    record = jobs_module.create_job(
        "ingest", "fp-auth", {"source": str(src)},
        {"source": str(src), "confirm": True},
    )
    job_id = record["job_id"]
    jobs_module.update_job(job_id, status="paused")
    denied = await jobs_module.resume(job_id, None)
    assert denied.failed and "会话登记表" in denied.output, denied.output
    denied_retry = await jobs_module.retry(job_id, object())
    assert denied_retry.failed and "会话登记表" in denied_retry.output, denied_retry.output


def _fake_obabel(work: Path, *, sleep: float = 0.0) -> tuple[Path, Path]:
    """独立进程用的 obabel 替身：mol2 坏、pdbqt 合法；调用日志落文件。"""
    log = work / "obabel.log"
    script = work / "obabel"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{log}"\n'
        'dst=""\nprev=""\n'
        'for a in "$@"; do\n'
        '  if [ "$prev" = "-O" ]; then dst="$a"; fi\n'
        '  prev="$a"\n'
        "done\n"
        'case "$dst" in\n'
        f'  *.mol2) sleep {sleep}; echo bad > "$dst"; exit 0;;\n'
        '  *.pdbqt) sleep ' + str(sleep) + "; printf 'ATOM      1  C1  UNL     1       0.000   0.000   0.000  1.00  0.00           C\\nROOT\\nENDROOT\\nTORSDOF 0\\n' > \"$dst\"; exit 0;;\n"
        "esac\n"
        "echo 'Open Babel 3.1.1'\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log


def _cli_env(work: Path, **extra: str) -> dict[str, str]:
    inherited = os.environ.get("PYTHONPATH", "")
    pythonpath = str(ROOT)
    if inherited:
        pythonpath = pythonpath + os.pathsep + inherited
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(work),
        "PYTHONPATH": pythonpath,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(extra)
    return env


def _batch_cmd(source: Path, work: Path, out: Path, obabel: Path, *extra: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "vsagent.core.preparation.batch",
        "--source",
        str(source),
        "--work-dir",
        str(work),
        "--name",
        "set1",
        "--output-root",
        str(out),
        "--workers",
        "1",
        "--obabel",
        str(obabel),
        *extra,
    ]


def _events(text: str) -> list[dict[str, Any]]:
    found = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


@check("CLI 跨进程中断恢复：只跑剩余、输入/参数/授权变化拒绝、旧记录保留")
def test_cli_interrupt_resume() -> None:
    work = Path(tempfile.mkdtemp(prefix="vsagent-cli-int-"))
    src = make_pdbs(work, ["aaa", "bbb", "ccc", "ddd"])
    obabel, log = _fake_obabel(work, sleep=0.25)
    out, wd = work / "out", work / "work"
    env = _cli_env(work)
    cmd = _batch_cmd(src, wd, out, obabel)
    proc = subprocess.Popen(
        cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    partial: dict[str, Any] = {}
    for _ in range(300):
        try:
            data = json.loads((wd / "attempt.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if any(row.get("status") == "ok" for row in data.get("records", [])):
            partial = data
            break
        time.sleep(0.05)
    assert partial, "首次进程没有留下逐条尝试记录"
    completed = [row["id"] for row in partial["records"] if row.get("status") == "ok"]
    assert completed == ["aaa"], completed
    assert partial.get("stage_dir") and Path(partial["stage_dir"]).is_dir()
    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    proc.wait(timeout=10)
    old_id = str(partial["attempt_id"])
    before_log = log.read_text(encoding="utf-8")
    before_conv = [line for line in before_log.splitlines() if ".pdb" in line]

    # 未给本次授权：恢复被拒绝，不重跑任何分子。
    rejected = subprocess.run(
        cmd + ["--continue-attempt", old_id], cwd=str(ROOT), env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert rejected.returncode == 7, (rejected.returncode, rejected.stdout, rejected.stderr)
    events = _events(rejected.stdout)
    assert events[-1]["event"] == "resume_rejected"
    assert "授权" in events[-1]["reason"], events[-1]
    assert [line for line in log.read_text(encoding="utf-8").splitlines() if ".pdb" in line] == before_conv

    env["VSA_PREPARATION_AUTHORIZATION"] = "auth-cli"
    # 参数变化：拒绝旧进度。
    changed = subprocess.run(
        cmd + ["--continue-attempt", old_id, "--limit", "2"], cwd=str(ROOT),
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert changed.returncode == 7, (changed.returncode, changed.stdout)
    assert "limit" in _events(changed.stdout)[-1]["reason"]
    assert [line for line in log.read_text(encoding="utf-8").splitlines() if ".pdb" in line] == before_conv
    # 输入变化：拒绝旧进度；恢复原内容后仍可续跑。
    original_bytes = (src / "ccc.pdb").read_bytes()
    (src / "ccc.pdb").write_text("changed content\n", encoding="utf-8")
    changed_input = subprocess.run(
        cmd + ["--continue-attempt", old_id], cwd=str(ROOT), env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert changed_input.returncode == 7, changed_input.stdout
    assert "输入已变化" in _events(changed_input.stdout)[-1]["reason"]
    assert [line for line in log.read_text(encoding="utf-8").splitlines() if ".pdb" in line] == before_conv
    (src / "ccc.pdb").write_bytes(original_bytes)

    resumed = subprocess.run(
        cmd + ["--continue-attempt", old_id], cwd=str(ROOT), env=env,
        capture_output=True, text=True, timeout=60,
    )
    assert resumed.returncode == 0, (resumed.returncode, resumed.stdout, resumed.stderr)
    final_events = _events(resumed.stdout)
    assert final_events[-1]["event"] == "finished", final_events[-3:]
    assert final_events[-1]["status"] == "done"
    after_log = log.read_text(encoding="utf-8")[len(before_log):]
    for done_id in completed:
        assert f"{done_id}.pdb" not in after_log, after_log
    target = Path(final_events[-1]["target"])
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert [row["status"] for row in manifest["records"]] == ["ok"] * 4
    assert sorted(p.name for p in (target / "ligands").glob("*.pdbqt")) == [
        "aaa.pdbqt", "bbb.pdbqt", "ccc.pdbqt", "ddd.pdbqt"
    ]
    assert len(list(out.glob("*/manifest.json"))) == 1
    final_attempt = json.loads((wd / "attempt.json").read_text(encoding="utf-8"))
    assert final_attempt["status"] == "done"
    assert any(
        item.get("attempt_id") == old_id for item in final_attempt.get("history", [])
    ), final_attempt.get("history")
    assert not list((wd / "stages").glob("*")) if (wd / "stages").exists() else True


@check("CLI 真实取消：跨进程置取消标记后停止、无半成品与暂存残留")
def test_cli_real_cancel() -> None:
    work = Path(tempfile.mkdtemp(prefix="vsagent-cli-can-"))
    src = make_pdbs(work, ["aaa", "bbb", "ccc"])
    obabel, log = _fake_obabel(work, sleep=0.35)
    out, wd = work / "out", work / "work"
    env = _cli_env(work)
    cmd = _batch_cmd(src, wd, out, obabel)
    proc = subprocess.Popen(
        cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    started = False
    for _ in range(300):
        try:
            data = json.loads((wd / "attempt.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if any(row.get("status") == "ok" for row in data.get("records", [])):
            started = True
            break
        time.sleep(0.05)
    assert started, "取消前没有开始逐条转换"
    (wd / "cancel").write_text("1", encoding="utf-8")
    stdout, stderr = proc.communicate(timeout=20)
    assert proc.returncode == 6, (proc.returncode, stdout[-300:], stderr[-300:])
    events = _events(stdout)
    assert events[-1]["event"] == "cancelled", events[-1]
    assert not list(out.glob("*/manifest.json")), list(out.glob("*"))
    assert not (wd / "stages").exists() or not list((wd / "stages").glob("*"))
    log_text = log.read_text(encoding="utf-8")
    assert not all(name in log_text for name in ("aaa", "bbb", "ccc")), log_text
    attempt = json.loads((wd / "attempt.json").read_text(encoding="utf-8"))
    assert attempt["status"] == "cancelled"


@check("prepare_ligands 作业类型：PR-01 类型/错误/质量常量、失败隔离与超大推迟")
def test_prepare_job() -> None:
    from vsagent.core.agent.compute import protocol
    from vsagent.core.agent.compute import worker as compute_worker
    from vsagent.core.agent.compute.jobs import prepare as prepare_job
    from vsagent.core.preparation import ligand as prep

    work = Path(tempfile.mkdtemp(prefix="vsagent-prepjob-"))
    long_smiles = "C" * 205
    job = {
        "kind": "prepare_ligands",
        "job_id": "p1",
        "seed": 7,
        "policy": {},
        "items": [
            {"id": "ok1", "name": "ok1", "smiles": "CCO", "heavy_atoms": 3, "source_index": 0},
            {"id": "bad1", "name": "bad1", "smiles": "CCC", "heavy_atoms": 3, "source_index": 1},
            {"id": "big", "name": "big", "smiles": long_smiles, "heavy_atoms": 205, "source_index": 2},
        ],
    }
    state = compute_worker.WorkerState(job, work)
    original = prep.prepare_molecule
    seen: list[tuple[str, int]] = []

    def fake_prepare(cleaned, *, seed):
        seen.append((cleaned.smiles, seed))
        if cleaned.smiles == "CCC":
            raise prep.EmbedError("3D 构象失败（合成）")
        return prep.PreparedMolecule(
            pdbqt=(
                "ATOM      1  C1  UNL     1       0.000   0.000   0.000"
                "  1.00  0.00           C\nROOT\nENDROOT\nTORSDOF 0\n"
            ),
            heavy_atoms=cleaned.heavy_atoms,
            forcefield="MMFF94",
            setups=1,
            warnings=(),
        )

    prep.prepare_molecule = fake_prepare
    try:
        prepare_job.run(job, state)
    finally:
        prep.prepare_molecule = original
    rows = {str(row["id"]): row for row in protocol.read_records(work)}
    assert rows["ok1"]["status"] == protocol.TERMINAL_OK
    assert rows["ok1"]["quality_status"] == prepare_job.QUALITY_OK
    assert rows["bad1"]["status"] == protocol.TERMINAL_EMBED
    assert rows["bad1"]["quality_status"] == prepare_job.QUALITY_FAILED
    assert rows["bad1"]["error_kind"] == prepare_job.ERROR_MOLECULE
    assert "3D 构象失败" in rows["bad1"]["error"]
    assert rows["big"]["status"] == protocol.TERMINAL_DEFERRED
    assert rows["big"]["quality_status"] == prepare_job.QUALITY_SKIPPED
    assert rows["big"]["error_kind"] == "oversized"
    assert seen and all(seed == 7 for _, seed in seen)
    assert any(row.name == "ok1.pdbqt" for row in (work / "ligands").glob("*.pdbqt"))


@check("暂存恢复：进程中断后只跑剩余、复用已完成输出并清理暂存")
async def test_staged_crash_resume() -> None:
    work = isolated_env()
    ligand_module.INGEST_WORKERS = 1
    src = make_pdbs(work, ["aaa", "bbb", "ccc"])
    ledger = SessionLedger(session_id="s", snapshot_path=work / "ledger.json")
    plan = batch_service.plan_batch(src)
    engine = batch_service.engine_versions("test-obabel")
    params = batch_service.batch_params(plan, engine)
    job = jobs_module.create_job(
        "ingest", "fp-crash", {"source": str(src), "file_count": 3},
        {"source": str(src), "confirm": True, "name": "crashset"},
    )
    job_id = job["job_id"]
    attempt_id = batch_service.new_attempt_id()
    stage = work / "jobs" / "stages" / f"{job_id}-{attempt_id}"
    converted = fake_conversion_ok(plan.selected[0], obabel="obabel", workdir=work)
    record = batch_service._record_for(
        plan.selected[0], (plan.selected[0], converted, "", "")
    )
    records = batch_service.complete_records([record], plan)
    (stage / "ligands").mkdir(parents=True)
    (stage / "ligands" / "aaa.pdbqt").write_text(converted.pdbqt, encoding="utf-8")
    state = batch_service._attempt_record(
        attempt_id, src, params, engine, "old", records,
        batch_service.summarize_counts(records, plan), "", status="running",
        output_digest=batch_service.output_digest(stage, records),
        name="crashset", output_root=str(work / "ligands" / "prepared"),
        stage_dir=str(stage),
    )
    jobs_module.update_job(job_id, status="running", attempt=state)
    calls: list[str] = []
    original = conversion.convert_pdb

    def counting(path, *, obabel, workdir, route="auto"):
        calls.append(path.stem)
        return fake_conversion_ok(path, obabel=obabel, workdir=workdir, route=route)

    conversion.convert_pdb = counting
    try:
        resumed = await JobTool().execute(
            {"action": "resume", "job_id": job_id}, context=ledger
        )
        assert not resumed.failed, resumed.output
        final = await wait_job(job_id)
        assert final["status"] == "done", final["status"]
        assert calls == ["bbb", "ccc"], calls
        assert not stage.exists(), stage
        target = Path(final["attempt"]["target"])
        assert sorted(p.name for p in (target / "ligands").glob("*.pdbqt")) == [
            "aaa.pdbqt", "bbb.pdbqt", "ccc.pdbqt"
        ]
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        assert [row["status"] for row in manifest["records"]] == ["ok"] * 3
    finally:
        conversion.convert_pdb = original


async def main() -> int:
    patch_conversion()
    original = (
        jobs_module.jobs_dir,
        ligand_module.ligands_dir,
        ligand_module.prepared_ligandset_dir,
        ligand_module.INGEST_WORKERS,
    )
    passed = failed = 0
    for name, fn in CHECKS:
        try:
            if asyncio.iscoroutinefunction(fn):
                await fn()
            else:
                fn()
            print(f"PASS {name}")
            passed += 1
        except Exception as error:  # noqa: BLE001
            import traceback

            print(f"FAIL {name}: {type(error).__name__}: {error} work={work_dir_name()}")
            print("  prepared_dir now:", ligand_module.prepared_ligandset_dir())
            print("  jobs_dir now:", jobs_module.jobs_dir())
            if work_dir_name():
                for pth in sorted(Path(work_dir_name()).rglob("*.json")):
                    if pth.name != "ledger.json":
                        print("  ", pth.relative_to(work_dir_name()), pth.read_text()[:300].replace("\n", " "))
            traceback.print_exc()
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
