"""序列同一性与残基对应：复用 gemmi 0.7.5 比对，保留配对元数据和方向。

同一性定义：比对上相同的残基数 ÷ **较短序列长度**；覆盖度：较短长度 ÷ 较长
长度。残基对应方向固定为 fixed → moving，键保持调用方传入的
``(chain, number, insertion_code, residue_name)`` 四元组对象，不重排、不改写。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from . import DependencyUnavailable, ScienceError


def _gemmi() -> Any:
    try:
        import gemmi
    except Exception as error:
        raise DependencyUnavailable(
            f"序列比对需要 gemmi（已核验 0.7.5）：{type(error).__name__}：{error}"
        ) from error
    return gemmi


def identity(left: str, right: str) -> tuple[float, float]:
    """两条序列的 (同一性, 覆盖度)；空序列返回 (0.0, 0.0)。"""
    if not left or not right:
        return 0.0, 0.0
    gemmi = _gemmi()
    try:
        result = gemmi.align_string_sequences(list(left), list(right), [])
    except Exception as error:
        raise ScienceError(
            f"序列比对失败（{type(error).__name__}）：{error}"
        ) from error
    matches = sum(1 for char in result.match_string if char == "|")
    short, long = sorted((len(left), len(right)))
    return matches / short, short / long


def same_protein(
    identity_value: float,
    coverage: float,
    *,
    floor: float,
    coverage_floor: float,
) -> bool:
    """两道闸门都过才算同一个蛋白；阈值由调用方显式给，不在通用层暗定。"""
    return identity_value >= floor and coverage >= coverage_floor


def best_pair(
    receptor: Mapping[str, str], candidate: Mapping[str, str]
) -> tuple[str, str, float, float] | None:
    """两边链两两比，按 (同一性, 覆盖度) 字典序取最高的一对。

    返回 ``(receptor_chain, candidate_chain, identity, coverage)``；任一侧没有
    链时返回 None。位于左侧的链始终是受体侧，方向不由调用顺序隐藏。
    """
    best: tuple[str, str, float, float] | None = None
    for receptor_chain, receptor_seq in receptor.items():
        for candidate_chain, candidate_seq in candidate.items():
            score, coverage = identity(receptor_seq, candidate_seq)
            if best is None or (score, coverage) > (best[2], best[3]):
                best = (receptor_chain, candidate_chain, score, coverage)
    return best


def _key_name(key: Any, side: str) -> str:
    if not isinstance(key, (tuple, list)) or len(key) < 4:
        raise ScienceError(
            f"{side} 残基键必须是 (chain, number, icode, resname)，收到 {key!r}"
        )
    return str(key[3])


def residue_correspondence(
    fixed_keys: Sequence[Any],
    moving_keys: Sequence[Any],
) -> list[tuple[Any, Any]]:
    """按序列比对建立 fixed → moving 的残基配对标；保留调用方原始键对象。

    键的第三项是插入码，第四项是残基名；链号、作者编号、插入码与残基名都
    作为身份的一部分保留，不按编号直接相交。空序列或无法一字母化时返回空表。
    """
    fixed = list(fixed_keys)
    moving = list(moving_keys)
    if not fixed or not moving:
        return []
    gemmi = _gemmi()
    try:
        fixed_letters = gemmi.one_letter_code(
            [_key_name(key, "fixed") for key in fixed]
        )
        moving_letters = gemmi.one_letter_code(
            [_key_name(key, "moving") for key in moving]
        )
    except ScienceError:
        raise
    except Exception as error:
        raise ScienceError(
            f"残基名无法转一字母序列（{type(error).__name__}）：{error}"
        ) from error
    if not fixed_letters or not moving_letters:
        return []
    try:
        result = gemmi.align_string_sequences(
            list(fixed_letters), list(moving_letters), []
        )
    except Exception as error:
        raise ScienceError(
            f"残基序列比对失败（{type(error).__name__}）：{error}"
        ) from error
    pairs: list[tuple[Any, Any]] = []
    fixed_index = 0
    moving_index = 0
    for count_text, operation in re.findall(r"(\d+)([MID])", result.cigar_str()):
        count = int(count_text)
        if operation == "M":
            for _ in range(count):
                if fixed_index < len(fixed) and moving_index < len(moving):
                    pairs.append((fixed[fixed_index], moving[moving_index]))
                fixed_index += 1
                moving_index += 1
        elif operation == "I":
            fixed_index += count
        else:
            moving_index += count
    return pairs


__all__ = [
    "best_pair",
    "identity",
    "residue_correspondence",
    "same_protein",
]
