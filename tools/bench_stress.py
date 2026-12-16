from __future__ import annotations

import argparse
import asyncio
import gc
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from textual.app import App, ComposeResult  # noqa: E402

from vsagent.core.session_manager import SessionManager  # noqa: E402
from vsagent.widgets.messages_pane import MAX_MOUNTED, MessagesPane  # noqa: E402


def rss_mb() -> float:
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 3)
    except OSError:
        return 0.0
    return 0.0


class PaneDemo(App):
    def compose(self) -> ComposeResult:
        self.pane = MessagesPane()
        yield self.pane


class Heartbeat:
    def __init__(self) -> None:
        self.max_lag_ms = 0.0
        self._phase_max_ms = 0.0
        self._task: asyncio.Task[None] | None = None
        self._stop = False
        self._suspended = False

    async def _run(self) -> None:
        last = time.perf_counter()
        while not self._stop:
            await asyncio.sleep(0.02)
            now = time.perf_counter()
            if self._suspended:
                last = now
                continue
            lag = max(0.0, (now - last - 0.02) * 1000.0)
            if lag > self.max_lag_ms:
                self.max_lag_ms = lag
            if lag > self._phase_max_ms:
                self._phase_max_ms = lag
            last = now

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def suspend(self) -> None:
        self._suspended = True

    def resume(self) -> None:
        self._suspended = False

    def take_phase(self) -> float:
        value = round(self._phase_max_ms, 3)
        self._phase_max_ms = 0.0
        return value

    async def stop(self) -> None:
        self._stop = True
        if self._task is not None:
            await self._task


def collect(heartbeat: Heartbeat, gc_times: list[float]) -> None:
    heartbeat.suspend()
    started = time.perf_counter()
    gc.collect()
    gc_times.append((time.perf_counter() - started) * 1000.0)
    heartbeat.resume()


async def settle(pilot, pane: MessagesPane, timeout: float = 5.0) -> None:
    started = time.perf_counter()
    while pane._loading and time.perf_counter() - started < timeout:
        await pilot.pause(0.02)
    await pilot.pause(0.05)


