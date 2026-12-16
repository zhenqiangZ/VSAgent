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

from markdown_it import MarkdownIt  # noqa: E402
from textual.app import App, ComposeResult  # noqa: E402

from vsagent.core.models import Part, PartType  # noqa: E402
from vsagent.widgets.messages_pane import TextPartView  # noqa: E402


def summary(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"samples": 0, "p50": None, "p95": None, "max": None}
    ordered = sorted(values)
    return {
        "samples": len(ordered),
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
        "max": round(ordered[-1], 3),
    }


class Demo(App):
    def compose(self) -> ComposeResult:
        self.view = TextPartView(Part(type=PartType.TEXT, text=""))
        yield self.view


def build_base(size: int, shape: str) -> str:
    pieces: list[str] = []
    total = 0
    index = 0
    while total < size:
        if shape == "blocks":
            piece = f"第 {index} 段：包含 **加粗**、代码与列表项。\n\n"
        else:
            piece = "文本内容，包含 **加粗** 与列表项。"
        pieces.append(piece)
        total += len(piece)
        index += 1
    return "".join(pieces)


async def measure_case(size: int, shape: str, steps: int) -> dict:
    base = build_base(size, shape)
    parse_chars: list[int] = []
    parse_ms: list[float] = []
    original_parse = MarkdownIt.parse

    def counting_parse(parser: MarkdownIt, source: str, *args, **kwargs):
        started = time.perf_counter()
        try:
            return original_parse(parser, source, *args, **kwargs)
        finally:
            parse_chars.append(len(source))
            parse_ms.append((time.perf_counter() - started) * 1000)

    MarkdownIt.parse = counting_parse  # type: ignore[method-assign]
    try:
        app = Demo()
        async with app.run_test(size=(120, 40)) as pilot:
            view = app.view
            part = Part(type=PartType.TEXT, text=base)
            started = time.perf_counter()
            view.sync(part)
            view.flush_text()
            while view._render_scheduled:
                await pilot.pause(0.005)
            initial_ms = (time.perf_counter() - started) * 1000
            await pilot.pause(0.05)
            update_ms: list[float] = []
            stream_chars: list[int] = []
            stream_parse_ms: list[float] = []
            for step in range(steps):
                if shape == "blocks":
                    part.text += f"追加第 {step} 段，包含 **格式**。\n\n"
                else:
                    part.text += f"追加第 {step} 句，含 **格式**。"
                parse_chars.clear()
                parse_ms.clear()
                started = time.perf_counter()
                view.sync(part)
                view.flush_text()
                while view._render_scheduled:
                    await pilot.pause(0.005)
                update_ms.append((time.perf_counter() - started) * 1000)
                stream_chars.extend(parse_chars)
                stream_parse_ms.extend(parse_ms)
                await pilot.pause(0.01)
            parse_chars.clear()
            parse_ms.clear()
            started = time.perf_counter()
            view.finish_text()
            while view._render_scheduled:
                await pilot.pause(0.005)
            final_ms = (time.perf_counter() - started) * 1000
            final_chars = list(parse_chars)
            final_parse_ms = list(parse_ms)
            final_source_chars = len(view.source)
        return {
            "size": size,
            "shape": shape,
            "base_chars": len(base),
            "final_source_chars": final_source_chars,
            "initial_ms": round(initial_ms, 3),
            "stream_update_ms": summary(update_ms),
            "stream_parse_chars": summary([float(value) for value in stream_chars]),
            "stream_parse_ms": summary(stream_parse_ms),
            "final_update_ms": round(final_ms, 3),
            "final_parse_chars": final_chars,
            "final_parse_ms": [round(value, 3) for value in final_parse_ms],
        }
    finally:
        MarkdownIt.parse = original_parse  # type: ignore[method-assign]


async def run(sizes: list[int], steps: int) -> dict:
    cases = []
    for shape in ("blocks", "paragraph"):
        for size in sizes:
            cases.append(await measure_case(size, shape, steps))
    return {"steps": steps, "cases": cases}


def main() -> None:
    parser = argparse.ArgumentParser(description="测量流式 Markdown 增量渲染耗时与解析长度")
    parser.add_argument("--sizes", default="1000,5000,20000", help="目标字符数，逗号分隔")
    parser.add_argument("--steps", type=int, default=8)
    args = parser.parse_args()
    if args.steps < 1:
        parser.error("steps 至少为 1")
    sizes = [int(item.strip()) for item in args.sizes.split(",") if item.strip()]
    if not sizes or any(size <= 0 for size in sizes):
        parser.error("sizes 必须是正整数")
    payload = asyncio.run(run(sizes, args.steps))
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
