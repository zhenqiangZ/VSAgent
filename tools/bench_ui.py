from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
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
    }


def elapsed(start: float) -> float:
    return (time.perf_counter() - start) * 1000


class BenchApp(App):
    def compose(self) -> ComposeResult:
        self.pane = MessagesPane()
        yield self.pane


async def measure_pane(session: Session, width: int, height: int, repeats: int) -> dict:
    app = BenchApp()
    rebuild: list[float] = []
    refresh: list[float] = []
    scroll: list[float] = []
    async with app.run_test(size=(width, height)) as pilot:
        await pilot.pause()
        for _ in range(repeats):
            started = time.perf_counter()
            app.pane.rebuild(session.messages, session)
            await pilot.pause()
            rebuild.append(elapsed(started))
            started = time.perf_counter()
            app.pane.refresh_topics()
            await pilot.pause()
            refresh.append(elapsed(started))
            if app.pane.max_scroll_y > 1:
                started = time.perf_counter()
                app.pane.scroll_to(
                    y=max(0, app.pane.scroll_y - 5), animate=False, immediate=True
                )
                await pilot.pause()
                scroll.append(elapsed(started))
        mounted = len(app.pane._message_views)
        widgets = len(app.pane.query("*"))
    return {
        "rebuild_to_idle": metrics(rebuild),
        "topic_refresh_to_idle": metrics(refresh),
        "scroll_to_idle": metrics(scroll),
        "mounted_messages": mounted,
        "mounted_widgets": widgets,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="使用真实历史会话测量消息区与状态读取性能")
    parser.add_argument("--state", type=Path, default=default_state_path())
    parser.add_argument("--session", default="", help="不指定时选择消息 Part 最多的会话")
    parser.add_argument("--width", type=int, default=120)
    parser.add_argument("--height", type=int, default=40)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1 or args.width < 40 or args.height < 10:
        parser.error("重复次数至少为 1，界面至少为 40×10")
    started = time.perf_counter()
    manager = SessionManager(args.state)
    if not manager.load_from_toml():
        parser.error("状态文件不存在")
    cold = elapsed(started)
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
    payload = {
        "session": session.id,
        "messages": len(session.messages),
        "parts": sum(len(message.parts) for message in session.messages),
        "events": len(session.events),
        "terminal_size": [args.width, args.height],
        "initial_load_ms": round(cold, 3),
        "cached_load": metrics(reads),
        "topic_projection": metrics(projections),
        "headless_pane": asyncio.run(measure_pane(session, args.width, args.height, args.repeats)),
    }
    # 只输出计数与时间，避免把工具正文和科研数据写进评测报告。
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
