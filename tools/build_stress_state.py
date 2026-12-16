from __future__ import annotations

import argparse
import shutil
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.models import Message, Part, PartType, ToolStatus  # noqa: E402
from vsagent.core.session_manager import SessionManager  # noqa: E402

DEFAULT_SIZES = (500, 2000, 5000, 10000)
PART_KINDS = ("text", "reasoning", "tool", "route", "patch")


def make_part(kind: str, index: int) -> Part:
    if kind == "text":
        return Part(
            type=PartType.TEXT,
            text=(
                f"## 第 {index} 段\n\n"
                f"- 说明：合成压力数据第 {index} 条\n"
                f"- 链接与强调：**压力测试** 与 [文档](https://example.invalid/doc)\n\n"
                f"```python\nprint({index})\n```"
            ),
        )
    if kind == "reasoning":
        return Part(type=PartType.REASONING, text=f"推理过程 {index}：检查候选结构与口袋接触。")
    if kind == "tool":
        return Part(
            type=PartType.TOOL,
            tool_name="read",
            tool_status=ToolStatus.COMPLETED,
            tool_input={"path": f"src/file_{index % 50}.py"},
            tool_output=f"读取结果 {index}：artifact#{index} 已登记",
            tool_meta={"artifact": f"artifact#{index}"},
        )
    if kind == "route":
        return Part(type=PartType.ROUTE, text=f"意图与任务\n调研 EGFR 耐药突变 {index}")
    return Part(type=PartType.PATCH, text=f"--- a/file_{index}.py\n+++ b/file_{index}.py\n@@ -1 +1 @@\n-old\n+new")


def fill_session(session: object, total_parts: int) -> None:
    remaining = total_parts
    index = 0
    while remaining > 0:
        role = "user" if index % 2 == 0 else "assistant"
        message = Message(role=role, session_id=session.id, model_id="deepseek-flash")
        count = min(4, remaining)
        for offset in range(count):
            kind = PART_KINDS[(index + offset) % len(PART_KINDS)]
            message.add_part(make_part(kind, index + offset))
        session.add_message(message)
        remaining -= count
        index += 1


def main() -> int:
    parser = argparse.ArgumentParser(description="生成合成压力会话状态文件")
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / ".probe" / "stress" / "state.toml",
        help="生成的状态文件路径",
    )
    parser.add_argument(
        "--sizes",
        default=",".join(str(item) for item in DEFAULT_SIZES),
        help="逗号分隔的 Part 数量列表",
    )
    args = parser.parse_args()
    try:
        sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    except ValueError as error:
        parser.error(f"sizes 必须是逗号分隔的整数：{error}")
    if not sizes or any(size < 1 for size in sizes):
        parser.error("sizes 必须包含正整数")
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    sessions_dir = output.parent / "sessions"
    if sessions_dir.is_dir():
        shutil.rmtree(sessions_dir)
    output.unlink(missing_ok=True)
    manager = SessionManager(output)
    created = []
    for size in sizes:
        session = manager.create_session(f"stress-{size}")
        session.model_id = "deepseek-flash"
        fill_session(session, size)
        created.append((size, session))
    manager.save_to_toml()
    for size, session in created:
        parts = sum(len(message.parts) for message in session.messages)
        print(f"{session.id}: {size} parts -> {parts} parts, {len(session.messages)} messages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
