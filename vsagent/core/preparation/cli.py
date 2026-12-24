"""VSAgent 制备 CLI：保留真实服务处理，不在此复制科学或批处理算法。

stdout 一条可解析 JSON 摘要，诊断写 stderr。0 完整成功，1 部分完成或输入数据
无效，2 命令行参数错误，3 缺依赖或所需服务未交付，4 执行失败。
help 不导入 UI、科学后端，也不探测作业目录。
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import inspect
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

OK, PARTIAL, USAGE, DEPENDENCY, ERROR = 0, 1, 2, 3, 4
SCHEMA = "vsagent.preparation.cli/1"


class _Usage(Exception):
    pass


class _Unavailable(Exception):
    pass


class _Partial(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _Usage(message)


def _jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: _jsonable(getattr(value, field.name)) for field in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "as_dict"):
        return _jsonable(value.as_dict())
    return str(value)


_SECRET_KEYS = {"authorization", "access_token", "api_key", "password", "secret", "token"}


def _redact_secrets(value: Any) -> Any:
    """命令行摘要不得回显授权凭据；状态查询仍保留其余可核验字段。"""
    if isinstance(value, Mapping):
        return {
            str(key): (
                "[redacted]"
                if str(key).lower() in _SECRET_KEYS
                else _redact_secrets(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_secrets(item) for item in value]
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=os.environ.get("VSA_CLI_PROG", "VSAgent --prepare"),
                     description="独立制备入口。help 不启动 UI；结果是 stdout 中的 JSON 摘要。",
                     epilog="退出码：0 成功；1 部分完成；2 参数错误；3 缺少依赖；4 执行失败。")
    commands = parser.add_subparsers(dest="operation", metavar="COMMAND")
    receptor = commands.add_parser("receptor", help="只读受体结构，不删原子或改文件")
    receptor.add_argument("source", type=Path)
    receptor.add_argument("--format", help="pdb/cif/mmcif；缺省按后缀")
    ligand = commands.add_parser("ligand", help="只读配体、去重或准备一批配体")
    ligand.add_argument("action", choices=("read", "dedupe", "prepare"))
    ligand.add_argument("source", type=Path)
    ligand.add_argument("--format", help="csv/tsv/smi/sdf")
    ligand.add_argument("--output", type=Path, help="dedupe 输出记录；prepare 输出小批 JSON")
    ligand.add_argument("--seed", type=int, default=42, help="0 表示随机")
    convert = commands.add_parser("convert", help="转换一份 PDB 并核验输出")
    convert.add_argument("source", type=Path)
    convert.add_argument("--route", choices=("auto", "meeko", "obabel"), default="auto")
    convert.add_argument("--workdir", type=Path, required=True)
    convert.add_argument("--output", type=Path, help="必须在独立工作目录内")
    batch_parser = commands.add_parser("batch", help="调用 02A 批服务开始、恢复或查询")
    batch_parser.add_argument("action", choices=("prepare", "ingest", "resume", "status"))
    batch_parser.add_argument("source", type=Path, nargs="?")
    batch_parser.add_argument("--workdir", "--work-dir", dest="workdir", type=Path, required=True)
    batch_parser.add_argument("--output", "--output-root", dest="output", type=Path)
    batch_parser.add_argument("--jobs", "--workers", dest="jobs", type=int, default=1)
    batch_parser.add_argument("--name", default="")
    batch_parser.add_argument("--offset", type=int)
    batch_parser.add_argument("--limit", type=int)
    batch_parser.add_argument("--obabel", default="")
    batch_parser.add_argument("--authorization", default="")
    batch_parser.add_argument("--continue-attempt", dest="continue_attempt", default="")
    return parser


def _default_services() -> dict[str, Any]:
    """按需加载已交接的服务；无 UI、科学顶层导入或源码树兜底路径。"""
    def lazy(module: str, name: str) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            try:
                target = getattr(importlib.import_module(f".{module}", __package__), name)
            except (ImportError, AttributeError) as error:
                if isinstance(error, ModuleNotFoundError) and not (
                        error.name == f"{__package__}.{module}" or (error.name or "").startswith(f"{__package__}.{module}.")):
                    raise
                raise _Unavailable(f"服务 {module}.{name} 未提供：{error}") from error
            return target(*args, **kwargs)
        call.__name__ = name
        return call
    return {
        "read_ligand_records": lazy("io", "read_ligand_records"),
        "dedupe_records": lazy("curation", "dedupe_records"),
        "standardize_molecule": lazy("ligand", "standardize_molecule"),
        "prepare_molecule": lazy("ligand", "prepare_molecule"),
        
        "write_ligands": lazy("io", "write_ligands"),
        "read_structure": lazy("io", "read_structure"),
        "convert_pdb": lazy("conversion", "convert_pdb"),
        "pdbqt_problem": lazy("conversion", "pdbqt_problem"),
    }


def _invoke(services: Mapping[str, Any], name: str, **params: Any) -> Any:
    """依据真实签名调用，已注入替身不需要猜；拒绝不认识和缺失的必填项。"""
    target = services.get(name)
    if target is None:
        raise _Unavailable(f"服务 {name} 未交接")
    sig = inspect.signature(target)
    for key in params:
        if key in sig.parameters:
            continue
        if not any(p.kind is p.VAR_KEYWORD for p in sig.parameters.values()):
            raise TypeError(f"{name} 不接受参数 {key}")
    for key, p in sig.parameters.items():
        if (p.default is inspect.Parameter.empty and key not in params
                and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)):
            raise TypeError(f"{name} 缺少必填参数 {key}")
    out = target(**params)
    if inspect.isawaitable(out):
        raise TypeError(f"{name} 是异步接口，本 CLl 尚未接入")
    return out


def _unchanged(source: Path, provenance: Mapping[str, Any]) -> None:
    expected = provenance.get("raw_sha256")
    if expected and hashlib.sha256(source.read_bytes()).hexdigest() != expected:
        raise _Partial("读取后输入文件发生变化，未继续处理或写出")


def _check_output(source: Path, output: Path) -> None:
    if output.resolve() == source.resolve():
        raise _Usage("输出不能指向输入文件")


def _write_new(path: Path, text: str) -> None:
    """不覆盖已有文件；写到同一次调用的临时文件，回读一致才原子链接。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        raise _Partial(f"输出已存在，未覆盖：{path}")
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent), text=True)
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if temp.read_text(encoding="utf-8") != text:
            raise OSError(f"回读不一致：{path}")
        try:
            os.link(temp, path)
        except FileExistsError as error:
            raise _Partial(f"输出已存在，未覆盖：{path}") from error
    finally:
        if temp.exists():
            temp.unlink()


