"""独立科学适配包的 PEP 517 构建后端（只依赖标准库）。

只打包 ``vsagent/__init__.py`` 与 ``vsagent/science/``；不把 Agent 内核、界面、
工具或可选重依赖带进发布单元。``python -m pip wheel --no-build-isolation .``
或直接运行本文件都能产出 ``vsagent_science-<version>-py3-none-any.whl``。
"""

from __future__ import annotations

import base64
import hashlib
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST_NAME = "vsagent-science"
WHEEL_TAG = "py3-none-any"
METADATA = """\
Metadata-Version: 2.1
Name: vsagent-science
Version: {version}
Summary: Standalone scientific adapters with explicit identities, units and missing semantics
Requires-Python: >=3.10
Provides-Extra: structure
Requires-Dist: gemmi>=0.7.5; extra == "structure"
Provides-Extra: numeric
Requires-Dist: numpy>=1.26,<2; extra == "numeric"
Provides-Extra: spatial
Requires-Dist: numpy>=1.26,<2; extra == "spatial"
Requires-Dist: scipy>=1.14.1; extra == "spatial"
Provides-Extra: all
Requires-Dist: gemmi>=0.7.5; extra == "all"
Requires-Dist: numpy>=1.26,<2; extra == "all"
Requires-Dist: scipy>=1.14.1; extra == "all"
"""
WHEEL = """\
Wheel-Version: 1.0
Generator: vsagent-science-backend
Root-Is-Purelib: true
Tag: py3-none-any
"""


def _version() -> str:
    text = (ROOT / "vsagent" / "science" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M)
    if not match:
        raise RuntimeError("找不到 vsagent.science 的版本")
    return match.group(1)


def _dist_info(version: str) -> str:
    return f"vsagent_science-{version}.dist-info"


def _wheel_name(version: str) -> str:
    return f"vsagent_science-{version}-{WHEEL_TAG}.whl"


def _sources() -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    parent = ROOT / "vsagent" / "__init__.py"
    files["vsagent/__init__.py"] = parent.read_bytes()
    science = ROOT / "vsagent" / "science"
    for path in sorted(science.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(ROOT).as_posix()
        files[relative] = path.read_bytes()
    return files


def prepare_metadata_for_build_wheel(
    metadata_directory: str, config_settings=None
) -> str:
    version = _version()
    info = _dist_info(version)
    target = Path(metadata_directory) / info
    target.mkdir(parents=True, exist_ok=True)
    (target / "METADATA").write_text(METADATA.format(version=version), encoding="utf-8")
    (target / "WHEEL").write_text(WHEEL, encoding="utf-8")
    (target / "top_level.txt").write_text("vsagent\n", encoding="utf-8")
    return info


def get_requires_for_build_wheel(config_settings=None) -> list[str]:
    return []


def build_wheel(
    wheel_directory: str, config_settings=None, metadata_directory=None
) -> str:
    version = _version()
    name = _wheel_name(version)
    info = _dist_info(version)
    files = _sources()
    files[f"{info}/METADATA"] = METADATA.format(version=version).encode("utf-8")
    files[f"{info}/WHEEL"] = WHEEL.encode("utf-8")
    files[f"{info}/top_level.txt"] = b"vsagent\n"
    rows = [(path, data) for path, data in sorted(files.items())]
    record_name = f"{info}/RECORD"
    lines: list[str] = []
    for path, data in rows:
        digest = hashlib.sha256(data).digest()
        encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        lines.append(f"{path},sha256={encoded},{len(data)}")
    lines.append(f"{record_name},,")
    record = ("\n".join(lines) + "\n").encode("utf-8")
    target = Path(wheel_directory)
    target.mkdir(parents=True, exist_ok=True)
    output = target / name
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, data in rows:
            archive.writestr(path, data)
        archive.writestr(record_name, record)
    return name


if __name__ == "__main__":
    destination = sys.argv[1] if len(sys.argv) > 1 else "."
    print(build_wheel(destination))
