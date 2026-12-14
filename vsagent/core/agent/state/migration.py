from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from vsagent.core.paths import config_home

HINT_FILE = "artifact-status.toml"


def hints_path() -> Path:
    return config_home() / HINT_FILE


def status_hints(path: Path | None = None) -> dict[str, str]:
    """读取旧快照迁移清单：句柄到逻辑状态。

    清单只写明确判定。没列出的句柄由 `load_snapshot` 统一置为临时产物，
    不会因为没有记录就恢复成可用。
    """
    from vsagent.core.agent.state.ledger import STATUSES, parse_handle

    target = path or hints_path()
    if not target.is_file():
        return {}
    data = _load_toml(target)
    table = data.get("artifacts", data)
    if not isinstance(table, dict):
        raise ValueError(f"迁移清单 {target} 的 [artifacts] 应当是一张表")
    hints: dict[str, str] = {}
    for raw_handle, raw_status in table.items():
        handle = str(parse_handle(str(raw_handle)))
        status = str(raw_status)
        if status not in STATUSES:
            raise ValueError(
                f"迁移清单 {target} 里 {handle} 的状态 {status!r} 不合法，"
                f"应当取 {' / '.join(STATUSES)} 之一"
            )
        hints[handle] = status
    return hints


def _load_toml(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))
