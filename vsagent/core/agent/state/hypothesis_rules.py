from __future__ import annotations

import re
from typing import Any

# 预期里必须能看出「怎么算达标」：一个数、一个比较号，或者一个对照。
# 只写「会更好」「应该有效」的，回填实验数据时没法判真假，也就没法闭环。
_EXPECTED_SIGNAL = re.compile(r"[<>≤≥~=]|\d|对照|不低于|不高于|以上|以下")


def expected_problem(expected: str, *, label: str = "expected") -> str:
    if not expected:
        return f"{label} 不能为空：写不出预期，说明这条主张还没到可以检验的程度。"
    if not _EXPECTED_SIGNAL.search(expected):
        return (
            f"{label} 太含糊（{expected!r}）：要含数值、阈值或对照，"
            "例如「IC50 < 100 nM」「前 10 名里至少 3 个落在同一骨架」「对照组无活性」。"
            "没有可判真假的预期，实验数据回来也没法结案。"
        )
    return ""


def rivals_problem(
    raw: Any,
    known: set[str],
    *,
    label: str = "rivals",
    self_id: str = "",
) -> tuple[list[str], str]:
    """解析竞争假设编号。`None` 与空数组不同：前者表示这次不动竞争关系。"""
    if raw is None:
        return [], ""
    if not isinstance(raw, list):
        return [], f'{label} 要写成数组，例如 ["hyp#2"]。'
    values: list[str] = []
    for item in raw:
        value = str(item or "").strip()
        if value and value not in values:
            values.append(value)
    available = {value for value in known if value and value != self_id}
    unknown = [value for value in values if value not in available]
    if unknown:
        return values, (
            f"{label} 里这些编号不存在：{'、'.join(unknown)}。"
            f"现有的：{'、'.join(sorted(available)) or '（还没有）'}。"
        )
    return values, ""


def discriminator_problem(
    discriminator: str,
    rivals: list[str],
    test: str,
    *,
    label: str = "discriminator",
) -> str:
    """有对手时必须写清「什么结果支持谁」。

    优先读独立的 `discriminator`；为了兼容旧调用，`test` 里字面提到对手
    仍然算数。要求提到每一个对手，否则两句话都对得上，等于没区分。
    """
    if not rivals:
        return ""
    if discriminator:
        missing = [value for value in rivals if value not in discriminator]
        if missing:
            return (
                f"{label} 要提到每个对手：缺少 "
                + "、".join(missing)
                + "。写清什么结果支持本条、什么结果支持对手。"
            )
        return ""
    if not any(value in test for value in rivals):
        return (
            f"写了 rivals 就要写 {label}（或至少在 test 里说清哪个结果能区分它们）："
            f"现在两者都没有提到 {'、'.join(rivals)}。"
        )
    return ""
