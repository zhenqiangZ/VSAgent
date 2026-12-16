from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import hashlib
import json
import math
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from textual.app import App, ComposeResult  # noqa: E402

from vsagent.core.agent.state.topics import topic_views  # noqa: E402
from vsagent.core.models import Session  # noqa: E402
from vsagent.core.session_manager import SessionManager, default_state_path  # noqa: E402
from vsagent.widgets.messages_pane import MessagesPane  # noqa: E402


def metrics(values: list[float]) -> dict:
    if not values:
        return {"samples": 0, "p50_ms": None, "p95_ms": None}
    ordered = sorted(values)
    return {
        "samples": len(values),
        "p50_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
        "max_ms": round(ordered[-1], 3),
    }


def elapsed(start: float) -> float:
    return (time.perf_counter() - start) * 1000


_COMPARISON_METRICS = (
    ("initial_load_ms", ("initial_load_ms",), "ms"),
    ("cached_load.p50_ms", ("cached_load", "p50_ms"), "ms"),
    ("cached_load.p95_ms", ("cached_load", "p95_ms"), "ms"),
    ("topic_projection.p50_ms", ("topic_projection", "p50_ms"), "ms"),
    ("topic_projection.p95_ms", ("topic_projection", "p95_ms"), "ms"),
    ("pane.rebuild.call.p50_ms", ("headless_pane", "rebuild_call", "p50_ms"), "ms"),
    ("pane.rebuild.call.p95_ms", ("headless_pane", "rebuild_call", "p95_ms"), "ms"),
    ("pane.rebuild.settle.p50_ms", ("headless_pane", "rebuild_settle", "p50_ms"), "ms"),
    ("pane.rebuild.settle.p95_ms", ("headless_pane", "rebuild_settle", "p95_ms"), "ms"),
    ("pane.rebuild.p50_ms", ("headless_pane", "rebuild_to_idle", "p50_ms"), "ms"),
    ("pane.rebuild.p95_ms", ("headless_pane", "rebuild_to_idle", "p95_ms"), "ms"),
    ("pane.rebuild.max_ms", ("headless_pane", "rebuild_to_idle", "max_ms"), "ms"),
    ("pane.refresh.call.p50_ms", ("headless_pane", "topic_refresh_call", "p50_ms"), "ms"),
    ("pane.refresh.call.p95_ms", ("headless_pane", "topic_refresh_call", "p95_ms"), "ms"),
    ("pane.refresh.settle.p50_ms", ("headless_pane", "topic_refresh_settle", "p50_ms"), "ms"),
    ("pane.refresh.settle.p95_ms", ("headless_pane", "topic_refresh_settle", "p95_ms"), "ms"),
    ("pane.refresh.p50_ms", ("headless_pane", "topic_refresh_to_idle", "p50_ms"), "ms"),
    ("pane.refresh.p95_ms", ("headless_pane", "topic_refresh_to_idle", "p95_ms"), "ms"),
    ("pane.refresh.max_ms", ("headless_pane", "topic_refresh_to_idle", "max_ms"), "ms"),
    ("pane.scroll.call.p50_ms", ("headless_pane", "scroll_call", "p50_ms"), "ms"),
    ("pane.scroll.call.p95_ms", ("headless_pane", "scroll_call", "p95_ms"), "ms"),
    ("pane.scroll.settle.p50_ms", ("headless_pane", "scroll_settle", "p50_ms"), "ms"),
    ("pane.scroll.settle.p95_ms", ("headless_pane", "scroll_settle", "p95_ms"), "ms"),
    ("pane.scroll.p50_ms", ("headless_pane", "scroll_to_idle", "p50_ms"), "ms"),
    ("pane.scroll.p95_ms", ("headless_pane", "scroll_to_idle", "p95_ms"), "ms"),
    ("pane.scroll.max_ms", ("headless_pane", "scroll_to_idle", "max_ms"), "ms"),
    ("pane.mounted_messages", ("headless_pane", "mounted_messages"), "count"),
    ("pane.mounted_widgets", ("headless_pane", "mounted_widgets"), "count"),
)


