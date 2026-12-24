"""可独立安装的科学适配层。

这里只放**确实需要项目约定**的薄适配：对象身份与编号、缺失语义、显式单位与
刚体变换方向。简单的数组均值、包围盒、聚类等直接使用 NumPy / SciPy，不再另设
同名包装。

导入 ``vsagent.science`` 本身只提供版本与异常类型，不导入 Agent 内核、工具、
登记表、界面或可选重依赖；具体函数在首次访问时按需加载。
"""

from __future__ import annotations

import importlib
from typing import Any

__version__ = "0.1.0"
"""科学适配包的独立发布版本；与主程序版本分开记录。"""


class ScienceError(ValueError):
    """输入、格式或数值契约不满足。保留原因，不用确定数值代替未知。"""


class DependencyUnavailable(ScienceError):
    """所需的成熟库缺失或无法导入。报出库名与原因，不静默降级。"""


_STABLE: dict[str, tuple[str, str]] = {
    "read_structure": ("structure", "read_structure"),
    "get_residues": ("structure", "get_residues"),
    "select_atoms": ("structure", "select_atoms"),
    "get_coordinates": ("structure", "get_coordinates"),
    "get_sequences": ("structure", "get_sequences"),
    "get_missing_residues": ("structure", "get_missing_residues"),
    "get_ligands": ("structure", "get_ligands"),
    "neighbor_indices": ("geometry", "neighbor_indices"),
    "minimum_distances": ("geometry", "minimum_distances"),
    "kabsch": ("alignment", "kabsch"),
    "apply_transform": ("alignment", "apply_transform"),
    "identity": ("mapping", "identity"),
    "best_pair": ("mapping", "best_pair"),
    "residue_correspondence": ("mapping", "residue_correspondence"),
}


def __getattr__(name: str) -> Any:
    if name in _STABLE:
        module_name, attribute = _STABLE[name]
        value = getattr(importlib.import_module(f".{module_name}", __name__), attribute)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["__version__", "ScienceError", "DependencyUnavailable", *_STABLE]
