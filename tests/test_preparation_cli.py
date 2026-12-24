"""PR-02C 专用测试：.venv/bin/python tests/test_preparation_cli.py。
签名替身与真实服务分开；临时目录、隔离 HOME、无付费或外部传输。"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def sub(args, *, code="", cwd=ROOT, env=None, timeout=35):
    inherited = os.environ.get("PYTHONPATH", "")
    pythonpath = str(ROOT) + (os.pathsep + inherited if inherited else "")
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(ROOT / "home"),
         "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": pythonpath}
    e.update(env or {})
    cmd = [sys.executable, "-c", code, *args] if code else [sys.executable, *args]
    done = subprocess.run(cmd, cwd=cwd, env=e, text=True, capture_output=True, timeout=timeout)
    return done.returncode, done.stdout, done.stderr


def json_out(out):
    lines = out.splitlines()
    assert len(lines) == 1, out
    return json.loads(lines[0])


def test_signature_stub_parser_and_exit_table():
    from vsagent.core.preparation import cli
    p = cli.build_parser()
    a = p.parse_args(["ligand", "read", "sample.csv", "--format", "csv"])
    assert a.operation == "ligand" and a.source == Path("sample.csv") and a.format == "csv"
    assert p.parse_args(["receptor", "r.cif"]).format is None
    for cmd in (["receptor"], ["ligand"], ["convert"], ["batch"]):
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                p.parse_args(cmd + ["--help"])
            except SystemExit as code:
                assert code.code == 0
            else:
                raise AssertionError("help 未正常退出")
    seen = []
    def make_fake(source, format=None, *, flag="ok"):
        seen.append((source, format, flag))
        return {"status": flag, "records": [{"status": "accepted"}], "issues": [], "counts": {"raw": 1},
                "provenance": {"source": str(source)}}
    for status, expected in (("ok", 0), ("partial", 1), ("failed", 4)):
        out, err = io.StringIO(), io.StringIO()
        rc = cli.run_cli(["ligand", "read", "x.csv"], services={"read_ligand_records": lambda source, format=None: make_fake(source, format, flag=status)}, stdout=out, stderr=err)
        payload = json_out(out.getvalue())
        assert rc == expected and payload["status"] == status, (status, rc, payload)
    out = io.StringIO()
    rc = cli.run_cli(["ligand", "read", "x.csv"], services={"read_ligand_records": make_fake}, stdout=out, stderr=io.StringIO())
    from pathlib import Path as _P
    assert rc == 0 and seen[-1] == (_P("x.csv"), None, "ok") and json_out(out.getvalue())["records"], (rc,seen,out.getvalue())
    out = io.StringIO()
    rc = cli.run_cli(["ligand", "read", "x.csv", "--bad-option"], services={"read_ligand_records": make_fake}, stdout=out, stderr=io.StringIO())
    assert rc == 2 and json_out(out.getvalue())["status"] == "usage"
    from vsagent.core.preparation.types import DependencyError
    def fails(source, format=None):
        raise DependencyError("optional missing")
    out = io.StringIO()
    rc = cli.run_cli(["ligand", "read", "x.csv"], services={"read_ligand_records": fails}, stdout=out, stderr=io.StringIO())
    assert rc == 3 and json_out(out.getvalue())["status"] == "dependency_missing"


def test_cli_no_ui_or_science_import_and_late_dependencies():
    code = (
        "import sys, io, contextlib\n"
        "from vsagent.core.preparation import cli\n"
        "for argv in ([], ['receptor'], ['ligand'], ['convert'], ['batch']):\n"
        "    out = io.StringIO()\n"
        "    with contextlib.redirect_stdout(out):\n"
        "        try: cli.run_cli(argv + ['--help'])\n"
        "        except SystemExit as e: assert e.code == 0\n"
        "    if out.getvalue(): continue\n"
        "for m in ('textual','rdkit','meeko','gemmi','torch','vsagent.app','vsagent.core.preparation.io','vsagent.core.preparation.batch'):\n"
        "    assert m not in sys.modules, m\n"
        "print('ok')\n"
    )
    rc, out, err = sub([], code=code, cwd=ROOT)
    assert rc == 0 and out.strip() == "ok", (rc, out, err)
    for argv in (["--help"], ["receptor", "--help"], ["ligand", "--help"], ["convert", "--help"], ["batch", "--help"]):
        rc, out, err = sub(["-m", "vsagent.core.preparation.cli", *argv], cwd=ROOT)
        assert rc == 0 and "usage:" in out and err == "", (argv, rc, err)
        rc, out, err = sub(["-m", "vsagent", "--prepare", *argv], cwd=ROOT)
        assert rc == 0 and out.startswith("usage:") and err == "", (argv, rc, err)
    assert hashlib.sha256((ROOT / "vsagent.spec").read_bytes()).hexdigest()
    rc, out, err = sub([], cwd=ROOT, code=(
        "import sys\n"
        "sys.modules['rdkit']=None\n"
        "import vsagent.core.preparation.ligand as lig\n"
        "import vsagent.core.preparation.conversion as conv\n"
        "from vsagent.core.preparation.types import DependencyError\n"
        "conv.dependency_status=lambda: conv.DependencyReport(rdkit=conv.DependencyStatus('rdkit',False,reason='simulated'),meeko=conv.DependencyStatus('meeko',False),obabel=conv.DependencyStatus('obabel',False))\n"
        "r=conv.dependency_status()\n"
        "assert not r.rdkit.ok and r.rdkit.ok is False\n"
        "print(r.rdkit.reason, r.missing())\n"))
    assert rc == 0 and "rdkit" in out, (rc, out, err)
    rc, out, err = sub(["-m", "vsagent", "--prepare", "ligand", "prepare", str(ROOT / "tests/fixtures/ligands.smi")], cwd=ROOT)
    assert rc != 0 and json_out(out).get("status") != "ok", (rc, out[:300], err[-200:])


def test_compute_worker_dispatch_before_ui():
    code = (
        "import sys, types\n"
        "sentinel=types.ModuleType('vsagent.core.agent.compute.worker')\n"
        "sentinel.main=lambda args: (print(repr(args)), 17)[1]\n"
        "sys.modules[sentinel.__name__]=sentinel\n"
        "class Blocker:\n"
        "    def find_spec(self,n,p,t):\n"
        "        assert not n.startswith(('textual','vsagent.app','vsagent.core.agent.domain.jobs')), n\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "import vsagent.__main__ as m\n"
        "sys.argv=[m.__name__, '--compute-worker', 'j.json']\n"
        "try: m.main()\n"
        "except SystemExit as e: assert e.code == 17, e.code\n"
        "else: raise AssertionError('worker 未分流')\n"
    )
    rc, out, err = sub([], code=code, cwd=ROOT)
    assert rc == 0 and "['j.json']" in out, (rc, out, err)


def test_cli_without_source_tree():
    with tempfile.TemporaryDirectory(prefix="pr02c-site-") as d:
        base = Path(d)
        site = base / "installed"
        (site / "vsagent/core").mkdir(parents=True)
        for rel in ("__init__.py", "__main__.py", "core/__init__.py"):
            shutil.copy2(ROOT / "vsagent" / rel, site / "vsagent" / rel)
        shutil.copytree(ROOT / "vsagent/core/preparation", site / "vsagent/core/preparation", ignore=shutil.ignore_patterns("__pycache__"))
        (base / "home").mkdir()
        env = {"PYTHONPATH": str(site), "HOME": str(base / "home")}
        rc, out, err = sub(["-m", "vsagent", "--prepare", "--help"], cwd=base, env=env)
        assert rc == 0 and "usage:" in out and err == "", (rc, err)
        rc, out, err = sub([], code="import vsagent.core.preparation.cli as c; print(c.__file__)", cwd=base, env=env)
        assert rc == 0 and Path(out.strip()).is_relative_to(site) and err == "", (rc, out, err)
        rc, out, err = sub(["-m", "vsagent", "--prepare", "ligand", "read", str(base / "none.csv")], cwd=base, env=env)
        assert rc == 2 and json_out(out)["status"] == "input_error" and err, (rc, out, err)


def test_real_service_read_partial_and_output_protection():
    with tempfile.TemporaryDirectory(prefix="pr02c-real-") as d:
        base = Path(d)
        (base / "home").mkdir()
        (base / "good.csv").write_text("id,name,smiles,pchembl_value,unit\nA,a,CCO,7,u\nB,b,CCCC,8,u\n", encoding="utf-8")
        (base / "bad.csv").write_text("id,name,smiles,pchembl_value,unit\nA,a,CCO,bad,u\nB,b,CCCC,8,u\n", encoding="utf-8")
        inherited = os.environ.get("PYTHONPATH", "")
        env = {"HOME": str(base / "home"),
               "PYTHONPATH": str(ROOT) + (os.pathsep + inherited if inherited else "")}
        def run(*args):
            rc, out, err = sub(["-m", "vsagent.core.preparation.cli", *args], cwd=base, env=env)
            return rc, json_out(out), err
        rc, payload, err = run("ligand", "read", str(base / "good.csv"))
        assert rc == 0 and err == "" and payload["counts"]["raw"] == 2 and payload["counts"]["accepted"] == 2, (rc, err, payload)
        assert payload["records"][0]["smiles"] == "CCO"
        rc, payload, err = run("ligand", "read", str(base / "bad.csv"))
        assert rc == 1 and payload["counts"]["raw"] == 2 and payload["counts"]["invalid"] == 1 and payload["issues"][0]["reason"] == "non_finite_number", (rc, payload)
        assert {r["status"] for r in payload["records"]} == {"accepted", "invalid"}
        rc, payload, err = run("ligand", "read", str(base / "none.csv"))
        assert rc == 2 and payload["status"] == "input_error" and "不存在" in payload["message"]
        (base / "bad.pdb").write_text("HETATM", encoding="utf-8")
        rc, payload, err = run("receptor", str(base / "bad.pdb"))
        assert rc == 2 and payload["status"] == "input_error", (rc, payload)
        assert not list((base / "home").iterdir())
        (base / "existing.csv").write_bytes(b"sentinel")
        rc, payload, err = run("ligand", "dedupe", str(base / "good.csv"), "--output", str(base / "existing.csv"))
        assert rc == 0 and (base / "existing.csv").read_bytes() == b"sentinel" and payload["files"][0]["path"] != str(base / "existing.csv"), (rc, payload.get("files"), err)


def test_batch_stub_status_and_forwarding():
    from vsagent.core.preparation import cli
    parser = cli.build_parser()
    parsed = parser.parse_args(
        ["batch", "status", "--workdir", "w", "--output-root", "out", "--workers", "2"]
    )
    assert parsed.action == "status" and parsed.output == Path("out") and parsed.jobs == 2
    assert parser.parse_args(["batch", "resume", "src", "--work-dir", "w"]).action == "resume"
    with tempfile.TemporaryDirectory(prefix="pr02c-batch-stub-") as d:
        base = Path(d)
        secret = "tok-stub-secret"
        attempt = {
            "attempt_id": "att-1", "status": "paused", "authorization": secret,
            "counts": {"failed": 0, "prepared": 1},
            "records": [{"id": "a", "status": "ok"}],
        }
        services = {
            "batch_load_attempt": lambda work: dict(attempt),
            "batch_read_progress": lambda work: {"done": 1, "total": 2},
        }
        out, err = io.StringIO(), io.StringIO()
        rc = cli.run_cli(
            ["batch", "status", "--workdir", str(base)], services=services,
            stdout=out, stderr=err,
        )
        payload = json_out(out.getvalue())
        assert rc == 1 and payload["status"] == "partial" and payload["exists"] is True, payload
        assert payload["attempt"]["authorization"] == "[redacted]"
        assert payload["progress"] == {"done": 1, "total": 2}
        assert secret not in out.getvalue() and err.getvalue() == ""

        seen = []
        def stub(argv):
            seen.append(list(argv))
            return 0, {"event": "finished", "counts": {"failed": 0, "prepared": 1}}
        services["batch_main"] = stub
        for action, argv, want_continue in (
            ("prepare", ["--authorization", "fresh-token"], ""),
            ("resume", ["--authorization", "fresh-token"], "att-1"),
        ):
            out = io.StringIO()
            rc = cli.run_cli(
                ["batch", action, str(base / "src"), "--workdir", str(base / "work"),
                 *argv], services=services, stdout=out, stderr=io.StringIO(),
            )
            payload = json_out(out.getvalue())
            assert rc == 0 and payload["status"] == "ok", (action, rc, payload)
            assert "--authorization" in seen[-1] and "fresh-token" in seen[-1]
            assert "fresh-token" not in out.getvalue()
            if want_continue:
                assert "--continue-attempt" in seen[-1] and want_continue in seen[-1]


def test_batch_real_status_redacts_authorization():
    from vsagent.core.preparation import batch, cli
    with tempfile.TemporaryDirectory(prefix="pr02c-batch-status-") as d:
        work = Path(d) / "work"
        work.mkdir()
        secret = "tok-real-secret"
        batch.write_attempt(work, {
            "attempt_id": "att-real", "status": "done", "authorization": secret,
            "counts": {"prepared": 1, "failed": 0},
            "records": [{"id": "a", "status": "ok"}],
        })
        batch.write_progress(work, {"done": 1, "total": 1})
        out, err = io.StringIO(), io.StringIO()
        rc = cli.run_cli(["batch", "status", "--workdir", str(work)], stdout=out, stderr=err)
        payload = json_out(out.getvalue())
        assert rc == 0 and payload["status"] == "ok", (rc, payload)
        assert payload["attempt"]["attempt_id"] == "att-real"
        assert payload["attempt"]["authorization"] == "[redacted]"
        assert payload["counts"]["prepared"] == 1 and payload["progress"]["done"] == 1
        assert secret not in out.getvalue()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