def _at_path(payload: dict, path: tuple[str, ...]):
    value = payload
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def compare_payloads(baseline: dict, current: dict) -> dict:
    """Compare benchmark outputs; lower latency and fewer mounted widgets are better."""
    rows = []
    for name, path, unit in _COMPARISON_METRICS:
        before = _at_path(baseline, path)
        after = _at_path(current, path)
        if not isinstance(before, (int, float)) or not isinstance(after, (int, float)):
            continue
        delta = after - before
        improvement = ((before - after) / before * 100) if before > 0 else None
        rows.append({
            "metric": name,
            "unit": unit,
            "baseline": before,
            "current": after,
            "delta": round(delta, 3),
            "improvement_percent": round(improvement, 2) if improvement is not None else None,
        })
    warnings = []
    for key in ("session", "messages", "parts", "events", "terminal_size", "repeats", "state_fingerprint"):
        before = baseline.get(key)
        after = current.get(key)
        if before is not None and after is not None and before != after:
            warnings.append(f"{key} 不一致")
    for key in ("python", "platform"):
        before = _at_path(baseline, ("environment", key))
        after = _at_path(current, ("environment", key))
        if before is not None and after is not None and before != after:
            warnings.append(f"environment.{key} 不一致")
    if baseline.get("state_changed_during_run") or current.get("state_changed_during_run"):
        warnings.append("基线或本次测量期间状态文件发生变化")

    return {
        "baseline_label": baseline.get("label", "baseline"),
        "current_label": current.get("label", "current"),
        "baseline_revision": baseline.get("source_revision"),
        "current_revision": current.get("source_revision"),
        "comparable": not warnings,
        "warnings": warnings,
        "lower_is_better": True,
        "metrics": rows,
    }


class BenchApp(App):
    def compose(self) -> ComposeResult:
        self.pane = MessagesPane()
        yield self.pane


