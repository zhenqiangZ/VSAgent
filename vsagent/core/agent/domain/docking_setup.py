"""对接前的结构一致性校验。

`prepare_receptor` 与 `dock` 共用这一份判断：口袋在 A 链而受体只留了 B 链时，
盒子看着正常、Vina 也照跑，但盒内一个受体原子都没有。这类前提错误必须在计算
开始之前暴露，不能等结果出来再靠分数异常去猜。

只做几何与结构，不碰化学依赖，也不登记成工具。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from . import pdbtext


@dataclass(frozen=True)
class SetupIssue:
    code: str
    message: str
    severity: str


def _heavy_polymer(atoms: Sequence[pdbtext.AtomRecord], chains: Sequence[str]) -> list[pdbtext.AtomRecord]:
    wanted = set(chains)
    return [
        atom
        for atom in atoms
        if not atom.is_hetero
        and pdbtext.is_heavy(atom)
        and (not wanted or atom.chain in wanted)
    ]


def _inside(
    atom: pdbtext.AtomRecord,
    center: Sequence[float],
    size: Sequence[float],
) -> bool:
    return all(
        abs(atom.coord[axis] - center[axis]) <= size[axis] / 2 + 1e-6
        for axis in range(3)
    )


def _pocket_keys(residues: Sequence[dict[str, Any]]) -> list[tuple[str, str, str]]:
    keys: list[tuple[str, str, str]] = []
    for row in residues:
        if not isinstance(row, dict):
            continue
        chain = str(row.get("chain") or "").strip()
        number = str(row.get("resseq") or row.get("number") or "").strip()
        icode = str(row.get("icode") or "").strip()
        if chain and number:
            keys.append((chain, number, icode))
    return keys


def validate_prepare(
    text: str,
    *,
    chains_kept: Sequence[str],
    pocket_residues: Sequence[dict[str, Any]] = (),
    box: tuple[Sequence[float], Sequence[float]] | None = None,
) -> list[SetupIssue]:
    """准备受体之前判一次：链、口袋残基与盒子要落在同一套结构上。"""
    return _validate(
        text,
        chains_kept=chains_kept,
        pocket_residues=pocket_residues,
        box=box,
    )


def validate_dock(
    receptor_text: str,
    *,
    box: tuple[Sequence[float], Sequence[float]],
    chains_kept: Sequence[str] = (),
) -> list[SetupIssue]:
    """对接之前判一次：盒内必须有受体重原子。"""
    return _validate(
        receptor_text,
        chains_kept=chains_kept,
        pocket_residues=(),
        box=box,
    )


def _validate(
    text: str,
    *,
    chains_kept: Sequence[str],
    pocket_residues: Sequence[dict[str, Any]],
    box: tuple[Sequence[float], Sequence[float]] | None,
) -> list[SetupIssue]:
    try:
        doc = pdbtext.parse(text)
    except pdbtext.PdbEditError as error:
        return [
            SetupIssue(
                code="structure_unreadable",
                message=f"受体坐标读不出来：{error}",
                severity="deny",
            )
        ]
    atoms = _heavy_polymer(doc.atoms, chains_kept)
    issues: list[SetupIssue] = []
    kept = "、".join(str(chain) for chain in chains_kept) or "全部链"

    if pocket_residues:
        pocket_chains = sorted(
            {
                str(row.get("chain") or "").strip()
                for row in pocket_residues
                if isinstance(row, dict) and str(row.get("chain") or "").strip()
            }
        )
        outside = [chain for chain in pocket_chains if chains_kept and chain not in set(chains_kept)]
        if outside:
            issues.append(
                SetupIssue(
                    code="chain_inconsistent",
                    message=(
                        f"口袋残基在 {'、'.join(outside)} 链，本次只保留 {kept} 链。"
                        "换一条包含口袋的链，或换一个从保留链算出来的口袋。"
                    ),
                    severity="deny",
                )
            )
        available = {(atom.chain, atom.number, atom.icode) for atom in doc.atoms if not atom.is_hetero}
        wanted = _pocket_keys(pocket_residues)
        missing = [key for key in wanted if key not in available]
        if wanted and len(missing) == len(wanted):
            issues.append(
                SetupIssue(
                    code="pocket_unmatched",
                    message=(
                        f"口袋的 {len(wanted)} 个残基在受体里一个也找不到。"
                        "口袋与受体可能来自不同结构或不同编号。"
                    ),
                    severity="deny",
                )
            )
        elif missing:
            preview = "、".join(f"{chain}:{number}{icode}" for chain, number, icode in missing[:5])
            issues.append(
                SetupIssue(
                    code="pocket_unmatched",
                    message=(
                        f"口袋有 {len(missing)} 个残基在受体里找不到：{preview}。"
                        "确认口袋与受体来自同一份结构。"
                    ),
                    severity="warn",
                )
            )

    if box is not None:
        center, size = box
        inside = sum(1 for atom in atoms if _inside(atom, center, size))
        if not inside:
            issues.append(
                SetupIssue(
                    code="box_empty",
                    message=(
                        f"盒子 {list(round(value, 1) for value in center)} "
                        f"边长 {list(round(value, 1) for value in size)} 内没有受体原子"
                        f"（保留链：{kept}）。盒子与受体不在同一处，先核对口袋来源与链。"
                    ),
                    severity="deny",
                )
            )
        if atoms:
            margin = 5.0
            low = [min(atom.coord[axis] for atom in atoms) - margin for axis in range(3)]
            high = [max(atom.coord[axis] for atom in atoms) + margin for axis in range(3)]
            if any(center[axis] < low[axis] or center[axis] > high[axis] for axis in range(3)):
                issues.append(
                    SetupIssue(
                        code="box_outside_receptor",
                        message=(
                            f"盒子中心 {list(round(value, 1) for value in center)} "
                            "落在受体重原子范围之外。可能用了另一份结构的坐标。"
                        ),
                        severity="warn",
                    )
                )
    return issues