def _ligand(args: argparse.Namespace, services: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    source = args.source.resolve()
    read = _invoke(services, "read_ligand_records", source=args.source, format=args.format)
    provenance = dict(read.get("provenance", {})) if isinstance(read, Mapping) else dict(read.provenance)
    _unchanged(source, provenance)
    records = read.get("records", []) if isinstance(read, Mapping) else read.records
    issues = read.get("issues", []) if isinstance(read, Mapping) else read.issues
    counts = read.get("counts", {}) if isinstance(read, Mapping) else read.counts
    files = read.get("files", []) if isinstance(read, Mapping) else read.files
    if isinstance(read, Mapping):
        raw = [dict(r) for r in records]
        records = [{"status": item.get("status", "accepted"), **item} for item in raw]
    else:
        raw = None
    no_raw = None
    if args.action != "read" and args.output is not None:
        _check_output(source, args.output)
    if args.action == "dedupe":
        if args.output is None:
            raise _Usage("dedupe 需要 --output；未指定则不写出记录")
        merged_records = list(_invoke(services, "dedupe_records", records=records))
        records = merged_records
        counts = {**dict(counts), "duplicate": sum("重复" in record.flags for record in merged_records),
                  "flagged": sum(bool(record.flags) for record in merged_records), "excluded": 0}
        written = _invoke(services, "write_ligands", records=records, path=args.output)
        files = written.files
        counts.update({"derived": written.counts.get("derived", 0)})
    elif args.action == "prepare":
        # 单步清洗 + 已验收的标准组合；失败逐条记录，不中断其它记录，不静默写入坏项。
        produced, failed = [], []
        for record in (records if isinstance(read, Mapping) else read.records):
            rec_smiles = record.get("smiles", "") if isinstance(record, Mapping) else record.smiles
            rec_ok = record.get("status", "accepted") == "accepted" if isinstance(record, Mapping) else record.ok
            rec_id = record.get("source_id", "") if isinstance(record, Mapping) else record.source_id
            if not rec_ok:
                failed.append({"source_id": rec_id, "reason": record.get("reason", "") if isinstance(record, Mapping) else record.reason})
                continue
            try:
                cleaned = _invoke(services, "standardize_molecule", raw=rec_smiles)
                mol = _invoke(services, "prepare_molecule", cleaned=cleaned, seed=args.seed)
                problem = _invoke(services, "pdbqt_problem", text=mol.pdbqt)
                if problem:
                    raise ValueError(problem)
                produced.append({"source_id": rec_id, "status": "ok", "smiles": cleaned.smiles,
                                 "pdbqt": mol.pdbqt, "heavy_atoms": mol.heavy_atoms,
                                 "forcefield": mol.forcefield})
            except Exception as error:
                if type(error).__name__ == "DependencyError":
                    raise
                failed.append({"source_id": rec_id, "reason": str(error),
                               "error": type(error).__name__})
        raw = [dict(r) for r in records] if isinstance(read, Mapping) else [r.as_dict() for r in read.records]
        if args.output is not None and produced:
            _unchanged(source, provenance)
            _write_new(args.output, json.dumps(produced, ensure_ascii=False, indent=2) + "\n")
            files = [{"path": str(args.output), "kind": "ligands", "records": len(produced),
                      "sha256": hashlib.sha256(args.output.read_bytes()).hexdigest()}]
        elif args.output is not None:
            files = []
        counts = {**dict(counts), "derived": len(produced), "failed": len(failed)}
        issues = [*[i if isinstance(i, Mapping) else i.as_dict() for i in issues], *failed]
        records = produced
    summary: dict[str, Any] = {
        "schema": SCHEMA, "operation": "ligand", "status": read.get("status", "ok") if isinstance(read, Mapping) else "ok",
        "records": _jsonable(records), "issues": _jsonable(issues), "counts": dict(counts),
        "files": _jsonable(files), "provenance": provenance,
    }
    if args.action != "read":
        summary["raw_records"] = _jsonable(raw if raw is not None else [r.as_dict() for r in read.records])
        summary["provenance"] = {"read": provenance}
    basis = records if isinstance(read, Mapping) else read.records
    records_bad = any((r.get("status", "accepted") != "accepted") if isinstance(r, Mapping) else not r.ok for r in basis)
    if issues or records_bad or (args.output is not None and not files):
        summary["status"] = "partial"
    return summary, code_for(summary)


def _convert(args: argparse.Namespace, services: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    work, source = args.workdir.resolve(), args.source.resolve()
    if work == source or source.is_relative_to(work):
        raise _Usage("--workdir 不能包含输入文件，请指定独立工作目录")
    if args.output is not None:
        output = args.output.resolve()
        if not output.is_relative_to(work) or output == source:
            raise _Usage("--output 必须在独立工作目录内且不等于输入")
    result = _invoke(services, "convert_pdb", path=args.source, workdir=args.workdir, route=args.route)
    problem = _invoke(services, "pdbqt_problem", text=result.pdbqt)
    if problem:
        raise _Partial(f"转换产物不可用：{problem}")
    files: list[dict[str, Any]] = []
    if args.output is not None:
        thread = hashlib.sha256(result.pdbqt.encode("utf-8")).hexdigest()
        _write_new(args.output, result.pdbqt)
        files = [{"path": str(args.output), "kind": "pdbqt", "sha256": thread}]
    summary: dict[str, Any] = {"schema": SCHEMA, "operation": "convert", "status": "ok",
                              "records": [], "issues": [], **_jsonable(result), "files": files,
                              "provenance": {"input": str(source), "route": result.route}}
    if result.quality != "normal":
        summary["status"] = "partial"
    return summary, code_for(summary)


def _batch(
    args: argparse.Namespace, services: Mapping[str, Any] | None = None
) -> tuple[dict[str, Any], int]:
    """调用 02A 批服务；实际执行与恢复只走 P.batch，不复制目录处理逻辑。"""
    injected = dict(services or {})
    cache: dict[str, Any] = {}

    def mod() -> Any:
        if "m" not in cache:
            try:
                cache["m"] = importlib.import_module(".batch", __package__)
            except ModuleNotFoundError as error:
                raise _Unavailable(f"02A 批服务尚未交付：{error}") from error
        return cache["m"]

    def call(name: str, *args: Any, default: Any = None) -> Any:
        target = injected.get(f"batch_{name}") or injected.get(name) or getattr(mod(), name, None)
        if not callable(target):
            return default
        try:
            return target(*args)
        except (OSError, ValueError):
            return default

    work = args.workdir.expanduser().resolve()
    if args.action == "status":
        attempt = call("load_attempt", work, default=None)
        if not isinstance(attempt, Mapping) or not attempt:
            raise _Usage("没有可查询的 02A 尝试记录；先运行 batch ingest")
        progress = call("read_progress", work, default={}) or {}
        clean = _redact_secrets(dict(attempt))
        counts = dict(clean.get("counts") or {})
        raw_status = str(clean.get("status") or "")
        if raw_status in ("done", "completed"):
            status = "partial" if int(counts.get("failed", 0) or 0) else "ok"
        elif raw_status in ("paused", "cancelled", "partial"):
            status = "partial"
        elif raw_status in ("failed", "error"):
            status = "failed"
        else:
            status = "ok"
        payload = {
            "schema": SCHEMA, "operation": "batch", "action": "status",
            "status": status, "exists": True, "attempt": clean,
            "progress": _redact_secrets(dict(progress)) if isinstance(progress, Mapping) else progress,
            "records": _redact_secrets(clean.get("records") or []),
            "issues": _redact_secrets(clean.get("issues") or []),
            "counts": counts, "files": [], "provenance": {"work_dir": str(work)},
        }
        return payload, code_for(payload)

    if args.source is None:
        raise _Usage(f"batch {args.action} 需要 source")
    if args.jobs < 1:
        raise _Usage("--jobs 必须是正整数")
    source = args.source.expanduser().resolve()
    out_root = (args.output or (work / "outputs")).expanduser().resolve()
    try:
        if out_root == source or source.is_relative_to(out_root):
            raise _Usage("--output 不得是源目录或包含源目录")
    except ValueError:
        pass
    name = args.name.strip() or source.name
    continue_attempt = args.continue_attempt.strip()
    if args.action == "resume" and not continue_attempt:
        previous = call("load_attempt", work, default={}) or {}
        continue_attempt = str(previous.get("attempt_id") or "") if isinstance(previous, Mapping) else ""
    if args.action == "resume" and not continue_attempt:
        raise _Usage("没有可恢复的 02A 尝试；不创建第二套 resume")
    batch_args = [
        "--source", str(source), "--work-dir", str(work), "--name", name,
        "--output-root", str(out_root), "--workers", str(args.jobs),
    ]
    if args.offset is not None:
        batch_args += ["--offset", str(args.offset)]
    if args.limit is not None:
        batch_args += ["--limit", str(args.limit)]
    if args.obabel:
        batch_args += ["--obabel", str(args.obabel)]
    if args.authorization:
        batch_args += ["--authorization", args.authorization]
    if continue_attempt:
        batch_args += ["--continue-attempt", continue_attempt]

    events: list[dict[str, Any]] = []
    stdout_text = stderr_text = ""
    process_code = ERROR
    stub = injected.get("batch_main") or injected.get("main")
    if callable(stub):
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            try:
                result = stub(batch_args)
            except SystemExit as error:
                result = error.code if isinstance(error.code, int) else ERROR
        stdout_text = captured.getvalue()
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], int):
            process_code = result[0]
            if isinstance(result[1], Mapping):
                events = [dict(result[1])]
        elif isinstance(result, Mapping):
            process_code = int(result.get("process_code", 0))
            events = [dict(result)]
        elif isinstance(result, int):
            process_code = result
        else:
            process_code = 0
    elif getattr(sys, "frozen", False):
        main_fn = getattr(mod(), "main", None)
        if not callable(main_fn):
            raise _Unavailable("02A 未交接 batch.main")
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            try:
                process_code = int(main_fn(batch_args))
            except SystemExit as error:
                process_code = error.code if isinstance(error.code, int) else ERROR
        stdout_text = captured.getvalue()
    else:
        done = subprocess.run(
            [sys.executable, "-m", "vsagent.core.preparation.batch", *batch_args],
            capture_output=True, text=True,
        )
        process_code, stdout_text, stderr_text = done.returncode, done.stdout, done.stderr

    if not events and stdout_text:
        for line in stdout_text.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                events.append(item)
    final = events[-1] if events else {}
    event = str(final.get("event") or "")
    final_counts = final.get("counts") if isinstance(final.get("counts"), Mapping) else {}
    if stderr_text and process_code == 0:
        raise _Partial("批服务有诊断，不能认作完整成功：" + stderr_text[-1800:])
    if process_code == 0 and event == "finished":
        failed = int(final_counts.get("failed", 0) or 0)
        status = "partial" if failed or final.get("issues") else "ok"
    elif process_code == DEPENDENCY or event == "environment_blocked":
        status = "dependency_missing"
    elif process_code in (USAGE, 7) or event in ("rejected", "invalid", "resume_rejected"):
        status = "usage"
    elif process_code in (5, 6) or event in ("paused", "cancelled"):
        status = "partial"
    else:
        status = "failed"

    state = call("load_attempt", work, default={}) or {}
    state = _redact_secrets(dict(state)) if isinstance(state, Mapping) else {}
    payload: dict[str, Any] = {
        "schema": SCHEMA, "operation": "batch", "action": args.action,
        "status": status, "attempt": final, "events": events,
        "process_code": process_code, "command": ["batch", args.action, str(source)],
        "records": _redact_secrets(state.get("records") or []),
        "issues": _redact_secrets(final.get("issues") or []),
        "counts": dict(state.get("counts") or final_counts), "files": _redact_secrets(final.get("files") or []),
        "provenance": {"work_dir": str(work), "source": str(source)},
    }
    if stderr_text:
        payload["diagnostic"] = stderr_text[-4000:]
    if event == "resume_rejected":
        payload["reason"] = final.get("reason", "")
    if state:
        payload["state"] = state
    return payload, code_for(payload)