async def measure_pane(session: Session, width: int, height: int, repeats: int) -> dict:
    app = BenchApp()
    rebuild_call: list[float] = []
    rebuild_settle: list[float] = []
    refresh_call: list[float] = []
    refresh_settle: list[float] = []
    scroll_call: list[float] = []
    scroll_settle: list[float] = []
    rebuild_total: list[float] = []
    refresh_total: list[float] = []
    scroll_total: list[float] = []
    async with app.run_test(size=(width, height)) as pilot:
        await pilot.pause()
        # Warm up CSS and component caches; do not include the first build in steady-state samples.
        app.pane.rebuild(session.messages, session)
        await pilot.pause()
        for _ in range(repeats):
            started = time.perf_counter()
            app.pane.rebuild(session.messages, session)
            call_ms = elapsed(started)
            rebuild_call.append(call_ms)
            started = time.perf_counter()
            await pilot.pause()
            settle_ms = elapsed(started)
            rebuild_settle.append(settle_ms)
            rebuild_total.append(call_ms + settle_ms)

            started = time.perf_counter()
            app.pane.refresh_topics()
            call_ms = elapsed(started)
            refresh_call.append(call_ms)
            started = time.perf_counter()
            await pilot.pause()
            settle_ms = elapsed(started)
            refresh_settle.append(settle_ms)
            refresh_total.append(call_ms + settle_ms)

            if app.pane.max_scroll_y > 1:
                started = time.perf_counter()
                app.pane.scroll_to(
                    y=max(0, app.pane.scroll_y - 5), animate=False, immediate=True
                )
                call_ms = elapsed(started)
                scroll_call.append(call_ms)
                started = time.perf_counter()
                await pilot.pause()
                settle_ms = elapsed(started)
                scroll_settle.append(settle_ms)
                scroll_total.append(call_ms + settle_ms)
        mounted = len(app.pane._message_views)
        part_views = list(app.pane._part_views.values())
        widgets = len(app.pane.query("*"))
    return {
        "rebuild_call": metrics(rebuild_call),
        "rebuild_settle": metrics(rebuild_settle),
        "rebuild_to_idle": metrics(rebuild_total),
        "topic_refresh_call": metrics(refresh_call),
        "topic_refresh_settle": metrics(refresh_settle),
        "topic_refresh_to_idle": metrics(refresh_total),
        "scroll_call": metrics(scroll_call),
        "scroll_settle": metrics(scroll_settle),
        "scroll_to_idle": metrics(scroll_total),
        "mounted_messages": mounted,
        "mounted_parts": len(part_views),
        "part_views_by_class": dict(Counter(type(view).__name__ for view in part_views)),
        "mounted_widgets": widgets,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="使用真实历史会话测量消息区与状态读取性能")
    parser.add_argument("--state", type=Path, default=default_state_path())
    parser.add_argument("--session", default="", help="不指定时选择消息 Part 最多的会话")
    parser.add_argument("--width", type=int, default=120)
    parser.add_argument("--height", type=int, default=40)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--label", default="current", help="本次测量标签，例如 main 或 optimized")
    parser.add_argument("--output", type=Path, help="将本次 JSON 结果写入文件")
    parser.add_argument("--compare", type=Path, help="与此前保存的基准 JSON 对比")
    args = parser.parse_args()
    if args.repeats < 1 or args.width < 40 or args.height < 10:
        parser.error("重复次数至少为 1，界面至少为 40×10")
    started = time.perf_counter()
    manager = SessionManager(args.state)
    if not manager.load_from_toml():
        parser.error("状态文件不存在")
    cold = elapsed(started)
    state_fingerprint_before = hashlib.sha256(args.state.read_bytes()).hexdigest()
    if args.session:
        session = manager.get_session(args.session)
    else:
        session = max(
            manager.list_sessions(),
            key=lambda item: sum(len(message.parts) for message in item.messages),
            default=None,
        )
    if session is None or not session.messages:
        parser.error("没有可测量的历史会话")
    reads: list[float] = []
    projections: list[float] = []
    for _ in range(args.repeats):
        started = time.perf_counter()
        reader = SessionManager(args.state)
        if not reader.load_from_toml():
            raise RuntimeError("状态文件在测试期间消失")
        reads.append(elapsed(started))
        started = time.perf_counter()
        topic_views(session, running=False)
        projections.append(elapsed(started))
    state_fingerprint_after = hashlib.sha256(args.state.read_bytes()).hexdigest()
    parts = [part for message in session.messages for part in message.parts]
    try:
        source_revision = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        source_revision = None
    payload = {
        "label": args.label,
        "source_revision": source_revision,
        "repeats": args.repeats,
        "state_fingerprint": state_fingerprint_after,
        "state_changed_during_run": state_fingerprint_before != state_fingerprint_after,
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "session": session.id,
        "messages": len(session.messages),
        "parts": len(parts),
        "parts_by_type": dict(Counter(part.type.value for part in parts)),
        "events": len(session.events),
        "terminal_size": [args.width, args.height],
        "initial_load_ms": round(cold, 3),
        "cached_load": metrics(reads),
        "topic_projection": metrics(projections),
        "headless_pane": asyncio.run(measure_pane(session, args.width, args.height, args.repeats)),
    }
    if args.compare:
        try:
            baseline = json.loads(args.compare.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            parser.error(f"无法读取比较基准 {args.compare}: {error}")
        if not isinstance(baseline, dict):
            parser.error(f"比较基准不是 JSON 对象：{args.compare}")
        payload["comparison"] = compare_payloads(baseline, payload)

    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    # 只输出计数与时间，避免把工具正文和科研数据写进评测报告。
    print(rendered)


if __name__ == "__main__":
    main()
