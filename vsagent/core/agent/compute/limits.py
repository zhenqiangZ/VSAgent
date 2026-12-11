from __future__ import annotations

import os

DEFAULT_CPU_BUDGET = 8


def cpu_budget() -> int:
    raw = os.environ.get("VSA_COMPUTE_CPU_BUDGET", "").strip()
    if not raw:
        return DEFAULT_CPU_BUDGET
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"VSA_COMPUTE_CPU_BUDGET 应当是正整数，收到 {raw!r}") from error
    if value < 1:
        raise ValueError(f"VSA_COMPUTE_CPU_BUDGET 至少要 1，收到 {raw!r}")
    return value