async def measure(args: argparse.Namespace) -> dict:
    manager = SessionManager(args.state)
    if not manager.load_from_toml():
        raise SystemExit(f"状态文件不存在或无法读取：{args.state}")
    if args.session:
        session = manager.get_session(args.session)
    else:
        session = max(
            manager.list_sessions(),
            key=lambda item: sum(len(message.parts) for message in item.messages),
            default=None,
        )
    if session is None:
        raise SystemExit("没有可测量的会话")
    parts = sum(len(message.parts) for message in session.messages)
    if parts < args.min_parts:
        raise SystemExit(f"会话只有 {parts} 个 Part，低于要求 {args.min_parts}")
    others = [
        item for item in manager.list_sessions() if item.id != session.id
    ]
    other = min(
        others,
        key=lambda item: sum(len(message.parts) for message in item.messages),
        default=None,
    )
    if other is None:
        raise SystemExit("没有第二个会话可用于切换测试")

    gc_times: list[float] = []
    gc.collect()
    rss_start = rss_mb()
    heartbeat = Heartbeat()
    heartbeat.start()
    try:
        app = PaneDemo()
        async with app.run_test(size=(args.width, args.height)) as pilot:
            await pilot.pause()
            pane = app.pane
            started = time.perf_counter()
            pane.rebuild(session.messages, session)
            rebuild_call_ms = (time.perf_counter() - started) * 1000.0
            await settle(pilot, pane)
            rebuild_ms = (time.perf_counter() - started) * 1000.0
            phase_lags: dict[str, float] = {"rebuild": heartbeat.take_phase()}
            collect(heartbeat, gc_times)
            rss_after_load = rss_mb()
            initial_start = pane._mounted_start
            initial_messages = pane._mounted_end - pane._mounted_start
            initial_widgets = len(pane.query("*"))

            scroll_times: list[float] = []
            scroll_starts: list[int] = []
            rss_scroll_cycles: list[float] = []
            for _ in range(args.scroll_rounds):
                started = time.perf_counter()
                pane.scroll_to(y=0, animate=False, immediate=True)
                await settle(pilot, pane)
                scroll_starts.append(pane._mounted_start)
                pane.scroll_to(
                    y=pane.max_scroll_y, animate=False, immediate=True
                )
                await settle(pilot, pane)
                scroll_times.append((time.perf_counter() - started) * 1000.0)
                collect(heartbeat, gc_times)
                rss_scroll_cycles.append(rss_mb())
            phase_lags["scroll"] = heartbeat.take_phase()
            rss_after_scroll = rss_scroll_cycles[-1] if rss_scroll_cycles else rss_mb()

            switch_times: list[float] = []
            rss_cycles: list[float] = []
            for _ in range(args.switch_cycles):
                started = time.perf_counter()
                pane.rebuild(other.messages, other)
                await settle(pilot, pane)
                pane.rebuild(session.messages, session)
                await settle(pilot, pane)
                switch_times.append((time.perf_counter() - started) * 1000.0)
                collect(heartbeat, gc_times)
                rss_cycles.append(rss_mb())
            phase_lags["switch"] = heartbeat.take_phase()

            final_mounted = pane._mounted_end - pane._mounted_start
            final_widgets = len(pane.query("*"))
            final_start = pane._mounted_start
            final_session_id = pane._session.id if pane._session is not None else ""
            follow = pane.following
    finally:
        await heartbeat.stop()

    warm_rss = rss_cycles[0] if rss_cycles else rss_after_scroll
    final_rss = rss_cycles[-1] if rss_cycles else rss_after_scroll
    growth_after_warm = round(final_rss - warm_rss, 3)
    growth_total = round(final_rss - rss_start, 3)
    result = {
        "state": str(args.state),
        "session": session.id,
        "parts": parts,
        "messages": len(session.messages),
        "other_session": other.id,
        "terminal_size": [args.width, args.height],
        "rss_mb": {
            "start": rss_start,
            "after_load": rss_after_load,
            "scroll_cycles": rss_scroll_cycles,
            "after_scroll": rss_after_scroll,
            "switch_cycles": rss_cycles,
            "growth_after_warmup": growth_after_warm,
            "growth_total": growth_total,
        },
        "timing_ms": {
            "rebuild_call": round(rebuild_call_ms, 3),
            "rebuild_total": round(rebuild_ms, 3),
            "scroll_rounds": [round(value, 3) for value in scroll_times],
            "switch_cycles": [round(value, 3) for value in switch_times],
            "gc": [round(value, 3) for value in gc_times],
            "phase_lags": phase_lags,
            "max_loop_lag": round(heartbeat.max_lag_ms, 3),
        },
        "window": {
            "initial_mounted_messages": initial_messages,
            "initial_mounted_widgets": initial_widgets,
            "initial_mounted_start": initial_start,
            "scroll_starts": scroll_starts,
            "final_mounted_messages": final_mounted,
            "final_mounted_widgets": final_widgets,
            "final_mounted_start": final_start,
            "final_session": final_session_id,
            "following": follow,
        },
    }
    checks = {
        "window_bounded": (
            initial_messages <= MAX_MOUNTED
            and final_mounted <= MAX_MOUNTED
            and final_widgets <= args.max_widgets
        ),
        "scroll_moved_window": bool(scroll_starts)
        and any(start < initial_start for start in scroll_starts),
        "session_switched_back": final_session_id == session.id,
        "memory_bounded": growth_after_warm <= args.max_growth_mb,
        "scroll_memory_bounded": (
            len(rss_scroll_cycles) < 2
            or rss_scroll_cycles[-1] - rss_scroll_cycles[-2]
            <= args.max_growth_mb
        ),
        "loop_responsive": heartbeat.max_lag_ms <= args.max_lag_ms,
    }
    result["checks"] = checks
    result["passed"] = all(checks.values())
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="运行大 Part 压力会话并验证内存增长")
    parser.add_argument(
        "--state",
        type=Path,
        default=ROOT / ".probe" / "stress" / "state.toml",
    )
    parser.add_argument("--session", default="")
    parser.add_argument("--min-parts", type=int, default=10000)
    parser.add_argument("--width", type=int, default=120)
    parser.add_argument("--height", type=int, default=40)
    parser.add_argument("--scroll-rounds", type=int, default=3)
    parser.add_argument("--switch-cycles", type=int, default=3)
    parser.add_argument("--max-growth-mb", type=float, default=64.0)
    parser.add_argument("--max-widgets", type=int, default=2000)
    parser.add_argument("--max-lag-ms", type=float, default=1000.0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.scroll_rounds < 1 or args.switch_cycles < 1:
        parser.error("scroll-rounds 与 switch-cycles 至少为 1")
    result = asyncio.run(measure(args))
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
