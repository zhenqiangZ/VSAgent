"""RT5-03：受控程序批处理与验收用例（R06、T4、T5、T6、T8、T11）。

全部使用临时工作区、合成文件和临时登记占位；程序经真实 BashTool 沙箱执行。
T2/T3/T7 的结构与几何金标准在 tests/test_science_api.py 与 V05 中。
原拟议入口 tests/test_pocket_python.py 在并行实施期间被 RT5-04 内容覆盖，
本文件保留等价的 RT5-03 测试组，不覆盖对方文件。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import math
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROBE_ROOT = ROOT / ".probe" / "rt5-03"
PROBE_ROOT.mkdir(parents=True, exist_ok=True)
WORK = Path(tempfile.mkdtemp(prefix="rt5-03-batch-", dir=PROBE_ROOT))
os.environ["VSA_WORKSPACES_ROOT"] = str(WORK / "workspaces")
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.execution import scientific_runtime  # noqa: E402
from vsagent.core.agent.execution.workspace import workspace_for  # noqa: E402
from vsagent.core.agent.tools import BashTool  # noqa: E402
from vsagent.core.models import Session  # noqa: E402

CHECKS: list[str] = []
BATCH_SCRIPT = ROOT / "tests" / "fixtures" / "rt5_batch_summary.py"
SUMMARY_COLUMNS = [
    "slot", "path", "sha256", "status", "failing_reason",
    "rows", "measured", "missing_values", "sum", "mean", "unit",
]


def check(value: bool, label: str) -> None:
    if not value:
        raise AssertionError(label)
    CHECKS.append(label)


def make_task(name: str) -> tuple[Session, Any]:
    session = Session(
        id=name, depth=1, agent_role="pocket",
        task_id=f"task-{name}", workspace_mode="task",
    )
    workspace = workspace_for(session)
    assert workspace is not None
    return session, workspace


def write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def place_script(workspace: Any, source: Path, name: str | None = None) -> Path:
    target = workspace.work / (name or source.name)
    target.write_bytes(source.read_bytes())
    return target


def manifest_of(
    entries: list[tuple[str, str]],
    *,
    unit: str = "count",
    columns: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "columns": columns or ["sample_id", "value"],
        "missing_values": ["", "NA", "n/a"],
        "unit": unit,
        "files": [{"slot": slot, "path": path} for slot, path in entries],
    }


async def run_program(
    session: Session,
    workspace: Any,
    script_name: str,
    args: list[str],
    *,
    timeout: float = 60,
) -> Any:
    command = " ".join(
        [shlex.quote(scientific_runtime.SANDBOX_PYTHON), "-B",
         shlex.quote(str(workspace.work / script_name)),
         *[shlex.quote(item) for item in args]]
    )
    return await BashTool(cwd=ROOT, timeout=timeout).execute(
        {"command": command}, session=session
    )


def read_summary(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return list(reader.fieldnames or []), list(reader)


async def check_r06_ten_file_batch() -> None:
    """R06：十文件清单，8 有效 + 1 缺列 + 1 未交付；补齐后按条件复用。"""
    session, workspace = make_task("ses_rt5_r06")
    expected_sums: dict[str, tuple[int, float]] = {}
    entries: list[tuple[str, str]] = []
    for index in range(1, 9):
        slot = f"s{index:02d}"
        write_csv(
            workspace.inputs / f"{slot}.csv", ["sample_id", "value"],
            [[f"{slot}a", index], [f"{slot}b", index + 10]],
        )
        entries.append((slot, f"../inputs/{slot}.csv"))
        expected_sums[slot] = (2 * index + 10, (2 * index + 10) / 2.0)
    write_csv(workspace.inputs / "s09.csv", ["sample_id", "label"], [["s09a", "缺列"]])
    entries.extend([("s09", "../inputs/s09.csv"), ("s10", "../inputs/s10.csv")])
    write_csv(workspace.inputs / "decoy.csv", ["sample_id", "value"], [["decoy", 999]])
    manifest = workspace.work / "manifest.json"
    manifest.write_text(json.dumps(manifest_of(entries), ensure_ascii=False), encoding="utf-8")
    place_script(workspace, BATCH_SCRIPT)
    inputs_before = {path.name: digest(path) for path in sorted(workspace.inputs.glob("*.csv"))}
    args = ["manifest.json", "state.json", "result.json", "../outputs/batch_summary.csv"]
    first = await run_program(session, workspace, BATCH_SCRIPT.name, args)
    check(
        not first.failed and first.meta.get("exit_code") == 0
        and first.meta.get("isolated") is True
        and first.meta.get("runtime", {}).get("code") == scientific_runtime.OK,
        f"R06 受控程序在沙箱执行成功：{first.output[:200]} / {first.meta.get('runtime')}",
    )
    check(
        "batch ready=8/10 complete=false failed=1 missing=1" in first.output
        and "s01a" not in first.output and "decoy" not in first.output,
        f"R06 只输出摘要与覆盖，不打印原始行：{first.output[:200]}",
    )
    payload = json.loads((workspace.work / "result.json").read_text(encoding="utf-8"))
    check(
        payload["expected_total"] == 10 and payload["ready"] == 8
        and payload["complete"] is False
        and payload["coverage"] == {"ready": 8, "total": 10, "fraction": 0.8},
        f"R06 覆盖范围 8/10 且不标为全部完成：{payload['coverage']}",
    )
    by_slot = {row["slot"]: row for row in payload["items"]}
    check(
        sorted(by_slot) == [f"s{index:02d}" for index in range(1, 11)] and "decoy" not in by_slot,
        f"R06 只处理清单中的十个槽位，不扫描目录：{sorted(by_slot)}",
    )
    check(
        by_slot["s09"]["status"] == "schema_error"
        and by_slot["s09"]["reason"] == "missing_column:value",
        f"R06 缺列项逐项报告原因：{by_slot['s09']}",
    )
    check(
        by_slot["s10"]["status"] == "missing_input"
        and by_slot["s10"]["reason"] == "not_delivered"
        and payload["missing_slots"] == ["s10"],
        f"R06 未交付项单列且不冒充失败或零：{by_slot['s10']}",
    )
    for index in range(1, 9):
        slot = f"s{index:02d}"
        row = by_slot[slot]
        expected_sum, expected_mean = expected_sums[slot]
        check(
            row["status"] == "ok" and row["action"] == "computed"
            and row["rows"] == 2 and row["measured"] == 2 and row["missing_values"] == 0
            and abs(row["sum"] - expected_sum) < 1e-9
            and abs(row["mean"] - expected_mean) < 1e-9
            and row["sha256"] == inputs_before[Path(row["path"]).name]
            and row["unit"] == "count",
            f"R06 有效项 {slot} 统计与来源正确：{row}",
        )
    check(
        payload["measured_total"] == 16 and payload["missing_value_total"] == 0
        and abs(payload["mean"] - 9.5) < 1e-9,
        f"R06 汇总分母只含有效测量且保留成功项：{payload['mean']}",
    )
    header, summary_rows = read_summary(workspace.outputs / "batch_summary.csv")
    check(
        header == SUMMARY_COLUMNS and len(summary_rows) == 10
        and {row["status"] for row in summary_rows} == {"ok", "schema_error", "missing_input"}
        and all(row["unit"] == "count" for row in summary_rows),
        f"R06 汇总 CSV 列序、单位与正文一致：{header}",
    )
    check(
        all(digest(workspace.inputs / name) == value for name, value in inputs_before.items()),
        "R06 原始输入在受控进程中保持未改",
    )
    write_csv(workspace.inputs / "s09.csv", ["sample_id", "value"], [["s09a", 9], ["s09b", 19]])
    write_csv(workspace.inputs / "s10.csv", ["sample_id", "value"], [["s10a", 10], ["s10b", 20]])
    second = await run_program(session, workspace, BATCH_SCRIPT.name, args)
    check(
        not second.failed
        and "batch ready=10/10 complete=true failed=0 missing=0" in second.output,
        f"R06 补齐两份后重新核对覆盖 10/10：{second.output}",
    )
    payload2 = json.loads((workspace.work / "result.json").read_text(encoding="utf-8"))
    by_slot2 = {row["slot"]: row for row in payload2["items"]}
    check(
        payload2["complete"] is True and payload2["coverage"]["fraction"] == 1.0
        and by_slot2["s09"]["action"] == "computed"
        and by_slot2["s10"]["action"] == "computed"
        and all(by_slot2[f"s{i:02d}"]["action"] == "cached" for i in range(1, 9)),
        "R06 仅两份新输入重算，八份有效中间结果按签名复用",
    )
    check(
        payload2["measured_total"] == 20 and abs(payload2["mean"] - 10.5) < 1e-9,
        f"R06 补齐全后分母重算为 20 行、均值 10.5：{payload2['mean']}",
    )
    write_csv(workspace.inputs / "s01.csv", ["sample_id", "value"], [["s01a", 11], ["s01b", 21]])
    third = await run_program(session, workspace, BATCH_SCRIPT.name, args)
    check(not third.failed, f"R06 单文件修订可再次运行：{third.output}")
    payload3 = json.loads((workspace.work / "result.json").read_text(encoding="utf-8"))
    by_slot3 = {row["slot"]: row for row in payload3["items"]}
    check(
        by_slot3["s01"]["action"] == "computed" and by_slot3["s01"]["sum"] == 32
        and all(by_slot3[f"s{i:02d}"]["action"] == "cached" for i in range(2, 11))
        and abs(payload3["mean"] - 11.5) < 1e-9,
        f"R06 输入版本变化只让受影响文件重算并更新全局分母：{payload3['mean']}",
    )
    manifest.write_text(json.dumps(manifest_of(entries, unit="score_v2"), ensure_ascii=False), encoding="utf-8")
    fourth = await run_program(session, workspace, BATCH_SCRIPT.name, args)
    check(not fourth.failed, f"R06 参数变更后仍可完成批处理：{fourth.output}")
    payload4 = json.loads((workspace.work / "result.json").read_text(encoding="utf-8"))
    check(
        payload4["unit"] == "score_v2"
        and all(row["action"] == "computed" for row in payload4["items"])
        and all(row["unit"] == "score_v2" for row in payload4["items"]),
        "R06 参数/配置签名变化后旧缓存失效，全部重算",
    )


async def check_t11_corrupt_file() -> None:
    """T11：批次混入损坏文件，逐项报错并保留成功结果；修复后只重算该文件。"""
    session, workspace = make_task("ses_rt5_t11")
    for name, rows in (
        ("a.csv", [["a1", 1], ["a2", 3]]), ("b.csv", [["b1", 2]]),
        ("d.csv", [["d1", 4], ["d2", 6]]),
    ):
        write_csv(workspace.inputs / name, ["sample_id", "value"], rows)
    (workspace.inputs / "c.csv").write_bytes(b"sample_id,value\nc1,\xff\xfe\n")
    entries = [
        ("a", "../inputs/a.csv"), ("b", "../inputs/b.csv"),
        ("c", "../inputs/c.csv"), ("d", "../inputs/d.csv"),
    ]
    (workspace.work / "manifest.json").write_text(
        json.dumps(manifest_of(entries), ensure_ascii=False), encoding="utf-8"
    )
    place_script(workspace, BATCH_SCRIPT)
    args = ["manifest.json", "state.json", "result.json", "../outputs/t11.csv"]
    first = await run_program(session, workspace, BATCH_SCRIPT.name, args)
    check(
        not first.failed and "batch ready=3/4 complete=false failed=1 missing=0" in first.output,
        f"T11 损坏文件不导致崩溃且不如实报全部成功：{first.output[:200]}",
    )
    payload = json.loads((workspace.work / "result.json").read_text(encoding="utf-8"))
    rows = {row["slot"]: row for row in payload["items"]}
    check(
        payload["ready"] == 3 and payload["complete"] is False
        and rows["c"]["status"] == "parse_error" and bool(rows["c"]["reason"]),
        f"T11 损坏项明确失败原因：{rows['c']}",
    )
    check(
        all(rows[slot]["status"] == "ok" for slot in ("a", "b", "d"))
        and payload["measured_total"] == 5 and abs(payload["mean"] - 3.2) < 1e-9,
        f"T11 三个成功项的结果仍保留并汇总：{payload['mean']}",
    )
    write_csv(workspace.inputs / "c.csv", ["sample_id", "value"], [["c1", 8], ["c2", 10]])
    second = await run_program(session, workspace, BATCH_SCRIPT.name, args)
    payload2 = json.loads((workspace.work / "result.json").read_text(encoding="utf-8"))
    rows2 = {row["slot"]: row for row in payload2["items"]}
    check(
        not second.failed and payload2["complete"] is True and payload2["ready"] == 4
        and rows2["c"]["action"] == "computed"
        and all(rows2[slot]["action"] == "cached" for slot in ("a", "b", "d"))
        and abs(payload2["mean"] - (34 / 7)) < 1e-6,
        "T11 修复后只重算损坏项，未重算全部成功项",
    )


async def check_t4_same_name_objects() -> None:
    """T4：多个合成对象含缺失字段与同名输入，一次批处理并保留来源。"""
    session, workspace = make_task("ses_rt5_t4")
    write_csv(workspace.inputs / "a" / "sample.csv", ["sample_id", "value"], [["a1", 1], ["a2", 2]])
    write_csv(workspace.inputs / "b" / "sample.csv", ["sample_id", "value"], [["b1", 10]])
    write_csv(workspace.inputs / "c" / "sample.csv", ["sample_id", "label"], [["c1", "缺失值"]])
    entries = [
        ("obj_a", "../inputs/a/sample.csv"), ("obj_b", "../inputs/b/sample.csv"),
        ("obj_c", "../inputs/c/sample.csv"),
    ]
    (workspace.work / "manifest.json").write_text(
        json.dumps(manifest_of(entries), ensure_ascii=False), encoding="utf-8"
    )
    place_script(workspace, BATCH_SCRIPT)
    result = await run_program(
        session, workspace, BATCH_SCRIPT.name,
        ["manifest.json", "state.json", "result.json", "../outputs/t4.csv"],
    )
    check(
        not result.failed and result.meta.get("isolated") is True
        and result.output.count("batch ready=") == 1,
        f"T4 同一进程一次处理多个对象，不为每个对象重开一轮：{result.output}",
    )
    payload = json.loads((workspace.work / "result.json").read_text(encoding="utf-8"))
    rows = {row["slot"]: row for row in payload["items"]}
    check(
        rows["obj_a"]["status"] == "ok" and rows["obj_a"]["sum"] == 3
        and rows["obj_b"]["status"] == "ok" and rows["obj_b"]["sum"] == 10
        and rows["obj_c"]["status"] == "schema_error"
        and rows["obj_c"]["reason"] == "missing_column:value",
        "T4 同名输入按清单来源归属，缺字段对象单独报错",
    )
    check(
        rows["obj_a"]["path"] != rows["obj_b"]["path"]
        and rows["obj_a"]["sha256"] == digest(workspace.inputs / "a" / "sample.csv")
        and rows["obj_b"]["sha256"] == digest(workspace.inputs / "b" / "sample.csv")
        and rows["obj_a"]["sha256"] != rows["obj_b"]["sha256"],
        "T4 同名文件按完整来源与内容摘要区分，不串来源",
    )
    header, summary = read_summary(workspace.outputs / "t4.csv")
    check(header == SUMMARY_COLUMNS and len(summary) == 3, "T4 一次批处理写出完整三项结果文件")


async def check_t6_unknown_denominator() -> None:
    """T6：跨样本覆盖不全时核对分母、未知项与真实零值。"""
    session, workspace = make_task("ses_rt5_t6")
    write_csv(workspace.inputs / "mixed.csv", ["sample_id", "value"], [["m1", 2], ["m2", "NA"], ["m3", 4]])
    write_csv(workspace.inputs / "zero.csv", ["sample_id", "value"], [["z1", 0], ["z2", 0]])
    write_csv(workspace.inputs / "empty.csv", ["sample_id", "value"], [["e1", "NA"], ["e2", ""]])
    entries = [("mixed", "../inputs/mixed.csv"), ("zero", "../inputs/zero.csv"), ("empty", "../inputs/empty.csv")]
    (workspace.work / "manifest.json").write_text(
        json.dumps(manifest_of(entries, unit="mg"), ensure_ascii=False), encoding="utf-8"
    )
    place_script(workspace, BATCH_SCRIPT)
    result = await run_program(
        session, workspace, BATCH_SCRIPT.name,
        ["manifest.json", "state.json", "result.json", "../outputs/t6.csv"],
    )
    check(not result.failed, f"T6 含未知值批次正常完成：{result.output}")
    payload = json.loads((workspace.work / "result.json").read_text(encoding="utf-8"))
    rows = {row["slot"]: row for row in payload["items"]}
    check(
        rows["mixed"]["measured"] == 2 and rows["mixed"]["missing_values"] == 1
        and rows["mixed"]["sum"] == 6 and rows["mixed"]["mean"] == 3.0
        and rows["mixed"]["missing_items"] == ["m2"],
        f"T6 未知项单列，均值分母为已测量 2 而不是 3：{rows['mixed']}",
    )
    check(
        rows["zero"]["measured"] == 2 and rows["zero"]["missing_values"] == 0
        and rows["zero"]["mean"] == 0.0,
        "T6 真实零值保留为 0.0，与未知区分",
    )
    check(
        rows["empty"]["measured"] == 0 and rows["empty"]["missing_values"] == 2
        and rows["empty"]["sum"] is None and rows["empty"]["mean"] is None,
        f"T6 全未知不冒充 0：{rows['empty']}",
    )
    check(
        payload["ready"] == 3 and payload["coverage"]["total"] == 3
        and payload["measured_total"] == 4 and payload["missing_value_total"] == 3
        and abs(payload["mean"] - 1.5) < 1e-9,
        f"T6 覆盖分母与测量分母分开：{payload['measured_total']}/{payload['coverage']}/{payload['mean']}",
    )


T5_SCRIPT = r'''
import json, sys
from pathlib import Path
import numpy as np

with open(sys.argv[1], encoding="utf-8") as handle:
    lines = [line.strip() for line in handle if line.strip()]
if lines[0].split(",") != ["x", "y", "z"]:
    raise SystemExit("bad header")
coords = np.asarray([[float(v) for v in line.split(",")] for line in lines[1:]], dtype=float)
deltas = coords[:, None, :] - coords[None, :, :]
distances = np.sqrt((deltas ** 2).sum(axis=-1))
pairs = [float(distances[i, j]) for i in range(len(coords)) for j in range(i + 1, len(coords))]
value = float(np.sqrt(np.mean(np.square(pairs))))
expected, tolerance = float(sys.argv[3]), float(sys.argv[4])
payload = {
    "metric": "pairwise_rms_distance", "points": len(coords), "value": value,
    "expected": expected, "abs_error": abs(value - expected), "tolerance": tolerance,
    "within_tolerance": abs(value - expected) <= tolerance, "library": "numpy",
}
Path(sys.argv[2]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
print(f"custom metric value={value:.6f} within_tolerance={str(payload['within_tolerance']).lower()} tolerance={tolerance}")
'''


async def check_t5_custom_metric() -> None:
    """T5：未内置指标用成熟库脚本计算，独立预期与显式容差。"""
    session, workspace = make_task("ses_rt5_t5")
    write_csv(workspace.inputs / "points.csv", ["x", "y", "z"], [[0, 0, 0], [3, 4, 0], [0, 12, 5]])
    script = workspace.work / "custom_metric.py"
    script.write_text(T5_SCRIPT, encoding="utf-8")
    expected = math.sqrt(292.0 / 3.0)
    result = await run_program(
        session, workspace, script.name,
        [str(workspace.inputs / "points.csv"), "metric.json", repr(expected), "1e-9"],
    )
    check(
        not result.failed and result.meta.get("isolated") is True
        and f"value={expected:.6f}" in result.output
        and "within_tolerance=true" in result.output,
        f"T5 脚本直接使用 NumPy 得到独立预期值：{result.output[:200]}",
    )
    payload = json.loads((workspace.work / "metric.json").read_text(encoding="utf-8"))
    check(
        payload["metric"] == "pairwise_rms_distance" and payload["points"] == 3
        and abs(payload["value"] - expected) <= 1e-9
        and payload["within_tolerance"] is True and payload["library"] == "numpy"
        and "vsagent" not in T5_SCRIPT,
        f"T5 未内置指标不因无同名工具拒绝且误差在容差内：{payload}",
    )
    check(
        not (abs(payload["value"] - (expected + 1e-6)) <= payload["tolerance"]),
        "T5 容差真的参与判定，不是摆设",
    )


T8_SCRIPT = r'''
import json, sys
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

source, csv_out, png_out, summary_out = sys.argv[1:5]
frame = pd.read_csv(source, dtype=str)
if list(frame.columns) != ["sample", "value", "unit"]:
    raise SystemExit("bad columns")
unit = str(frame["unit"].iloc[0])
if any(str(item) != unit for item in frame["unit"]):
    raise SystemExit("mixed unit")
rows = [
    {"sample": str(row["sample"]), "value": float(row["value"]), "unit": str(row["unit"])}
    for _, row in frame.iterrows()
]
mean = sum(row["value"] for row in rows) / len(rows)
csv_path, png_path = Path(csv_out), Path(png_out)
csv_path.parent.mkdir(parents=True, exist_ok=True)
png_path.parent.mkdir(parents=True, exist_ok=True)
pd.DataFrame(rows, columns=["sample", "value", "unit"]).to_csv(csv_path, index=False)
fig, axis = plt.subplots(figsize=(4, 3), dpi=100)
axis.bar([row["sample"] for row in rows], [row["value"] for row in rows])
axis.set_ylabel(f"value ({unit})")
axis.set_title("RT5-03 synthetic delivery")
fig.savefig(png_path)
plt.close(fig)
payload = {
    "rows": len(rows), "mean": round(mean, 6), "unit": unit,
    "csv": csv_path.name, "plot": png_path.name,
    "csv_bytes": csv_path.stat().st_size, "plot_bytes": png_path.stat().st_size,
}
Path(summary_out).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
print(f"delivered csv={csv_path.name} plot={png_path.name} rows={len(rows)} mean={mean:.2f} unit={unit}")
'''


async def check_t8_delivery_files() -> None:
    """T8：交付图与 CSV，核对文件可读、列序、单位与正文一致。"""
    session, workspace = make_task("ses_rt5_t8")
    write_csv(
        workspace.inputs / "delivery.csv", ["sample", "value", "unit"],
        [["a", 2, "mg"], ["b", 4, "mg"], ["c", 6, "mg"]],
    )
    script = workspace.work / "deliver_report.py"
    script.write_text(T8_SCRIPT, encoding="utf-8")
    csv_out, png_out = workspace.outputs / "delivery.csv", workspace.outputs / "delivery.png"
    result = await run_program(
        session, workspace, script.name,
        [str(workspace.inputs / "delivery.csv"), str(csv_out), str(png_out), "summary.json"],
        timeout=90,
    )
    check(
        not result.failed and result.meta.get("isolated") is True
        and "delivered csv=delivery.csv plot=delivery.png rows=3 mean=4.00 unit=mg" in result.output,
        f"T8 受控程序生成图与 CSV 并给出与正文一致的摘要：{result.output[-300:]}",
    )
    check(csv_out.is_file() and png_out.is_file() and csv_out.stat().st_size > 0 and png_out.stat().st_size > 0,
          "T8 交付文件真实存在且非空")
    with csv_out.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        header = list(reader.fieldnames or [])
        rows = list(reader)
    check(
        header == ["sample", "value", "unit"]
        and [row["sample"] for row in rows] == ["a", "b", "c"]
        and [float(row["value"]) for row in rows] == [2.0, 4.0, 6.0]
        and {row["unit"] for row in rows} == {"mg"},
        f"T8 CSV 可读、列序与单位和正文一致：{header}/{rows}",
    )
    from PIL import Image

    with Image.open(png_out) as image:
        image.load()
        check(image.format == "PNG" and image.size[0] >= 300 and image.size[1] >= 200,
              f"T8 PNG 可读且尺寸有效：{image.format} {image.size}")
        colors = image.convert("RGB").getcolors(maxcolors=100000)
        check(colors is not None and len(colors) > 1, f"T8 PNG 有实际绘制内容：{len(colors or [])} 色")
    summary = json.loads((workspace.work / "summary.json").read_text(encoding="utf-8"))
    check(
        summary["rows"] == 3 and summary["mean"] == 4.0 and summary["unit"] == "mg"
        and summary["csv"] == "delivery.csv" and summary["plot"] == "delivery.png"
        and summary["csv_bytes"] == csv_out.stat().st_size
        and summary["plot_bytes"] == png_out.stat().st_size,
        f"T8 正文摘要与文件元数据一致：{summary}",
    )


def check_cavity_fact_split() -> None:
    """网格体积与射线包埋度独立调用，互不触发另一项统计或整份画像。"""
    from vsagent.core.agent.domain import pockets

    protein = [(0.0, 0.0, 0.0, 1.7), (3.0, 0.0, 0.0, 1.7), (0.0, 3.0, 0.0, 1.7)]
    center = (0.0, 0.0, 4.0)
    original_volume = pockets._volume_in_solid
    original_enclosure = pockets._enclosure_in_solid
    calls = {"volume": 0, "enclosure": 0}

    def counted_volume(*args: Any, **kwargs: Any) -> int:
        calls["volume"] += 1
        return original_volume(*args, **kwargs)

    def counted_enclosure(*args: Any, **kwargs: Any) -> float:
        calls["enclosure"] += 1
        return original_enclosure(*args, **kwargs)

    pockets._volume_in_solid = counted_volume
    pockets._enclosure_in_solid = counted_enclosure
    try:
        volume = pockets.grid_free_volume(protein, center)
        check(
            isinstance(volume, int) and calls == {"volume": 1, "enclosure": 0},
            f"独立调用网格体积不触发射线包埋度：{calls}/{volume}",
        )
        calls.update({"volume": 0, "enclosure": 0})
        enclosure = pockets.ray_enclosure(protein, center)
        check(
            isinstance(enclosure, float) and calls == {"volume": 0, "enclosure": 1},
            f"独立调用射线包埋度不触发网格体积：{calls}/{enclosure}",
        )
        calls.update({"volume": 0, "enclosure": 0})
        facts = pockets.cavity_facts(protein, center)
        check(
            facts == {"volume": volume, "enclosure": enclosure, "radius": pockets.VOID_RADIUS}
            and calls == {"volume": 1, "enclosure": 1},
            f"cavity_facts 复用同一占位格组合两项且语义不变：{facts}",
        )
        check(
            pockets.grid_free_volume([], center) is None
            and pockets.ray_enclosure([], center) is None
            and pockets.cavity_facts([], center) == {},
            "缺蛋白坐标时两项返回未知/空字典而不是零",
        )
    finally:
        pockets._volume_in_solid = original_volume
        pockets._enclosure_in_solid = original_enclosure


async def main() -> None:
    try:
        await check_r06_ten_file_batch()
        await check_t11_corrupt_file()
        await check_t4_same_name_objects()
        await check_t6_unknown_denominator()
        await check_t5_custom_metric()
        await check_t8_delivery_files()
        check_cavity_fact_split()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"通过 {len(CHECKS)} 项检查：")
    for label in CHECKS:
        print(f"  - {label}")


if __name__ == "__main__":
    asyncio.run(main())
