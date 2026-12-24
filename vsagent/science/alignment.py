"""刚体叠合：唯一的变换实现，方向与数组约定显式。

约定（把所有 ``moving`` 点搬到 ``fixed`` 参考系）：

* 坐标单位埃，输入为 (N, 3) 行数组；
* 列向量写法 ``x' = R · x + t``，行数组写法 ``X' = X · Rᵀ + t``；
* ``R`` 是行列式为 +1 的真旋转（不反射），``t`` 是平移向量（埃）；
* 返回新的 float64 数组，不修改输入；少于 3 个点、形状不符、非有限坐标或
  退化（共线/重合，无法唯一确定三维旋转）时抛错，不给看似合理的确定变换。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from . import DependencyUnavailable, ScienceError


@dataclass(frozen=True)
class RigidFit:
    """把 moving 搬到 fixed 的刚体变换与 RMSD（埃）。"""

    rotation: Any
    translation: Any
    rmsd: float


def _numpy() -> Any:
    try:
        import numpy as np
    except Exception as error:
        raise DependencyUnavailable(
            f"刚体变换需要 numpy（已核验 1.26.4）：{type(error).__name__}：{error}"
        ) from error
    return np


def _points(values: Any, name: str) -> Any:
    np = _numpy()
    try:
        array = np.asarray(values, dtype=float)
    except (TypeError, ValueError) as error:
        raise ScienceError(f"{name} 不是可解析的坐标数组：{error}") from error
    if array.size == 0:
        return np.empty((0, 3), dtype=float)
    if array.ndim != 2 or array.shape[1] != 3:
        raise ScienceError(f"{name} 必须是 (N, 3) 坐标数组，收到 {array.shape}")
    if not bool(np.isfinite(array).all()):
        raise ScienceError(f"{name} 含非有限坐标")
    return array


def _validate_rotation(matrix: Any) -> Any:
    np = _numpy()
    try:
        rotation = np.asarray(matrix, dtype=float)
    except (TypeError, ValueError) as error:
        raise ScienceError(f"旋转矩阵无法转成数值数组：{error}") from error
    if rotation.shape != (3, 3):
        raise ScienceError(f"旋转矩阵必须是 3×3，收到 {rotation.shape}")
    if not bool(np.isfinite(rotation).all()):
        raise ScienceError("旋转矩阵含非有限数值")
    return rotation


def _validate_translation(offset: Any) -> Any:
    np = _numpy()
    try:
        translation = np.asarray(offset, dtype=float).reshape(-1)
    except (TypeError, ValueError) as error:
        raise ScienceError(f"平移向量无法转成数值数组：{error}") from error
    if translation.shape != (3,):
        raise ScienceError(f"平移向量必须有 3 个分量，收到 {translation.shape}")
    if not bool(np.isfinite(translation).all()):
        raise ScienceError("平移向量含非有限数值")
    return translation


def _ensure_full_rank(points: Any, name: str) -> None:
    np = _numpy()
    if len(points) == 0:
        raise ScienceError(f"{name} 没有坐标点，刚体变换未定义")
    singular = np.linalg.svd(points, compute_uv=False)
    scale = float(singular[0]) if len(singular) else 0.0
    tolerance = max(1e-12, abs(scale) * 1e-10)
    rank = int((singular > tolerance).sum())
    if rank < 2:
        raise ScienceError(
            f"{name} 是退化点集（秩 {rank}）：需要至少 3 个不共线的对应点才能唯一确定三维旋转"
        )


def kabsch(moving: Any, fixed: Any) -> RigidFit:
    """求把 ``moving`` 搬到 ``fixed`` 的旋转、平移与 RMSD。"""
    np = _numpy()
    moving_array = _points(moving, "moving")
    fixed_array = _points(fixed, "fixed")
    if moving_array.shape != fixed_array.shape:
        raise ScienceError(
            f"叠合需要两组形状相同的三维坐标，收到 {moving_array.shape} 与 {fixed_array.shape}"
        )
    if len(moving_array) < 3:
        raise ScienceError(
            f"叠合至少需要 3 个对应点，收到 {len(moving_array)} 个"
        )
    moving_center = moving_array.mean(axis=0)
    fixed_center = fixed_array.mean(axis=0)
    centered_moving = moving_array - moving_center
    centered_fixed = fixed_array - fixed_center
    _ensure_full_rank(centered_moving, "moving")
    _ensure_full_rank(centered_fixed, "fixed")
    covariance = centered_moving.T @ centered_fixed
    left, _values, right = np.linalg.svd(covariance)
    sign = 1.0 if float(np.linalg.det(right.T @ left.T)) >= 0 else -1.0
    rotation = right.T @ np.diag([1.0, 1.0, sign]) @ left.T
    translation = fixed_center - rotation @ moving_center
    moved = (rotation @ moving_array.T).T + translation
    rmsd = float(np.sqrt(((moved - fixed_array) ** 2).sum(axis=1).mean()))
    return RigidFit(
        rotation=np.asarray(rotation, dtype=float),
        translation=np.asarray(translation, dtype=float),
        rmsd=rmsd,
    )


def apply_transform(rotation: Any, translation: Any, points: Any) -> Any:
    """对行数组坐标施加刚体变换：``X' = X · Rᵀ + t``。

    返回新的 (N, 3) float64 数组，不修改原数组；空点集返回 (0, 3)。
    这是把 ``moving`` 搬到 ``fixed`` 的同一方向，反向变换需传逆旋转与对应平移。
    """
    np = _numpy()
    matrix = _validate_rotation(rotation)
    offset = _validate_translation(translation)
    array = _points(points, "points")
    if len(array) == 0:
        return np.empty((0, 3), dtype=float)
    return np.asarray(array @ matrix.T + offset, dtype=float)


__all__ = ["RigidFit", "apply_transform", "kabsch"]