def run(args: argparse.Namespace, services: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    op = args.operation
    if op == "receptor":
        result = _invoke(services, "read_structure", source=args.source, format=args.format)
        summary = {"schema": SCHEMA, "operation": "receptor", "status": "ok",
                   "records": _jsonable(result.records), "issues": _jsonable(result.issues),
                   "counts": dict(result.counts), "provenance": dict(result.provenance), "files": []}
        if result.issues or result.status not in ("ok", "accepted"):
            summary["status"] = "partial"
        return summary, code_for(summary)
    if op == "ligand":
        return _ligand(args, services)
    if op == "convert":
        return _convert(args, services)
    if op == "batch":
        return _batch(args, services)
    raise _Usage("需要 COMMAND，见 --help")


def code_for(summary: Mapping[str, Any]) -> int:
    """用整批结果而非单个操作成功决定退出码；未知状态不能冒充成功。"""
    if summary.get("operation") == "batch":
        status = summary.get("status")
        if status in ("ok", "completed"):
            counts = summary.get("counts")
            if isinstance(counts, Mapping) and counts.get("failed", 0) != 0:
                return PARTIAL
            return OK
        if status in ("partial", "nonzero", "timeout", "cancelled"):
            return PARTIAL
        if status in ("dependency_missing", "missing_dependency"):
            return DEPENDENCY
        if status in ("usage", "input_error"):
            return USAGE
        return ERROR
    counts = summary.get("counts") if isinstance(summary, Mapping) else None
    if summary.get("cancelled") is True or summary.get("environment_blocked") is True:
        return PARTIAL
    if summary.get("partial") is True or summary.get("needs_attention") or summary.get("issues"):
        return PARTIAL
    if isinstance(counts, Mapping) and counts.get("failed", 0) != 0:
        return PARTIAL
    counts = summary.get("counts") if isinstance(summary, Mapping) else None
    if isinstance(counts, Mapping) and counts.get("prepared", 0) != 0:
        records = summary.get("records")
        if isinstance(records, list) and records and all(r.get("status") == "ok" and r.get("quality_status") == "ok" for r in records):
            return OK
        return PARTIAL
    status = summary.get("status")
    if status in ("ok", "completed"):
        return OK
    if status in ("partial", "nonzero", "timeout", "cancelled"):
        return PARTIAL
    if status in ("dependency_missing", "missing_dependency"):
        return DEPENDENCY
    if status in ("usage", "input_error"):
        return USAGE
    return ERROR


def run_cli(argv: Sequence[str] | None = None, *, services: Mapping[str, Any] | None = None,
            stdout: Any = None, stderr: Any = None) -> int:
    out, err = stdout or sys.stdout, stderr or sys.stderr
    try:
        args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
        if args.operation is None:
            raise _Usage("需要 COMMAND，见 --help")
        summary, code = run(args, _default_services() if services is None else services)
    except _Usage as error:
        summary, code = {"status": "usage", "message": str(error)}, USAGE
    except _Unavailable as error:
        summary, code = {"status": "dependency_missing", "message": str(error)}, DEPENDENCY
    except _Partial as error:
        summary, code = {"status": "partial", "message": str(error)}, PARTIAL
    except Exception as error:
        if type(error).__name__ == "DependencyError":
            status, code = "dependency_missing", DEPENDENCY
        elif isinstance(error, (ValueError, TypeError, FileNotFoundError, PermissionError)):
            status, code = "input_error", USAGE
        else:
            status, code = "failed", ERROR
        summary = {"status": status, "message": str(error), "error": type(error).__name__}
        err.write(f"prepare: {status}: {error}\n")
    summary.setdefault("schema", SCHEMA)
    out.write(json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n")
    out.flush()
    return code


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
