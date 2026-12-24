"""从产品原文主体 + 构建清单生成按需参考资料。

只把 ``manifest.json`` 中已核验的接口和库写进附录；未实现的候选不会出现在
可调用能力清单里。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BODY = Path(__file__).with_name("reference_body.md")
MANIFEST = Path(__file__).with_name("manifest.json")
TARGET = ROOT / "dist" / "rules" / "references" / "structure_computing.md"


def render() -> str:
    body = BODY.read_text(encoding="utf-8").rstrip("\n")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    lines = [
        body,
        "",
        "## 已核验接口与版本（由构建清单生成）",
        "",
        "本附录只列本次独立安装与测试通过的库、接口和版本；未核验的候选不在可调用能力清单中。"
        "坐标与距离单位为埃（Å）；同一性、覆盖度等比例为 0–1 无量纲值。",
        "",
        f"适配包 `{manifest['distribution']}` 版本 `{manifest['version']}`；"
        f"独立安装验证解释器 Python {manifest['python']}；项目锁定运行时 Python {manifest.get('project_runtime_python', manifest['python'])}（{manifest['platform']}）。",
        "",
        "### 已验证的库",
        "",
    ]
    for name, info in sorted(manifest["libraries"].items()):
        lines.append(f"- `{name}` {info['version']}（`{info['module']}`，实际导入通过）")
    lines.extend(["", "### 可调用接口", ""])
    for item in manifest["api"]:
        lines.append(f"- `{item['signature']}`")
        lines.append(f"  - 约定：{item['contract']}")
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    TARGET.write_text(render(), encoding="utf-8")
    print(TARGET)
