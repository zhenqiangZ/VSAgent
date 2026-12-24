"""RT5-03 受控批处理程序（测试夹具，不进入产品规则或工具表）。

从显式输入清单逐项校验、计算并收集异常；同一输入版本 + 脚本/参数签名命中时复用
单项中间结果。不扫描目录，不把缺失值当 0，不把失败项计入成功覆盖。
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_missing(value: object, tokens: set[str]) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    text = str(value).strip()
    return text == "" or text.casefold() in tokens


def validate_and_measure(
    path: Path, columns: list[str], missing_tokens: set[str]
) -> dict:
    raw = path.read_bytes()
    sha = digest_bytes(raw)
    try:
        frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    except Exception as error:
        return {
            "status": "parse_error",
            "reason": f"{type(error).__name__}: {error}",
            "sha256": sha,
            "rows": 0,
            "measured": 0,
            "missing_values": 0,
            "sum": None,
            "mean": None,
        }
    present = [str(name) for name in frame.columns]
    missing_columns = [name for name in columns if name not in present]
    if missing_columns:
        return {
            "status": "schema_error",
            "reason": "missing_column:" + ",".join(missing_columns),
            "sha256": sha,
            "rows": int(len(frame)),
            "measured": 0,
            "missing_values": int(len(frame)),
            "sum": None,
            "mean": None,
        }
    if present != columns:
        return {
            "status": "schema_error",
            "reason": "column_order:" + ",".join(present),
            "sha256": sha,
            "rows": int(len(frame)),
            "measured": 0,
            "missing_values": int(len(frame)),
            "sum": None,
            "mean": None,
        }
    values = frame[columns[1]].tolist()
    numeric: list[float] = []
    missing_positions: list[str] = []
    for index, value in enumerate(values):
        if is_missing(value, missing_tokens):
            missing_positions.append(str(frame.iloc[index][columns[0]]))
            continue
        try:
            number = float(str(value).strip())
        except ValueError:
            missing_positions.append(str(frame.iloc[index][columns[0]]))
            continue
        if not math.isfinite(number):
            missing_positions.append(str(frame.iloc[index][columns[0]]))
            continue
        numeric.append(number)
    total = float(np.sum(numeric)) if numeric else None
    mean = float(np.mean(numeric)) if numeric else None
    return {
        "status": "ok",
        "reason": "unknown_values" if missing_positions else "",
        "sha256": sha,
        "rows": int(len(frame)),
        "measured": len(numeric),
        "missing_values": len(missing_positions),
        "missing_items": missing_positions,
        "sum": round(total, 6) if total is not None else None,
        "mean": round(mean, 6) if mean is not None else None,
    }


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print("usage: rt5_batch_summary.py manifest.json state.json result.json summary.csv")
        return 2
    manifest_path, state_path, result_path, summary_path = (Path(item) for item in argv[1:])
    manifest = load_json(manifest_path)
    if manifest.get("schema_version") != 1:
        print("BAD_MANIFEST")
        return 2
    columns = [str(item) for item in manifest.get("columns") or []]
    if len(columns) != 2:
        print("BAD_COLUMNS")
        return 2
    missing_tokens = {
        str(item).strip().casefold() for item in manifest.get("missing_values") or []
    }
    unit = str(manifest.get("unit") or "")
    files = [dict(item) for item in manifest.get("files") or [] if isinstance(item, dict)]
    script_digest = digest_bytes(Path(__file__).read_bytes())
    config_payload = json.dumps(
        {"columns": columns, "missing_values": sorted(missing_tokens), "unit": unit},
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    signature = digest_bytes(script_digest.encode("ascii") + config_payload)
    previous = load_json(state_path)
    cached_items = (
        dict(previous.get("items") or {})
        if previous.get("signature") == signature
        else {}
    )
    next_items: dict[str, dict] = {}
    rows: list[dict] = []
    for entry in files:
        slot = str(entry.get("slot") or "")
        raw_path = str(entry.get("path") or "")
        workspace_root = Path.cwd().resolve().parent
        target = Path(raw_path)
        if not target.is_absolute():
            target = (Path.cwd() / target).resolve()
        base_row = {
            "slot": slot,
            "path": raw_path,
            "sha256": "",
            "status": "ok",
            "action": "",
            "reason": "",
            "rows": 0,
            "measured": 0,
            "missing_values": 0,
            "sum": None,
            "mean": None,
            "unit": unit,
        }
        if (
            not base_row["slot"]
            or not raw_path
            or Path(raw_path).is_absolute()
            or not target.is_relative_to(workspace_root)
            or target.is_symlink()
        ):
            base_row.update(status="manifest_error", action="invalid", reason="invalid_entry")
            rows.append(base_row)
            continue
        if not target.is_file():
            base_row.update(status="missing_input", action="missing", reason="not_delivered")
            rows.append(base_row)
            continue
        data = target.read_bytes()
        sha = digest_bytes(data)
        cached = cached_items.get(slot)
        if (
            isinstance(cached, dict)
            and cached.get("sha256") == sha
            and cached.get("path") == raw_path
            and isinstance(cached.get("result"), dict)
            and cached["result"].get("status") == "ok"
        ):
            result = dict(cached["result"])
            action = "cached"
        else:
            result = validate_and_measure(target, columns, missing_tokens)
            action = "computed"
        base_row.update(dict(result))
        base_row["status"] = result["status"]
        base_row["reason"] = result["reason"]
        base_row["action"] = action
        base_row["sha256"] = sha
        base_row["unit"] = unit
        if result.get("status") == "ok":
            next_items[slot] = {"path": raw_path, "sha256": sha, "result": dict(result)}
        rows.append(base_row)

    ok_rows = [row for row in rows if row["status"] == "ok"]
    failed_rows = [
        row for row in rows if row["status"] not in {"ok", "missing_input"}
    ]
    total = len(files)
    ready = len(ok_rows)
    measured_total = sum(int(row["measured"]) for row in ok_rows)
    missing_value_total = sum(int(row["missing_values"]) for row in ok_rows)
    numeric_total = sum(float(row["sum"]) for row in ok_rows if row["sum"] is not None)
    overall_mean = round(numeric_total / measured_total, 6) if measured_total else None
    result_payload = {
        "schema_version": 1,
        "config_signature": signature,
        "script_sha256": script_digest,
        "unit": unit,
        "expected_total": total,
        "ready": ready,
        "complete": total > 0 and ready == total,
        "coverage": {
            "ready": ready,
            "total": total,
            "fraction": round(ready / total, 4) if total else 0.0,
        },
        "measured_total": measured_total,
        "missing_value_total": missing_value_total,
        "mean": overall_mean,
        "failed_slots": [
            {"slot": row["slot"], "status": row["status"], "reason": row["reason"]}
            for row in failed_rows
        ],
        "missing_slots": [
            row["slot"] for row in rows if row["status"] == "missing_input"
        ],
        "items": rows,
    }
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(result_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"signature": signature, "items": next_items}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    summary_columns = [
        "slot", "path", "sha256", "status", "failing_reason",
        "rows", "measured", "missing_values", "sum", "mean", "unit",
    ]
    summary_rows = []
    for row in rows:
        summary_rows.append({
            "slot": row["slot"],
            "path": row["path"],
            "sha256": row["sha256"],
            "status": row["status"],
            "failing_reason": row["reason"],
            "rows": row["rows"],
            "measured": row["measured"],
            "missing_values": row["missing_values"],
            "sum": row["sum"],
            "mean": row["mean"],
            "unit": row["unit"],
        })
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(summary_rows, columns=summary_columns).to_csv(summary_path, index=False)
    print(
        f"batch ready={ready}/{total} complete={str(result_payload['complete']).lower()} "
        f"failed={len(result_payload['failed_slots'])} missing={len(result_payload['missing_slots'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
