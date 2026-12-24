"""空间邻域与最近距离：直接使用 SciPy cKDTree，保留项目边界与索引约定。

坐标单位为埃（Å），输入是 (N, 3) 行数组。边界默认包含（``<= cutoff``）；
需要严格小于时显式传 ``inclusive=False``。重复点按不同索引分别返回，不合并；
空查询返回空结果，空参考点集对最近距离是未定义而不是 0。
"""

from __future__ import annotations

from typing import Any

from . import DependencyUnavailable, ScienceError


def _numpy() -> Any:
    try:
        import numpy as np
    except Exception as error:
        raise DependencyUnavailable(
            f"空间计算需要 numpy（已核验 1.26.4）：{type(error).__name__}：{error}"
        ) from error
    return np


def _scipy_tree() -> Any:
    try:
        from scipy.spatial import cKDTree
    except Exception as error:
        raise DependencyUnavailable(
            f"邻域与最近距离需要 scipy（已核验 1.14.1）：{type(error).__name__}：{error}"
        ) from error
    return cKDTree


def _array(values: Any, name: str) -> Any:
    np = _numpy()
    try:
        array = np.asarray(values, dtype=float)
    except (TypeError, ValueError) as error:
        raise ScienceError(f"{name} 不是可解析的数值数组：{error}") from error
    if array.size == 0:
        return np.empty((0, 3), dtype=float)
    if array.ndim != 2 or array.shape[1] != 3:
        raise ScienceError(f"{name} 必须是 (N, 3) 数组，收到 {array.shape}")
    if not bool(np.isfinite(array).all()):
        raise ScienceError(f"{name} 含非有限坐标")
    return array


def neighbor_indices(
    points: Any,
    queries: Any,
    cutoff: float,
    *,
    inclusive: bool = True,
) -> list[Any]:
    """对每个查询返回邻域内的参考点索引（升序、与参考数组下标一致）。

    ``points`` 与 ``queries`` 都为 (N, 3) / (M, 3)，单位埃；``cutoff`` 为非负
    有限数。边界按 ``<=``（默认）或 ``<`` 判定；重复点在结果中各自保留。
    """
    np = _numpy()
    cKDTree = _scipy_tree()
    reference = _array(points, "points")
    query = _array(queries, "queries")
    try:
        radius = float(cutoff)
    except (TypeError, ValueError) as error:
        raise ScienceError(f"cutoff 必须是数值：{error}") from error
    if not np.isfinite(radius) or radius < 0:
        raise ScienceError(f"cutoff 必须是非负有限数，收到 {cutoff!r}")
    if len(query) == 0:
        return []
    if len(reference) == 0:
        return [np.empty(0, dtype=int) for _ in range(len(query))]
    tree = cKDTree(reference)
    search_radius = radius * (1.0 + 1e-12) + 1e-12
    candidates = tree.query_ball_point(query, r=search_radius)
    output: list[Any] = []
    limit = radius * radius
    for query_index, row in enumerate(candidates):
        if not row:
            output.append(np.empty(0, dtype=int))
            continue
        indices = np.asarray(sorted(row), dtype=int)
        deltas = reference[indices] - query[query_index]
        squared = np.einsum("ij,ij->i", deltas, deltas)
        if inclusive:
            keep = squared <= limit
        else:
            keep = squared < limit
        output.append(indices[keep])
    return output


def minimum_distances(
    points: Any,
    queries: Any,
    *,
    max_distance: float | None = None,
) -> Any:
    """每个查询到最近参考点的欧氏距离（埃），顺序与查询一致。

    没有参考点时最近距离未定义（抛错，不返回 0）。给定 ``max_distance`` 时，
    该范围内没有参考点的查询返回 ``inf``，并与真实距离 0 区分开。
    """
    np = _numpy()
    cKDTree = _scipy_tree()
    reference = _array(points, "points")
    query = _array(queries, "queries")
    if len(query) == 0:
        return np.empty(0, dtype=float)
    if len(reference) == 0:
        raise ScienceError("参考点集为空，最近距离未定义")
    bound = None
    if max_distance is not None:
        try:
            bound = float(max_distance)
        except (TypeError, ValueError) as error:
            raise ScienceError(f"max_distance 必须是数值：{error}") from error
        if not np.isfinite(bound) or bound < 0:
            raise ScienceError(f"max_distance 必须是非负有限数，收到 {max_distance!r}")
    tree = cKDTree(reference)
    if bound is None:
        distances, _indices = tree.query(query, k=1)
    else:
        distances, _indices = tree.query(query, k=1, distance_upper_bound=bound)
    return np.asarray(distances, dtype=float)


__all__ = ["minimum_distances", "neighbor_indices"]
