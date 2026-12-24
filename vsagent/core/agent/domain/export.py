"""从坐标算口袋：纯几何，零依赖，不认化学。

这一层回答四个问题，全部只用 `pdbtext.py` 读出来的坐标：

1. **哪些杂原子算配体**（`ligand_groups`）——排掉水、修饰残基、单原子离子与常见缓冲液。
2. **配体是不是同一个口袋**（`cluster_ligands`）——并查集，判据是「任一对原子距离」而不是中心距。
3. **口袋圈住哪些残基**（`pocket_residues`）——配体任一个原子 5 Å 以内的残基，带最短距离。
4. **两处口袋是不是同一处**（`merge_pockets`）——跨复合物合并时用，中心 6 Å 以内算一处。

**为什么是纯 Python。** 本机没装化学依赖（`chemistry.require_chem()` 会拒），
走它就只能靠假替身验流程、验不了真的坐标数学。而这一层的全部输入是「一堆三元组」，
用 `math.dist` 就够了。代价是上万原子几百毫秒到一秒——这是一次导出动作，可接受。

**为什么不算「接触」与「打分」。** `contacts`（逐原子接触对）要真实位姿，
`score` 要对接程序。本轮两样都没有，**字段本身不出现**——写 0 会被当成「算出来是零」。

数值一律现算，**绝不接受调用方传进来的距离**：模型心算的 `min_distance: 2.67`
看上去永远很像对的，而页面上几十个这样的值没有一个是真的。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import socket
import tempfile
import webbrowser
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ...paths import project_root
from ...models import Hypothesis
from vsagent.core.agent.state.ledger import (
    ArtifactHandle,
    LigandSetHandle,
    ReceptorHandle,
    SessionLedger,
    expect_handle,
    fingerprint_path,
)
from ..tools import Tool, ToolResult, ToolSpec
from . import pdbtext, preprocess, products, structure
from .pdbtext import HeteroGroup, PdbDocument, ResidueKey, hetero_groups, is_heavy

__all__ = [
    "BUFFER_LIKE",
    "CLUSTER_GAP",
    "LigandCluster",
    "MONATOMIC_IONS",
    "PocketResidue",
    "POCKET_RADIUS",
    "MERGE_RADIUS",
    "ExportGeometryError",
    "OpenViewerTool",
    "RecordViewPageTool",
    "WriteRunTool",
    "cluster_ligands",
    "contact_counts",
    "domain_tools",
    "is_heavy",
    "ligand_center",
    "ligand_groups",
    "merge_pockets",
    "min_distance",
    "pocket_residues",
    "runs_dir",
]

# ---------------------------------------------------------------------------
# 口径常量
# ---------------------------------------------------------------------------
CLUSTER_GAP = 4.0
"""两个配体之间「任意一对原子」相距 ≤ 这个值就算同一个簇（埃）。

**判据是原子对距离，不是中心距。** 长条配体（伊马替尼两端相距 10 Å 以上）按中心算
会把本该连在一起的两个分子分开；`tools/build_demo_data.py:95` 的注释记过同一件事。
经验值，碰到反例只改这一个常量，不动算法（见方案稿 §7.4）。
"""

POCKET_RADIUS = 5.0
"""口袋残基的圈定半径（埃）。与 `build_demo_data.py` 一致，使各来源的口袋在页面上尺度一致。"""

MERGE_RADIUS = 6.0
"""跨复合物合并时，两处口袋中心相距 ≤ 这个值就算同一处（见方案稿 §2.3.5）。

比 `POCKET_RADIUS` 大一档是刻意的：不同晶体里同一个位点的配体位置能差几埃，
用 5 Å 会把同一个口袋分成两个。合并半径只决定「归并」这一件事，不改残基集合的圈法。
"""

MONATOMIC_IONS = frozenset(
    {
        # 碱金属 / 碱土金属
        "NA",  # 钠离子，缓冲液与结晶条件里最常见
        "K",  # 钾离子
        "LI",  # 锂离子
        "RB",  # 铷离子
        "CS",  # 铯离子
        "MG",  # 镁离子，辅因子也是它——但单原子本身不构成口袋
        "CA",  # 钙离子（注意与碳 α 的原子名重名，这里比的是残基名）
        "SR",  # 锶离子
        "BA",  # 钡离子
        # 过渡金属与重金属
        "ZN",  # 锌离子，金属酶活性中心，本轮认下来会看不到
        "FE",  # 铁离子
        "MN",  # 锰离子
        "CO",  # 钴离子
        "NI",  # 镍离子
        "CU",  # 铜离子
        "CD",  # 镉离子
        "HG",  # 汞离子
        # 卤素与其它单原子阴离子
        "CL",  # 氯离子，几乎每个晶体结构里都有
        "BR",  # 溴离子
        "IOD",  # 碘离子
        "F",  # 氟离子
    }
)
"""单原子离子。**放行会让金属离子变成一个「配体」**，簇中心就是那个金属原子，圈出的一圈残基
看着像个口袋但不是——本轮的取舍是宁可漏（金属酶看不到口袋，认下来，见方案稿 §2.3.7）
也不要错杀（把真配体丢掉是看不见的错）。

名单按「最常见的十来个」收，**不追求收全**（§7.5）。
"""

BUFFER_LIKE = frozenset(
    {
        # 多元醇（冷冻保护剂）
        "GOL",  # 甘油，几乎所有冷冻晶体里都有
        "EDO",  # 乙二醇
        "PEG",  # 聚乙二醇（单体的通名）
        "PG4",  # 四乙二醇
        "PGE",  # 三乙二醇
        "1PE",  # 聚乙二醇单甲醚
        "2PE",  # 聚乙二醇（另一种聚合度）
        "P6G",  # 六乙二醇
        "7PE",  # 七乙二醇
        "12P",  # 十二乙二醇
        "15P",  # 十五乙二醇
        "PGO",  # 丙二醇（1,2-丙二醇）
        "PGR",  # 丙二醇（另一种写法）
        "MPD",  # 2-甲基-2,4-戊二醇，常用的抗冻剂
        "BU3",  # 1,3-丁二醇
        # 醇 / 酮 / 酸（结晶添加剂）
        "IPA",  # 异丙醇
        "MOH",  # 甲醇
        "EOH",  # 乙醇
        "ACE",  # 乙酸根
        "ACT",  # 乙酸根（另一种写法）
        "ACY",  # 乙酸（质子化写法）
        "FMT",  # 甲酸根
        "CIT",  # 柠檬酸根
        "TLA",  # 酒石酸根
        "MLA",  # 苹果酸根
        "MLI",  # 苹果酸根（另一种写法）
        "SIN",  # 琥珀酸根
        "SUC",  # 蔗糖 / 琥珀酸（常见写法）
        "FUM",  # 富马酸根
        "MAL",  # 麦芽糖 / 苹果酸（常见写法）
        "LAC",  # 乳酸根
        # 缓冲液
        "TRS",  # 三羟甲基氨基甲烷（Tris）
        "EPE",  # 4-(2-羟乙基)-1-哌嗪乙磺酸（HEPES）
        "MES",  # 2-(N-吗啉)乙磺酸
        "BES",  # N,N-双(2-羟乙基)-2-氨基乙磺酸
        "BIS",  # 双(2-羟乙基)氨基三羟甲基甲烷（Bis-Tris）
        "IMD",  # 咪唑（镍柱洗脱残留）
        "CAC",  # 二甲砷酸根（旧结晶条件里常见）
        "PO4",  # 磷酸根
        "SO4",  # 硫酸根，极常见
        "NO3",  # 硝酸根
        "SCN",  # 硫氰酸根
        "AZI",  # 叠氮根（防腐剂）
        "NH4",  # 铵根
        "DMS",  # 二甲基亚砜
        "DMF",  # 二甲基甲酰胺
        # 还原剂 / 防聚集
        "DTT",  # 二硫苏糖醇
        "BME",  # β-巯基乙醇
        "TCEP",  # 三(2-羧乙基)膦
        # 糖类（糖基化修饰常挂成 HETATM，单独成组时不是配体）
        "NAG",  # N-乙酰葡糖胺，糖基化位点的标准残基
        "BMA",  # β-D-甘露糖
        "MAN",  # α-D-甘露糖
        "GAL",  # 半乳糖
        "GLC",  # 葡萄糖
        "FUC",  # 岩藻糖
        "XYP",  # 木吡喃糖
        "NDG",  # 2-脱氧-2-氨基葡萄糖
        "NGA",  # N-乙酰半乳糖胺
        "SIA",  # 唾液酸
        "GLA",  # α-D-半乳糖（另一种写法）
        "BGC",  # β-D-葡萄糖
        # 未知/未建模原子
        "UNX",  # 未知原子
        "UNL",  # 未知配体
    }
)
"""常见缓冲液 / 冷冻保护剂 / 结晶添加剂 / 糖基化残基。

**宁可漏不要错杀**（§7.5）：漏掉的后果是多出一个看得见的口袋（用户能发现），
错杀的后果是真配体消失、页面上什么都没有（用户发现不了）。
所以这份名单只收「确定不是配体」的那些，名字有歧义的一概不收。

`NAG` 这类糖收进来是因为它们在多数晶体里是糖基化修饰而非配体——但糖苷酶/凝集素的
真实底物糖就会被一起筛掉，这是本轮认下来的代价。
"""


class ExportGeometryError(ValueError):
    """这一组坐标算不出口袋。**不返回一个看着合理的数**，直接说清哪里不对。"""


# ---------------------------------------------------------------------------
# 重原子
# ---------------------------------------------------------------------------
# `is_heavy` 的定义在 `pdbtext.py`：清洗结构与算口袋都要用它，只能有一份。
# 这里保留导出名，是因为判据与下游一直按 `export.is_heavy` 取。


def _heavy_coords(group: HeteroGroup) -> tuple[tuple[float, float, float], ...]:
    return tuple(atom.coord for atom in group.atoms if is_heavy(atom))


# ---------------------------------------------------------------------------
# 配体口径
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LigandFilter:
    """筛杂原子组的结果。**排除的东西要报出来**，否则用户分不清
    「真只有一个配体」还是「被筛掉了」（方案稿 §2.3.7）。"""

    kept: tuple[HeteroGroup, ...]
    excluded: tuple[tuple[str, str], ...]
    """(残基名, 排除原因) 的列表，按组在文件里出现的顺序。"""

    @property
    def counts(self) -> dict[str, int]:
        """各类排除各几个。原因字符串作为键。"""
        tally: dict[str, int] = {}
        for _name, reason in self.excluded:
            tally[reason] = tally.get(reason, 0) + 1
        return tally

    def describe(self) -> str:
        """一句给人看的话。没有排除时也要明说，不然读者以为这一段没跑。"""
        if not self.excluded:
            return "没有排除任何杂原子组"
        parts = "、".join(f"{reason} {count} 个" for reason, count in sorted(self.counts.items()))
        return f"排除了 {len(self.excluded)} 个杂原子组（{parts}）"


def ligand_groups(
    doc: PdbDocument, *, modified_names: Iterable[str] = ()
) -> LigandFilter:
    """挑出当配体看的杂原子组。

    四类排除，**顺序即优先级**（一个组只记最先命中的那条理由）：

    1. **水** —— 由 `hetero_groups` 排掉（`WATER_RESIDUES`）。水太多，不逐条记入清单。
    2. **修饰残基** —— `MODRES` 登记过的名字（`modified_names`）。它们写着 `HETATM`
       却是聚合物的一部分，当配体抽走等于给骨架挖掉一个残基。
    3. **单原子离子** —— `MONATOMIC_IONS`。判据是「这个名字且只有一个原子」：
       名字对上但成组的（某些金属簇）留下。
    4. **缓冲液 / 冷冻保护剂 / 糖基化残基** —— `BUFFER_LIKE`。

    回来的是 `LigandFilter`，带着排除清单——**用户看不到的就是没发生的**。

    **修饰残基要在这里自己数一遍**：`hetero_groups(exclude_names=...)` 会把它们
    直接排除掉，于是它们根本到不了下面那个循环，清单里就少了这一类。而「MSE 被当修饰
    残基排掉了」与「这个结构里没有 MSE」对用户是两件事，所以要单独走一趟把名字收齐。
    """
    modified = {name.upper() for name in modified_names}
    kept: list[HeteroGroup] = []
    excluded: list[tuple[str, str]] = []

    # 修饰残基先自己扫一遍收名字（`hetero_groups` 之后不会再看到它们）。
    reported: set[str] = set()
    for atom in doc.atoms:
        name = atom.resname.upper()
        if not atom.is_hetero or atom.is_water or name not in modified:
            continue
        if atom.resname in reported:
            continue
        reported.add(atom.resname)
        excluded.append((atom.resname, "修饰残基"))

    for group in hetero_groups(doc, exclude_names=modified):
        name = group.resname.upper()
        if name in MONATOMIC_IONS and group.size == 1:
            excluded.append((group.resname, "单原子离子"))
            continue
        if name in BUFFER_LIKE:
            excluded.append((group.resname, "缓冲液或糖"))
            continue
        if not _heavy_coords(group):
            # 全是氢的组（少见但合法）：没有任何重原子可以算距离。
            excluded.append((group.resname, "没有重原子"))
            continue
        kept.append(group)

    return LigandFilter(kept=tuple(kept), excluded=tuple(excluded))


# ---------------------------------------------------------------------------
# 距离
# ---------------------------------------------------------------------------
def min_distance(
    left: Sequence[Sequence[float]], right: Sequence[Sequence[float]]
) -> float:
    """两组坐标之间的最短距离（埃）。**只算重原子**是调用方的事——
    这里收的就是坐标本身，氢已经在上游滤掉了。

    任一组为空时**抛**，不返回 0：0 会被读成「贴在一起」，而真实含义是「没得算」。
    """
    if not left:
        raise ExportGeometryError("左边一组坐标是空的，最短距离无从算起")
    if not right:
        raise ExportGeometryError("右边一组坐标是空的，最短距离无从算起")

    best = math.inf
    for a in left:
        ax, ay, az = float(a[0]), float(a[1]), float(a[2])
        for b in right:
            dx = ax - float(b[0])
            dy = ay - float(b[1])
            dz = az - float(b[2])
            d2 = dx * dx + dy * dy + dz * dz
            if d2 < best:
                best = d2
    return math.sqrt(best)


def ligand_center(coords: Sequence[Sequence[float]]) -> tuple[float, float, float]:
    """坐标的算术平均，即一个配体的几何中心。

    **不是包围盒中心**——与 `HeteroGroup.center` 同一个口径（那边是给报告用的算均）。
    页面上 Mol\\* 画球用的就是这个点，所以两者必须一致。空坐标抛，不返回原点。
    """
    if not coords:
        raise ExportGeometryError("一个坐标都没有，中心定不出来")
    total = [0.0, 0.0, 0.0]
    for point in coords:
        for axis in range(3):
            total[axis] += float(point[axis])
    count = len(coords)
    return (total[0] / count, total[1] / count, total[2] / count)


# ---------------------------------------------------------------------------
# 聚类（并查集）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LigandCluster:
    """一簇配体。**`members` 是组的下标**（指回调用方给的那条序列），不是坐标。"""

    members: tuple[int, ...]
    groups: tuple[HeteroGroup, ...]
    resnames: tuple[str, ...]

    @property
    def size(self) -> int:
        return len(self.members)

    @property
    def coords(self) -> tuple[tuple[float, float, float], ...]:
        """簇里所有配体的**重原子**坐标。圈残基与定中心都从它算。"""
        points: list[tuple[float, float, float]] = []
        for group in self.groups:
            points.extend(_heavy_coords(group))
        return tuple(points)

    @property
    def center(self) -> tuple[float, float, float]:
        return ligand_center(self.coords)

    def describe(self) -> str:
        return f"{'+'.join(self.resnames)}（{self.size} 个配体，{len(self.coords)} 个重原子）"


class _Union:
    """并查集。路径压缩 + 按秩合并——纯粹为了别在几千个原子组上退化成平方。"""

    __slots__ = ("_parent", "_rank")

    def __init__(self, count: int) -> None:
        self._parent = list(range(count))
        self._rank = [0] * count

    def find(self, item: int) -> int:
        parent = self._parent
        root = item
        while parent[root] != root:
            root = parent[root]
        while parent[item] != root:  # 路径压缩
            parent[item], item = root, parent[item]
        return root

    def union(self, left: int, right: int) -> None:
        a, b = self.find(left), self.find(right)
        if a == b:
            return
        rank = self._rank
        if rank[a] < rank[b]:
            a, b = b, a
        self._parent[b] = a
        if rank[a] == rank[b]:
            rank[a] += 1


def cluster_ligands(
    groups: Sequence[HeteroGroup], gap: float = CLUSTER_GAP
) -> tuple[LigandCluster, ...]:
    """把配体分簇：**任意一对重原子**相距 ≤ `gap` 就算同一簇。

    **并查集，不是顺序贪心。** A-B-C 三点，A 近 B、B 近 C、A 远 C：顺序贪心会把 C
    分出去，而它们在几何上是连成一片的。长条位点里很常见，不是理论问题
    （方案稿 §2.3.5 记了这条）。并查集还有个附带好处——结果与遍历顺序无关，
    判据里有一条专门盯它。

    判据是原子对距离而不是中心距，理由同 `CLUSTER_GAP` 的注释。

    回来按「重原子数降序、其次残基名」排，**排序确定**（同一组输入必得同一顺序）。
    """
    if not groups:
        return ()

    heavy = [_heavy_coords(group) for group in groups]
    joint = _Union(len(groups))
    gap2 = float(gap) * float(gap)

    for i in range(len(groups)):
        for j in range(i + 1, len(groups)):
            if _within(heavy[i], heavy[j], gap2):
                joint.union(i, j)

    buckets: dict[int, list[int]] = {}
    for index in range(len(groups)):
        buckets.setdefault(joint.find(index), []).append(index)

    clusters = [
        LigandCluster(
            members=tuple(members),
            groups=tuple(groups[m] for m in members),
            resnames=tuple(groups[m].resname for m in members),
        )
        for members in buckets.values()
    ]
    clusters.sort(key=lambda c: (-len(c.coords), c.resnames, c.members))
    return tuple(clusters)


def _within(
    left: Sequence[Sequence[float]], right: Sequence[Sequence[float]], limit2: float
) -> bool:
    """任一对原子距离的平方 ≤ `limit2`。为了不每对都开根号。"""
    for a in left:
        ax, ay, az = a[0], a[1], a[2]
        for b in right:
            dx = ax - b[0]
            dy = ay - b[1]
            dz = az - b[2]
            if dx * dx + dy * dy + dz * dz <= limit2:
                return True
    return False


# ---------------------------------------------------------------------------
# 圈残基
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PocketResidue:
    """一个被口袋圈住的残基。`min_distance` 是**算出来的**，不是传进来的。"""

    chain: str
    number: str
    icode: str
    resname: str
    min_distance: float

    @property
    def key(self) -> ResidueKey:
        return ResidueKey(self.chain, self.number, self.icode)

    def as_dict(self) -> dict[str, object]:
        """`meta.json` 里 `pockets[].residues[]` 的形状。

        键名与 `runs/1iep-molstar/meta.json` 逐字一致（`resseq` / `resname`）——
        前端按这两个名字读，改一个字母就整块渲染不出来。
        """
        entry: dict[str, object] = {
            "chain": self.chain,
            "resseq": int(self.number) if self.number.isdigit() else self.number,
            "resname": self.resname,
            "min_distance": round(self.min_distance, 2),
        }
        if self.icode:
            entry["icode"] = self.icode
        return entry


def pocket_residues(
    doc: PdbDocument,
    ligand_coords: Sequence[Sequence[float]],
    radius: float = POCKET_RADIUS,
    *,
    chains: Iterable[str] | None = None,
) -> tuple[PocketResidue, ...]:
    """圈出配体周围 `radius` 埃以内的残基，带各自的最短距离。

    只算**聚合物**残基（`ATOM` 记录）：`HETATM` 里的水和别的配体不算——
    否则配体会互相把对方圈成「残基」。

    `chains` 给定时只算这几条链（P0 里一个复合物可能有多条链，受体只是其中一条）。

    **两侧都只算重原子**：配体那一侧由调用方滤（`ligand_groups` 顺手做了），残基这一侧
    在这里滤。氢必须两边都排掉——残基上的氢伸出来能比它的母原子更靠近配体
    （实测：`HA` 在 2.0 埃而它挂的 `CA` 在 3.0 埃），滤不干净就会出现
    「带氢的坐标算出 2.0、不带氢算出 3.0」这种同一份结构两个数的情况。
    而对接里认的距离是重原子之间的距离，2.0 那个数没有意义。

    `min_distance` 取该残基所有重原子到配体所有重原子的最短值，**保留两位小数**写进页面
    （与 `runs/1iep-demo/meta.json` 的 `2.67` 同一个精度）。

    `ligand_coords` 为空时抛——空口袋不是「零个残基」，是「没得算」。
    """
    if not ligand_coords:
        raise ExportGeometryError("配体一个重原子坐标都没有，圈不出残基")

    wanted = set(chains) if chains is not None else None
    radius2 = float(radius) * float(radius)

    buckets: dict[ResidueKey, list] = {}
    for atom in doc.atoms:
        if atom.is_hetero:
            continue
        if not is_heavy(atom):
            continue
        if wanted is not None and atom.chain not in wanted:
            continue
        buckets.setdefault(atom.key, []).append(atom)

    found: list[PocketResidue] = []
    for key, atoms in buckets.items():
        # 先按「任一原子进入半径」做粗筛，再算精确最短距离——粗筛只做平方比较。
        hit = False
        for atom in atoms:
            ax, ay, az = atom.x, atom.y, atom.z
            for point in ligand_coords:
                dx = ax - float(point[0])
                dy = ay - float(point[1])
                dz = az - float(point[2])
                if dx * dx + dy * dy + dz * dz <= radius2:
                    hit = True
                    break
            if hit:
                break
        if not hit:
            continue
        distances = tuple(atom.coord for atom in atoms)
        found.append(
            PocketResidue(
                chain=key.chain,
                number=key.number,
                icode=key.icode,
                resname=atoms[0].resname,
                min_distance=min_distance(distances, ligand_coords),
            )
        )

    found.sort(key=lambda item: (item.min_distance, item.chain, item.number, item.icode))
    return tuple(found)


# ---------------------------------------------------------------------------
# 跨复合物合并 / 接触计数
# ---------------------------------------------------------------------------
@dataclass
class _MergeSeed:
    """合并时的一条候选口袋。可变——合并就是往 `origins` 里追加。"""

    center: tuple[float, float, float]
    coords: tuple[tuple[float, float, float], ...]
    origins: list[dict] = field(default_factory=list)


def merge_pockets(
    pockets: Sequence[tuple[tuple[float, float, float], Sequence[Sequence[float]], dict]],
    radius: float = MERGE_RADIUS,
) -> list[dict]:
    """把多个复合物里算出的口袋按位置合并。

    每条输入是 `(中心, 重原子坐标, 来源信息)`；回来的是合并后的条目，每条带
    `centers` / `coords` / `origins`。**中心相距 ≤ `radius` 的并成一条**，
    来源信息全部保留（`complexes` 表要列全，见 §2.3.10）。

    合并用并查集，所以同样与输入顺序无关——两个来源隔着第三个来源时也能连起来。
    """
    seeds = [
        _MergeSeed(center=tuple(center), coords=tuple(coords), origins=[dict(origin)])
        for center, coords, origin in pockets
    ]
    if not seeds:
        return []

    joint = _Union(len(seeds))
    radius2 = float(radius) * float(radius)
    for i in range(len(seeds)):
        for j in range(i + 1, len(seeds)):
            dx = seeds[i].center[0] - seeds[j].center[0]
            dy = seeds[i].center[1] - seeds[j].center[1]
            dz = seeds[i].center[2] - seeds[j].center[2]
            if dx * dx + dy * dy + dz * dz <= radius2:
                joint.union(i, j)

    buckets: dict[int, list[int]] = {}
    for index in range(len(seeds)):
        buckets.setdefault(joint.find(index), []).append(index)

    merged: list[dict] = []
    for members in buckets.values():
        points: list[tuple[float, float, float]] = []
        origins: list[dict] = []
        for m in members:
            points.extend(seeds[m].coords)
            origins.extend(seeds[m].origins)
        merged.append(
            {
                "center": ligand_center(points) if points else seeds[members[0]].center,
                "coords": tuple(points),
                "origins": origins,
            }
        )

    merged.sort(key=lambda entry: (-len(entry["coords"]), entry["center"]))
    return merged


def contact_counts(
    ligand_coords: Sequence[Sequence[float]],
    residue_coords: Sequence[Sequence[float]],
    cutoff: float = 4.0,
) -> int:
    """有多少对配体原子—残基原子在 `cutoff` 埃以内。

    **本轮不写进 `meta.json`**（要真实位姿才算得准）。留着是因为「一个残基被几个
    原子夹住」在判断口袋松紧时有用，而且它同样是纯几何、不该交给模型心算。
    """
    if not ligand_coords or not residue_coords:
        return 0
    cutoff2 = float(cutoff) * float(cutoff)
    count = 0
    for a in ligand_coords:
        ax, ay, az = a[0], a[1], a[2]
        for b in residue_coords:
            dx = ax - b[0]
            dy = ay - b[1]
            dz = az - b[2]
            if dx * dx + dy * dy + dz * dz <= cutoff2:
                count += 1
    return count


def contacts_for(
    doc: PdbDocument,
    ligand_coords: Sequence[Sequence[float]],
    cutoff: float = 4.0,
) -> tuple[tuple[str, int], ...]:
    """每个残基各有多少个原子进入配体 `cutoff` 埃以内，按数量降序。

    与 `pocket_residues` 配着用：它回答「哪些残基在附近」，这一条回答「贴得多紧」。
    """
    if not ligand_coords:
        raise ExportGeometryError("配体一个重原子坐标都没有，接触无从算起")

    buckets: dict[ResidueKey, list] = {}
    for atom in doc.atoms:
        if atom.is_hetero or not is_heavy(atom):
            continue
        buckets.setdefault(atom.key, []).append(atom)

    tally: list[tuple[str, int]] = []
    for key, atoms in buckets.items():
        count = contact_counts(ligand_coords, tuple(atom.coord for atom in atoms), cutoff)
        if count:
            tally.append((f"{key}:{atoms[0].resname}", count))
    tally.sort(key=lambda item: (-item[1], item[0]))
    return tuple(tally)


# ---------------------------------------------------------------------------
# 运行目录：把口袋装配结果写成一页网页要的那几份文件
#
# 这一层是**装配点，不是算法**：口袋从哪来是 `pockets.py` 的事（P0 复合物 → 先验清单 → 空），
# 这里只负责按优先级去问、把答案写成 `meta.json` / `receptor.pdb` / `ligands/`，
# 再登记成 `artifact`。网页那一侧读的就是这三样。
# ---------------------------------------------------------------------------
RUN_META = "meta.json"
RUN_RECEPTOR = "receptor.pdb"
RUN_LIGANDS = "ligands"

RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
"""运行目录名的允许形状。

运行目录名会进 URL（`#/structure/<run_id>`），所以**不接受路径分隔符与 `..`**——
`../../etc` 这种输入不该有机会被拼进一个待创建目录的路径里。
"""

MAX_NAME_LEN = 120

PORT_START = 8860
PORT_TRIES = 20


def runs_dir() -> Path:
    """运行目录的根：**项目根**下的 `runs/`，与服务的默认扫描位置一致。

    **两边必须指向同一个地方**：服务按目录名扫描，写在这里的目录它才看得到；
    换一处，网页上就是空的，而写盘那一步又是「成功」的——用户看到的是
    「导出了但页面上没有」，这比直接报错难查得多。

    这里原先回的是 `vsagent/runs/`（当时 `_project_root()` 给的是
    `vsagent` 而不是仓根），而服务的两个入口（`tools/serve_web.py` 与
    `python -m vsagent.core.web`）默认扫的是仓根 `runs/`。结果是
    `write_run` 产出的目录**服务一直看不见**，两边各自的判据却都是绿的：
    写盘的判据查文件在不在，服务的判据查读数与它扫的那个目录一致。

    定案用仓根：仓库里已有的两个演示运行（`runs/1iep-demo`、`runs/1iep-molstar`）
    在那，服务的默认值也在那，要改的只有这一处。

    打包后这个根跟着可执行文件走（`paths.project_root()`），与 `corpus/` 同一个
    判断：按 `__file__` 算会落到解包临时目录里，导出的运行重启即消失。
    """
    return project_root() / "runs"


def _slug(text: str, *, fallback: str = "run") -> str:
    """把一段文字压成一个能进目录名与 URL 的短串。"""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (text or "").strip()).strip("-._")
    return cleaned[:48] or fallback


def _run_summary(name: str, target_pdb: str, chains: Sequence[str], ligand: str) -> str:
    parts = [name or "运行"]
    if target_pdb:
        parts.append(f"结构 {target_pdb}")
    if chains:
        parts.append(f"链 {''.join(chains)}")
    if ligand:
        parts.append(f"参考配体 {ligand}")
    return "・".join(parts)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写一份 JSON：临时文件 + `os.replace`。

    `meta.json` 是运行目录的提交标记；直接覆盖时中途失败会留下半截 JSON，
    网页端每次请求都重新读它，读到半截就是整页空白。`products.write_json_atomic`
    保持 `indent=2`、`ensure_ascii=False`、不写尾随换行，与旧实现逐字节一致。
    """
    products.write_json_atomic(path, payload)


INTERACTION_MODES = ("none", "top", "all")
INTERACTION_TOP = 8


def _overlay_meta_of(entry: Any) -> dict[str, Any]:
    try:
        payload = products.read_json(Path(str(entry.path)) / "comparison.json")
    except (OSError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    reference = dict(payload.get("reference") or {})
    candidate = dict(payload.get("candidate") or {})
    comparability = dict(payload.get("comparability") or {})
    return {
        "comparison": str(entry.handle),
        "reference": str(reference.get("ligand_id") or ""),
        "candidate": str(candidate.get("ligand_id") or ""),
        "comparable": bool(comparability.get("comparable")),
        "mode": str(comparability.get("mode") or ""),
    }


class WriteRunTool(Tool):
    """把「受体 + 口袋」写成一个运行目录，交给网页看。"""

    spec = ToolSpec(
        name="write_run",
        description=(
            "把一个受体（可选的对接产物）写成**运行目录**（`meta.json` / `receptor.pdb` / `ligands/`），"
            "登记成 artifact，网页端据此渲染结构页；两个 view 都会先做预处理。\n"
            "口袋来源：给了 `pockets` 直接用已登记的正式口袋集或单个口袋（`define_pocket` 的产物）；"
            "给了 `candidates` 就走先验（核对编号与链序列，"
            "按 CA 叠合后用共晶配体圈口袋，`source=ligand`）；显式给 `uniprot` 才搜该蛋白的带配体复合物。"
            "缺少有效数据时直接报错，不隐式跑完整分析。\n"
            "`uniprot` 是蛋白编号（如 P00519），**不是** PDB 编号；只给 `pdb_id` 会让主来源"
            "只剩手上这一份结构。center / score / min_distance 一律现算，不要自己编。\n"
            "返回运行目录的 artifact handle 与结构页地址，附本次处理摘要；"
            "失败时说明卡在哪一步，旧 meta.json 不会被改动。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "receptor": {
                    "type": "string",
                    "description": "受体条目，例如 receptor#1",
                },
                "ligands": {
                    "type": "string",
                    "description": "配体集条目，例如 ligandset#2；给了 docking 就别传",
                },
                "docking": {
                    "type": "string",
                    "description": "对接产物 handle，例如 artifact#4；会写入最佳位姿与分数",
                },
                "run_id": {
                    "type": "string",
                    "description": "运行目录名（字母数字与 . _ -），留空按 pdb_id 生成",
                },
                "uniprot": {
                    "type": "string",
                    "description": "蛋白的 UniProt 编号（如 P00519），主来源据此搜全部复合物",
                },
                "pdb_id": {
                    "type": "string",
                    "description": "PDB 条目号（如 1IEP），用于命名运行目录与标参考配体；缺省时沿受体血缘找",
                },
                "name": {"type": "string", "description": "运行显示名"},
                "candidates": {
                    "type": "string",
                    "description": (
                        "先验清单：PDB 编号，逗号或空格分隔（如 \"1M17,2ITY,4HJO\"）。"
                        "给了它就不再按 UniProt 检索复合物"
                    ),
                },
                "pockets": {
                    "type": "string",
                    "description": (
                        "正式口袋集或单个口袋 handle（define_pocket 的产物）。给了就直接用它，"
                        "不再自己算口袋——已登记的结果原样上网页"
                    ),
                },
                "affinity": {
                    "type": "string",
                    "description": (
                        "亲和力产物 handle（kind=affinity，score_affinity 的产物）。"
                        "与 docking 一起给；按分子 id 把 pK 写进 molecules[].affinity_pk"
                    ),
                },
                "comparison": {
                    "type": "string",
                    "description": "可选：pose_comparison 产物 handle，把叠合信息写入 provenance.overlay",
                },
                "interactions": {
                    "type": "string",
                    "enum": list(INTERACTION_MODES),
                    "description": (
                        "接触与作用：top（默认）所有位姿算几何接触与几何氢键、前 8 个再算 PLIP；"
                        "all 给全部位姿加 PLIP；none 不算"
                    ),
                },
                "view": {
                    "type": "string",
                    "enum": ["pockets", "structure"],
                    "description": "pockets（默认）算口袋；structure 只展示结构，不联网",
                },
            },
            "required": ["receptor"],
        },
    )
    primary_argument = "receptor"
    context_argument = "ledger"
    # 假设随运行目录一起导出：没有它，网页上看得到的只有分子与分数，
    # 而「为什么是这批」恰恰是这个项目的产出。
    task_argument = "state"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：write_run 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        # 假设整份导出（含已结的）：运行目录是留档，不是当下的工作台。
        state = arguments.get("state")
        hypotheses = tuple(getattr(state, "hypotheses", ()) or ())

        raw = arguments.get("receptor")
        if raw is None or str(raw).strip() == "":
            return ToolResult(
                output="缺少参数 receptor。先 registry 看清有哪份受体，再把它的 handle 传进来。",
                failed=True,
            )
        try:
            entry = ledger.get(raw)
            expect_handle(entry, ReceptorHandle, "receptor")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        # 受体坐标文件：raw 条目的 path 本身就是坐标文件；prepared 条目登记的是一条
        # **产物目录**（坐标在目录里的 receptor.pdb）。按 is_file() 一刀切会把后者判成
        # 「坐标文件不在了」——而它明明在，只是不在 path 这一个层级上。
        coordinate = _receptor_coordinate(entry)
        if coordinate is None:
            return ToolResult(output=_no_coordinate_note(entry), failed=True)

        # ---- 对接产物 / 配体集合（二选一）----
        docking_entry = None
        raw_docking = arguments.get("docking")
        if raw_docking is not None and str(raw_docking).strip() != "":
            try:
                docking_entry = ledger.get(raw_docking)
                expect_handle(docking_entry, ArtifactHandle, "docking")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)

        ligand_entries: list = []
        raw_ligands = arguments.get("ligands")
        if raw_ligands is not None and str(raw_ligands).strip() != "":
            try:
                ligand_entry = ledger.get(raw_ligands)
                expect_handle(ligand_entry, LigandSetHandle, "ligands")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            ligand_entries.append(ligand_entry)
        if docking_entry is not None and ligand_entries:
            return ToolResult(
                output="docking 已经带着配体集，不要再传 ligands；二选一。",
                failed=True,
            )
        comparison_entry = None
        raw_comparison = str(arguments.get("comparison") or "").strip()
        if raw_comparison:
            try:
                comparison_entry = ledger.get(raw_comparison)
                expect_handle(comparison_entry, ArtifactHandle, "comparison")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            if (
                str((comparison_entry.meta or {}).get("kind") or "")
                != "pose_comparison"
            ):
                return ToolResult(
                    output=f"{comparison_entry.handle} 不是 pose_comparison 产物。",
                    failed=True,
                )

        # ---- 目标与主键 ----
        meta = dict(entry.meta or {})
        uniprot = _uniprot_of(arguments.get("uniprot"), meta)
        pdb_id = _pdb_id_of(arguments.get("pdb_id"), meta)
        name = _name_of(arguments.get("name"), meta, entry)
        chains = _chains_of(meta, entry)
        view = str(arguments.get("view") or "pockets").strip().lower()
        if view not in ("pockets", "structure"):
            return ToolResult(
                output=f"view 只能是 pockets 或 structure，收到 {view!r}。",
                failed=True,
            )
        interactions_mode = str(arguments.get("interactions") or "top").strip().lower()
        if interactions_mode not in INTERACTION_MODES:
            return ToolResult(
                output=(
                    f"interactions 只能是 {'、'.join(INTERACTION_MODES)}，"
                    f"收到 {interactions_mode!r}。"
                ),
                failed=True,
            )

        # ---- 对接产物：在写任何文件之前校验完 ----
        docking_manifest: dict[str, Any] | None = None
        docking_results: list[dict[str, Any]] = []
        docking_skipped = 0
        if docking_entry is not None:
            try:
                docking_manifest, _root, docking_results, docking_skipped = _read_docking(
                    docking_entry, entry
                )
            except ValueError as error:
                return ToolResult(output=str(error), failed=True)

        # ---- 亲和力产物：同样在写盘之前校验 ----
        affinity_entry = None
        affinity_scores: dict[str, float] = {}
        affinity_provenance: dict[str, Any] | None = None
        raw_affinity = str(arguments.get("affinity") or "").strip()
        if raw_affinity:
            if docking_entry is None:
                return ToolResult(
                    output="affinity 要与 docking 一起给：没有位姿就没有可贴 pK 的分子。",
                    failed=True,
                )
            try:
                affinity_entry = ledger.get(raw_affinity)
                expect_handle(affinity_entry, ArtifactHandle, "affinity")
                affinity_scores, affinity_provenance = _read_affinity(
                    affinity_entry, entry
                )
            except Exception as error:  # LedgerError / ValueError
                return ToolResult(output=str(error), failed=True)
        if docking_entry is None:
            interactions_mode = "none"

        # ---- 取出受体文本，解析事实 ----
        try:
            text = coordinate.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            return ToolResult(
                output=f"读受体文件失败（{type(error).__name__}：{error}）", failed=True
            )

        # 受体条目没记链时（本地导入、老运行目录）从坐标本身认。不补这一步，
        # 页面拿到空链清单，`showChains([])` 会把整份结构清空——看着像加载失败。
        facts = structure.parse_pdb(text)
        if not chains:
            chains = tuple(facts.polymer_chains)

        # ---- 展示用的坐标：同一套预处理，口袋与结构两种模式都走 ----
        try:
            display = preprocess.clean_structure(
                text,
                chains=chains,
                modified_names=[name for name, _count in facts.modified],
            )
        except pdbtext.PdbEditError as error:
            return ToolResult(
                output=f"受体坐标无法按标准 PDB 列位解析：{error}", failed=True
            )

        # ---- 写盘 ----
        run_id = _run_id(
            arguments.get("run_id"), pdb_id, name, str(ledger.session_id or "")
        )
        asked = str(arguments.get("run_id") or "").strip()
        renamed = (
            f"运行目录重名：{asked} 已被别的会话写过，这次改存为 {run_id}（旧结果没被覆盖）。\n"
            if asked and run_id and run_id != asked
            else ""
        )
        if run_id is None:
            return ToolResult(
                output=(
                    f"运行目录名不合法：{arguments.get('run_id')!r}。"
                    "只接受字母数字与 . _ -（不能含斜杠或 ..），且以字母数字开头"
                ),
                failed=True,
            )

        # ---- 口袋：正式定义优先；其余来源必须显式给出，缺数据直接失败 ----
        from . import pockets as pockets_module

        note_parts: list[str] = []
        bundle = pockets_module.PocketBundle()
        p0_total = 0
        p0_used = 0
        verdicts: tuple = ()

        candidates = _candidates_of(arguments.get("candidates"))
        explicit_uniprot = str(arguments.get("uniprot") or "").strip()
        raw_pockets = str(arguments.get("pockets") or "").strip()
        pocket_set: Any = None
        if raw_pockets:
            try:
                pocket_set = ledger.get(raw_pockets)
                expect_handle(pocket_set, ArtifactHandle, "pockets")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            kind = str((pocket_set.meta or {}).get("kind") or "")
            if kind not in ("pockets", "pocket"):
                return ToolResult(
                    output=(
                        f"{pocket_set.handle} 不是正式口袋定义（kind={kind or '空'}）。"
                        "此步骤需要可用且属于当前对象的正式定义，当前仅有临时结果。"
                        "请核对对象归属和必要条件后，通过正式接口登记。"
                    ),
                    failed=True,
                )
            if not _pocket_belongs_to(pocket_set, entry):
                return ToolResult(
                    output=(
                        f"{pocket_set.handle} 不属于当前受体 {entry.handle}。"
                        "此步骤需要可用且属于当前对象的正式定义，当前仅有临时结果。"
                        "请核对对象归属和必要条件后，通过正式接口登记。"
                    ),
                    failed=True,
                )
        if view == "structure":
            # 结构展示**不碰口袋来源**：不算、不联网。用户要的是「看结构」。
            bundle = pockets_module.PocketBundle(
                origin="none",
                note="view=structure：只展示结构，未计算口袋",
            )
            note_parts.append(bundle.note)
        elif pocket_set is not None:
            kind = str((pocket_set.meta or {}).get("kind") or "")
            try:
                if kind == "pockets":
                    bundle = pockets_module.bundle_from_set(pocket_set)
                else:
                    bundle = pockets_module.bundle_from_pocket(pocket_set)
            except pockets_module.ToolError as error:
                return ToolResult(output=str(error), failed=True)
            note_parts.append(bundle.note)
            p0_total, p0_used = bundle.total, bundle.used
        elif candidates:
            # 显式先验清单：逐个核对编号与序列，逐条把结论报回去。
            bundle, verdicts = pockets_module.prior_pockets(
                receptor_text=text,
                candidates=candidates,
                receptor_chains=chains,
            )
            p0_total, p0_used = bundle.total, bundle.used
        elif explicit_uniprot:
            bundle = pockets_module.complex_pockets(
                uniprot=explicit_uniprot, receptor_chains=chains
            )
            p0_total, p0_used = bundle.total, bundle.used
        else:
            return ToolResult(
                output=(
                    "当前资料不足以核实所需对象。请明确缺少的数据范围，"
                    "并使用获准的数据来源补齐。已有材料足够时无需进行全面调查。"
                ),
                failed=True,
            )

        # ---- 参考配体：与 target.ligand 同名的簇才标 is_reference ----
        reference = _reference_ligand(pdb_id, ligand_entries, meta)
        _mark_reference(bundle.pockets, reference)

        # ---- 写盘 ----
        try:
            target = _prepare_run_dir(run_id)
            molecules = _write_ligands(target, ligand_entries)
            staging: Path | None = None
            poses: dict[str, Any] | None = None
            if docking_manifest is not None:
                # 先全部复制到 staging；这一步失败时旧 pose / 旧 meta 都没动。
                molecules, staging = _stage_docking_poses(
                    target, docking_results, chains
                )
            else:
                # 同一 run_id 上一次是对接结果、这一次没给 docking：旧 pose 必须清掉，
                # 否则目录里留着新 meta 不认识的位姿文件。
                for old in (target / RUN_LIGANDS).glob("pose-*.pdb"):
                    old.unlink()
            # 亲和力与相互作用都在写盘之前算：算不成时旧 meta 与旧 pose 都没动。
            if affinity_provenance is not None:
                try:
                    affinity_provenance = _apply_affinity(
                        molecules, affinity_scores, affinity_provenance
                    )
                except ValueError as error:
                    if staging is not None:
                        shutil.rmtree(staging, ignore_errors=True)
                    return ToolResult(
                        output=f"{error}；旧的 meta.json 没有被改动", failed=True
                    )
            interaction_report: dict[str, Any] | None = None
            if docking_manifest is not None and interactions_mode != "none":
                source_dir = staging if staging is not None else target
                try:
                    interaction_report = _apply_interactions(
                        molecules, display.text, source_dir, interactions_mode
                    )
                except Exception as error:  # 坐标解析、PLIP、文件读取
                    if staging is not None:
                        shutil.rmtree(staging, ignore_errors=True)
                    return ToolResult(
                        output=(
                            f"算相互作用失败（{type(error).__name__}：{error}）；"
                            "旧的 meta.json 没有被改动"
                        ),
                        failed=True,
                    )
            (target / RUN_RECEPTOR).write_text(
                display.text, encoding="utf-8", newline=""
            )
            if staging is not None:
                _commit_docking_poses(target, staging)
                poses = _poses_provenance(
                    docking_manifest,
                    docking_handle=str(docking_entry.handle),
                    written=len(molecules),
                    skipped=docking_skipped,
                )
            payload = _build_meta(
                run_id=run_id,
                name=name,
                pdb_id=pdb_id,
                uniprot=uniprot,
                chains=chains,
                reference=reference,
                bundle=bundle,
                ligands=molecules,
                prior=verdicts,
                poses=poses,
                view=view,
                preprocess_report=display.report,
                hypotheses=hypotheses,
                pocket_set=str(pocket_set.handle) if pocket_set is not None else "",
                affinity=affinity_provenance,
                interaction_report=interaction_report,
                session_id=ledger.session_id,
                overlay=(
                    _overlay_meta_of(comparison_entry)
                    if comparison_entry is not None
                    else None
                ),
            )
            _write_json(target / RUN_META, payload)
        except OSError as error:
            return ToolResult(
                output=(
                    f"写运行目录失败（{type(error).__name__}：{error}）；"
                    "旧的 meta.json 没有被改动"
                ),
                failed=True,
            )

        # ---- 登记成 artifact，父项挂受体 ----
        # 指纹必须按**目录**算，与 `ledger._file_state` 对账时用的是同一个函数；
        # 按 `json.dumps(payload)` 的文本算的话，两边永不相等，handle 一出生就是
        # `stale`——模型看到的是「这个产物可能已经坏了」，而它其实刚写完。
        # 也算在这里而不是 `_write_json` 之前：meta.json 落盘之后目录才是最终形态。
        artifact = ledger.add(
            "artifact",
            path=target,
            summary=_run_summary(name, pdb_id, chains, reference),
            fingerprint=fingerprint_path(target),
            parents=[entry.handle]
            + ([pocket_set.handle] if pocket_set is not None else [])
            + ([comparison_entry.handle] if comparison_entry is not None else []),
            meta={"kind": "run", "run_id": run_id, "origin": bundle.origin, "view": view},
        )

        docking_report = (
            _docking_summary(docking_manifest, molecules, docking_skipped)
            if docking_manifest is not None
            else None
        )
        docking_handle = str(docking_entry.handle) if docking_entry is not None else ""

        report = _run_report(
            artifact=artifact,
            target=target,
            bundle=bundle,
            p0_total=p0_total,
            p0_used=p0_used,
            uniprot=uniprot,
            reference=reference,
            note_parts=note_parts,
            prior=verdicts,
            docking=docking_report,
            view=view,
            preprocess_report=display.report,
        )
        if affinity_provenance is not None:
            report += (
                f"\n  亲和力：{affinity_provenance.get('matched', 0)} 个分子有 pK"
                f"（来源 {affinity_provenance.get('handle', '')}，"
                f"模型 {affinity_provenance.get('model') or '—'}）。"
            )
        if interaction_report is not None and interaction_report.get("mode") != "none":
            if interaction_report.get("plip_failed"):
                report += (
                    f"\n  相互作用：PLIP 没算成（{interaction_report.get('reason') or '原因见产物'}）；"
                    "几何接触与几何氢键仍然写进了页面。"
                )
            else:
                report += (
                    f"\n  相互作用：PLIP 算了 {interaction_report.get('plip_ok', 0)} 个位姿；"
                    "接触与作用已写进页面。"
                )
        return ToolResult(
            output=renamed + report,
            meta={
                "handle": str(artifact.handle),
                "run_id": run_id,
                "view": view,
                "origin": bundle.origin,
                "pockets": len(bundle.pockets),
                "total": p0_total,
                "used": p0_used,
                "docking": docking_handle,
                "molecules": len(molecules),
                "best_score": (
                    docking_report["best_score"] if docking_report else None
                ),
                "affinity": (
                    str(affinity_provenance.get("handle") or "")
                    if affinity_provenance is not None
                    else ""
                ),
                "interactions": (
                    str(interaction_report.get("mode") or "")
                    if interaction_report is not None
                    else "none"
                ),
            },
        )


# ---------------------------------------------------------------------------
# write_run 的取值小工具
# ---------------------------------------------------------------------------
def _uniprot_of(explicit: Any, meta: dict[str, Any]) -> str:
    value = str(explicit or "").strip()
    if value:
        return value
    return str(meta.get("uniprot") or meta.get("accession") or "").strip()


def _pdb_id_of(explicit: Any, meta: dict[str, Any]) -> str:
    value = str(explicit or "").strip()
    if value:
        return value.upper()
    return str(meta.get("pdb_id") or "").strip().upper()


def _name_of(explicit: Any, meta: dict[str, Any], entry: Any) -> str:
    value = str(explicit or "").strip()
    if value:
        return value[:MAX_NAME_LEN]
    title = str(meta.get("title") or "").strip()
    if title:
        return title[:MAX_NAME_LEN]
    return str(entry.summary or entry.handle)[:MAX_NAME_LEN]


def _receptor_coordinate(entry: Any) -> Path | None:
    """受体坐标文件的真实位置。

    raw 条目登记的就是坐标文件本身；prepared 条目登记的是**产物目录**，
    坐标在目录里（meta 的 `pdb_file`，默认 `receptor.pdb`）。
    """
    path = getattr(entry, "path", None)
    if path is None:
        return None
    if path.is_file():
        return path
    if not path.is_dir():
        return None
    meta = dict(getattr(entry, "meta", {}) or {})
    declared = str(meta.get("pdb_file") or "").strip()
    for candidate_name in (declared, RUN_RECEPTOR):
        if not candidate_name:
            continue
        candidate = path / candidate_name
        if candidate.is_file():
            return candidate
    return None


def _no_coordinate_note(entry: Any) -> str:
    """把「坐标文件不在」说清是哪一种：产物目录里没有，还是文件本身没了。"""
    path = getattr(entry, "path", None)
    if path is not None and path.is_dir():
        return (
            f"{entry.handle} 指向的产物目录里没有坐标文件（{path}）："
            "这份产物可能被覆盖或删过。用 registry 核对工作区，"
            "或回到原始结构（状态 raw 的那一条受体）重新准备一次。"
        )
    return (
        f"{entry.handle} 的坐标文件不在了（{path}）。"
        "先用 registry 核对工作区，或重新取一份结构。"
    )


def _chains_of(meta: dict[str, Any], entry: Any) -> tuple[str, ...]:
    """从受体条目的 meta 里挑出聚合物链，作为「只算受体那几条链」的默认依据。"""
    chains = meta.get("chains")
    if not isinstance(chains, list):
        return ()
    out: list[str] = []
    for item in chains:
        if isinstance(item, dict) and item.get("polymer"):
            chain_id = str(item.get("chain_id") or "")
            if chain_id:
                out.append(chain_id)
        elif isinstance(item, str) and item.strip():
            # prepared 受体的 meta 里是 `["A"]`，远端原始结构里是
            # `[{"chain_id": "A", "polymer": true}]`；两种都要认。
            out.append(item.strip())
    return tuple(out)


def _reference_ligand(pdb_id: str, ligand_entries: list, meta: dict[str, Any]) -> str:
    """参考配体代号：优先现成配体集合的名字，其次目标 meta 里的，最后空。"""
    names: list[str] = []
    for entry in ligand_entries:
        ligand_meta = dict(getattr(entry, "meta", {}) or {})
        name = str(ligand_meta.get("ligand") or ligand_meta.get("resname") or "").strip()
        if name:
            names.append(name)
    if names:
        return "+".join(names)
    return str(meta.get("ligand") or "").strip()


def _mark_reference(pockets: list[dict[str, Any]], reference: str) -> None:
    """把与参考配体同名的簇标上 `is_reference`。**只标第一个**，标多个就没有「参考」的意思了。"""
    if not reference:
        return
    wanted = {name.strip().upper() for name in reference.split("+") if name.strip()}
    for pocket in pockets:
        complexes = pocket.get("complexes")
        if not isinstance(complexes, list):
            continue
        for source in complexes:
            codes = {
                code.strip().upper()
                for code in str(source.get("ligand", "")).split("+")
                if code.strip()
            }
            if codes & wanted:
                pocket["is_reference"] = True
                pocket["rank"] = 1
                return


def _run_id(explicit: Any, pdb_id: str, name: str, owner: str = "") -> str | None:
    """运行目录名：显式给就用显式的，否则按 pdb_id 生成。不合法时返回 None。

    **同名分两种。** 同一会话重写同名目录是更新（旧 pose 会被清掉，那是
    `write_run` 一直支持的做法）；**另一个会话**写同一个名字则要另起一个目录，
    否则后者会把前者的留档悄悄抹掉（P-04 的遗留）。归属看 `meta.json` 里的
    `provenance.session_id`，与登记表判会话用的是同一个字段。
    """
    value = str(explicit or "").strip()
    if value:
        if not RUN_ID_PATTERN.match(value):
            return None
        return _free_name(value, owner)
    base = _slug(pdb_id or name, fallback="run")
    return _free_name(base, owner)


def _free_name(base: str, owner: str = "") -> str:
    """从 `base` 开始找一个能用的目录名。

    没被占用就用它；被占用但归属同一个会话，也用它（那是重写）；否则加 `-2/-3`。
    """
    candidate = base
    index = 2
    root = runs_dir()
    while (root / candidate).exists():
        if owner and _run_owner(root / candidate) == owner:
            return candidate
        candidate = f"{base}-{index}"
        index += 1
        if index > 999:
            break
    return candidate


def _run_owner(target: Path) -> str:
    """这个运行目录是哪个会话写的。读不出来就当没有归属（按别人的处理）。"""
    try:
        data = json.loads((target / RUN_META).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 坏 meta 不该让写目录失败
        return ""
    provenance = data.get("provenance") or {}
    return str(provenance.get("session_id") or "") if isinstance(provenance, dict) else ""


def _prepare_run_dir(run_id: str) -> Path:
    target = runs_dir() / run_id
    (target / RUN_LIGANDS).mkdir(parents=True, exist_ok=True)
    return target


def _write_ligands(target: Path, ligand_entries: list) -> list[dict[str, Any]]:
    """没有对接产物时 `molecules` 留空。

    配体集合在这一步只用于找参考配体（`_reference_ligand`），不往运行目录里复制
    任何文件。以前这里写 `{handle, name, file: ""}` 占位，前端读到 `score` 会直接
    抛异常——一份「打不开的运行目录」比空数组更糟。
    """
    del target, ligand_entries
    return []


def _read_docking(
    entry: Any, receptor_entry: Any
) -> tuple[dict[str, Any], Path, list[dict[str, Any]], int]:
    """校验 docking artifact，返回 `(manifest, 根目录, 可用结果, 跳过数)`。

    这一步在写任何文件之前跑：pose 路径不存在、受体不匹配都应当让旧运行目录
    保持原样，而不是先写一半再报错。
    """
    if str(getattr(entry, "meta", {}).get("kind") or "") != "docking":
        raise ValueError(
            "这是运行目录或其他产物，不是对接产物；docking 参数要的是 kind=docking 的 artifact"
        )
    root = getattr(entry, "path", None)
    if root is None or not Path(root).is_dir():
        raise ValueError("对接产物的目录不在了；重新跑 dock")
    root = Path(root).resolve()
    try:
        manifest = products.read_json(root / "manifest.json")
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(
            f"读对接 manifest 失败（{type(error).__name__}：{error}）"
        ) from error
    if (
        str(manifest.get("kind") or "") != "docking"
        or str(manifest.get("stage") or "") != "docking"
    ):
        raise ValueError("对接 manifest 不是 docking 状态；重新跑 dock")

    expected = str(getattr(receptor_entry, "fingerprint", "") or "")
    actual = str((manifest.get("receptor") or {}).get("fingerprint") or "")
    if expected and actual:
        if expected != actual:
            raise ValueError(
                "对接产物属于另一份受体（指纹不一致）；"
                "现有结果可供参考，但尚未改变当前正式对象。"
                "需要切换时由主控按用户授权通过正式状态接口执行。"
            )
    else:
        handle = str((manifest.get("receptor") or {}).get("handle") or "")
        if handle and handle != str(receptor_entry.handle):
            raise ValueError(
                f"对接产物属于 {handle}，本次给的是 {receptor_entry.handle}；不要跨受体混用"
            )

    usable: list[dict[str, Any]] = []
    skipped = 0
    for result in manifest.get("results") or []:
        if str(result.get("status") or "") != "ok":
            # no_pdb 这类有分数但没有位姿的记录：不写进运行目录，但要计数。
            skipped += 1
            continue
        relative = str(result.get("pose_pdb") or "")
        if not relative:
            skipped += 1
            continue
        source = (root / relative).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            raise ValueError(f"对接 manifest 指向的 pose 不存在或越界：{relative}")
        score = result.get("score")
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not math.isfinite(float(score))
        ):
            skipped += 1
            continue
        usable.append({**result, "_source": source, "score": float(score)})

    # 按 dock 给的 rank 排；没有 rank 的退回分数升序。写进运行目录后重新密集编号。
    usable.sort(
        key=lambda item: (
            int(item.get("rank") or 0) or 1_000_000,
            float(item["score"]),
            str(item.get("id") or ""),
        )
    )
    if not usable:
        raise ValueError(
            "对接产物里没有可用的 pose（status=ok 且 pose_pdb 存在的记录为零）；"
            "先看 dock 的 manifest.failures"
        )
    return manifest, root, usable, skipped


def _read_affinity(
    entry: Any, receptor_entry: Any
) -> tuple[dict[str, float], dict[str, Any]]:
    """校验 affinity artifact，返回 `(id -> pK, provenance)`。"""
    if str(getattr(entry, "meta", {}).get("kind") or "") != "affinity":
        raise ValueError(
            "affinity 参数要的是 kind=affinity 的产物；先跑 score_affinity"
        )
    root = getattr(entry, "path", None)
    if root is None or not Path(root).is_dir():
        raise ValueError("亲和力产物的目录不在了；重新跑 score_affinity")
    root = Path(root).resolve()
    try:
        manifest = products.read_json(root / "manifest.json")
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(
            f"读亲和力 manifest 失败（{type(error).__name__}：{error}）"
        ) from error
    if str(manifest.get("kind") or "") != "affinity":
        raise ValueError("亲和力 manifest 不是 affinity 状态；重新跑 score_affinity")

    expected = str(getattr(receptor_entry, "fingerprint", "") or "")
    actual = str((manifest.get("receptor") or {}).get("fingerprint") or "")
    if expected and actual and expected != actual:
        raise ValueError(
            "亲和力产物属于另一份受体（指纹不一致）；对当前受体重新打分"
        )

    scores: dict[str, float] = {}
    for result in manifest.get("results") or []:
        identifier = str(result.get("id") or "")
        try:
            pk = float(result.get("pk"))
        except (TypeError, ValueError):
            continue
        if identifier and math.isfinite(pk):
            scores[identifier] = pk
    if not scores:
        raise ValueError("亲和力产物里没有可用的 pK 记录")

    params = manifest.get("params") or {}
    model = manifest.get("model") or {}
    pocket = manifest.get("pocket") or {}
    return scores, {
        "handle": str(entry.handle),
        "source": str((manifest.get("ligands") or {}).get("handle") or ""),
        "model": str(model.get("handle") or ""),
        "aff_unit": str(params.get("aff_unit") or ""),
        "pocket_radius": params.get("pocket_radius"),
        "pocket_center": list(pocket.get("center") or []),
        "score_direction": "higher_is_better",
        "score_unit": "pK",
        "counts": dict(manifest.get("counts") or {}),
    }


def _apply_affinity(
    molecules: Sequence[dict[str, Any]],
    scores: dict[str, float],
    provenance: dict[str, Any],
) -> dict[str, Any]:
    """把 pK 贴到分子上。返回补了覆盖率的 provenance。"""
    matched = 0
    for molecule in molecules:
        identifier = str(molecule.get("id") or "")
        pk = scores.get(identifier)
        if pk is None:
            continue
        molecule["affinity_pk"] = float(pk)
        matched += 1
    if not matched:
        sample = "、".join(list(scores)[:3])
        raise ValueError(
            "亲和力产物与这份对接产物没有共同的分子 id"
            f"（亲和力里有 {sample} 等）；确认两次用的是同一批配体"
        )
    report = dict(provenance)
    report["matched"] = matched
    report["written"] = len(molecules)
    return report


def _apply_interactions(
    molecules: Sequence[dict[str, Any]],
    receptor_text: str,
    pose_dir: Path,
    mode: str,
) -> dict[str, Any]:
    """给每个位姿算接触与几何氢键，按 mode 决定哪几个再算 PLIP。

    这一步在 pose 换进运行目录**之前**跑：算不成时旧目录仍然是上一次那份完整结果。
    """
    from .interactions import compute

    top_ids = {str(item.get("id") or "") for item in list(molecules)[:INTERACTION_TOP]}
    requested = 0
    ok = 0
    failed = 0
    reason = ""
    for molecule in molecules:
        pose_name = Path(str(molecule.get("pose") or "")).name
        pose_path = pose_dir / pose_name
        want_plip = mode == "all" or (
            mode == "top" and str(molecule.get("id") or "") in top_ids
        )
        if want_plip:
            requested += 1
        result = compute(
            receptor_text,
            pose_path.read_text(encoding="utf-8", errors="replace"),
            want_plip=want_plip,
        )
        molecule["contacts"] = list(result.contacts)
        molecule["interactions"] = list(result.interactions)
        molecule["clashes"] = result.clashes
        if want_plip:
            if result.plip_ok:
                ok += 1
            else:
                failed += 1
                reason = reason or result.plip_reason
    return {
        "mode": mode,
        "plip_requested": requested,
        "plip_ok": ok,
        "plip_failed": failed,
        "reason": reason,
    }


def _stage_docking_poses(
    target: Path, results: Sequence[dict[str, Any]], chains: Sequence[str]
) -> tuple[list[dict[str, Any]], Path]:
    """把 pose 复制到 `ligands/.staging-*`，返回 `(molecules, staging)`。

    先全部复制成功再动旧文件：复制阶段失败时旧 `pose-*.pdb` 与旧 `meta.json`
    都还在，运行目录仍是上一次那份完整结果。
    """
    ligands_dir = target / RUN_LIGANDS
    ligands_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=ligands_dir))
    molecules: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    try:
        for index, result in enumerate(results, start=1):
            filename = f"pose-{index:02d}.pdb"
            shutil.copyfile(result["_source"], staging / filename)
            identifier = str(result.get("id") or f"LIG-{index:04d}")
            base = identifier
            suffix = 2
            while identifier.lower() in used_ids:
                identifier = f"{base}-{suffix}"
                suffix += 1
            used_ids.add(identifier.lower())
            molecules.append(
                {
                    "id": identifier,
                    "name": str(result.get("name") or identifier),
                    "score": float(result["score"]),
                    "pose": f"{RUN_LIGANDS}/{filename}",
                    "chain": chains[0] if chains else "",
                    "rank": index,
                }
            )
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return molecules, staging


def _commit_docking_poses(target: Path, staging: Path) -> None:
    """删除旧 `pose-*.pdb`，把 staging 里的新文件换到 `ligands/`。"""
    ligands_dir = target / RUN_LIGANDS
    for old in ligands_dir.glob("pose-*.pdb"):
        old.unlink()
    try:
        for staged in sorted(staging.iterdir()):
            os.replace(staged, ligands_dir / staged.name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _poses_provenance(
    manifest: dict[str, Any],
    *,
    docking_handle: str,
    written: int,
    skipped: int,
) -> dict[str, Any]:
    counts = manifest.get("counts") or {}
    engine = manifest.get("engine") or {}
    # 力场必须跟着走：Vina 引擎能跑三种力场，三种的分数**互不可比**
    # （官方文档明写 AutoDock 与 Vina 的分数不能互相比）。写死成 vina 的话，
    # 一份 AD4 的产物在网页上会自称 Vina，而两者差着好几个 kcal/mol 的量级。
    scoring = str(engine.get("scoring") or "vina")
    name = str(engine.get("name") or "vina")
    cnn_mode = str((manifest.get("scoring") or {}).get("cnn_scoring_mode") or "none")
    source = f"{name}:{scoring}"
    if name.lower() == "gnina":
        source = f"{source}:{cnn_mode}"
    return {
        "source": source,
        "engine": str(engine.get("version") or name or "vina"),
        "scoring": scoring,
        "cnn_scoring": cnn_mode,
        "execution": dict(manifest.get("execution") or {}),
        "score_direction": "lower_is_better",
        "score_unit": "kcal/mol",
        "ranked_by": "score",
        "receptor": str((manifest.get("receptor") or {}).get("handle") or ""),
        "ligandset": str((manifest.get("ligands") or {}).get("handle") or ""),
        "docking": str(docking_handle),
        "params": dict(manifest.get("params") or {}),
        "counts": {
            "docked": int(counts.get("docked") or 0),
            "failed": int(counts.get("failed") or 0),
            "written": written,
            "skipped": skipped,
        },
    }


def _docking_summary(
    manifest: dict[str, Any], molecules: Sequence[dict[str, Any]], skipped: int
) -> dict[str, Any]:
    counts = manifest.get("counts") or {}
    best = molecules[0] if molecules else None
    return {
        "written": len(molecules),
        "docked": int(counts.get("docked") or 0),
        "failed": int(counts.get("failed") or 0),
        "skipped": skipped,
        "best_score": float(best["score"]) if best else None,
        "best_id": str(best["id"]) if best else "",
    }


def _build_meta(
    *,
    run_id: str,
    name: str,
    pdb_id: str,
    uniprot: str,
    chains: Sequence[str],
    reference: str,
    bundle: Any,
    ligands: list[dict[str, Any]],
    prior: Sequence[Any] = (),
    poses: dict[str, Any] | None = None,
    view: str = "pockets",
    preprocess_report: Any = None,
    hypotheses: Sequence[Hypothesis] = (),
    pocket_set: str = "",
    affinity: dict[str, Any] | None = None,
    interaction_report: dict[str, Any] | None = None,
    session_id: str = "",
    overlay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """装配 `meta.json`。

    顶层键与 `runs/1iep-molstar/meta.json` 一致：
    `run_id` / `target` / `structure` / `reference_ligand` / `pockets` / `molecules` / `provenance`。
    **不要加新的顶层键**——判据按「与演示数据同键」核对，多一个键就会报出来。
    先验清单的取证结论因此挂在 `provenance.pockets.prior` 里，那是已有键的内层；
    本次的 `view` 与预处理报告同理，挂在 `provenance` 下。
    """
    pockets = [dict(pocket) for pocket in bundle.pockets]
    _label_pockets(pockets)
    payload: dict[str, Any] = {
        "run_id": run_id,
        "target": {
            "name": name,
            "pdb_id": pdb_id,
            "chains": list(chains),
            "reference_chain": chains[0] if chains else "",
            "ligand": reference,
        },
        "structure": RUN_RECEPTOR,
        "reference_ligand": f"{RUN_LIGANDS}/{reference}.pdb" if reference else "",
        "pockets": pockets,
        "molecules": ligands,
        "provenance": {
            "view": view,
            # 产出它的会话。历史页靠这一项把运行目录挂回会话，结构页靠它写
            # 「这次结构是哪次任务做出来的」——没有这一项，两边都只能靠猜。
            **({"session_id": session_id} if session_id else {}),
            "pockets": {
                "method": _origin_method(bundle.origin),
                "origin": bundle.origin,
                "note": bundle.note,
                "total": bundle.total,
                "used": bundle.used,
                "excluded": dict(bundle.excluded or {}),
                "sources": list(bundle.sources or []),
                "pdb_id": pdb_id,
                "uniprot": uniprot,
                # 口袋集直接搬过来时，网页上那份口袋与聊天里说的是同一份：记下它从哪来。
                **({"from": pocket_set} if pocket_set else {}),
            },
        },
    }
    if preprocess_report is not None:
        payload["provenance"]["preprocess"] = preprocess_report.as_dict()
    # 假设挂在 provenance 下而不是新增顶层键：顶层键与演示数据同键是判据的一部分
    # （见本函数说明），而「为什么是这批分子」本来就属于来源与依据。
    if hypotheses:
        payload["provenance"]["hypotheses"] = [item.to_dict() for item in hypotheses]
    if prior:
        payload["provenance"]["pockets"]["prior"] = [
            {
                "pdb_id": item.pdb_id,
                "state": item.state,
                "reason": item.reason,
                "pair": item.pair,
                "identity": item.identity,
                "coverage": item.coverage,
                "rmsd": item.rmsd,
                "ligands": list(item.ligands),
            }
            for item in prior
        ]
    if poses is not None:
        if interaction_report is not None:
            poses = {**poses, "interactions": interaction_report}
        payload["provenance"]["poses"] = poses
    if affinity is not None:
        payload["provenance"]["affinity"] = affinity
    if overlay is not None:
        payload["provenance"]["overlay"] = overlay
    return payload


def _label_pockets(pockets: list[dict[str, Any]]) -> None:
    """给缺 `id` / `label` 的口袋补上。

    页面按 `pocket.id` 与 `pocket.label` 渲染口袋列表，缺了会显示成 `undefined`
    ——而复合物与先验清单这两侧出来的口袋本来就没有这两个字段（预测那一侧有，
    编号就是预测给的排名）。补在这里而不是在各自的来源里，因为「第几个」只有
    排完序才知道，而排序发生在装配 `meta.json` 之前。
    """
    for index, pocket in enumerate(pockets, start=1):
        pocket.setdefault("id", f"P{index}")
        if pocket.get("label"):
            continue
        names = _pocket_ligand_names(pocket)
        pocket["label"] = f"{names} 位点" if names else f"口袋 {index}"


def _pocket_ligand_names(pocket: dict[str, Any]) -> str:
    """这个口袋是从哪些配体代号圈出来的，按出现顺序去重。"""
    complexes = pocket.get("complexes")
    if not isinstance(complexes, list):
        return ""
    names: list[str] = []
    for item in complexes:
        if not isinstance(item, dict):
            continue
        for code in str(item.get("ligand") or "").split("+"):
            code = code.strip()
            if code and code not in names:
                names.append(code)
    return "+".join(names)


def _candidates_of(explicit: Any) -> tuple[str, ...]:
    """把先验清单那段文字切成编号，按出现顺序去重。空串与重复项都丢掉。"""
    text = str(explicit or "").strip()
    if not text:
        return ()
    out: list[str] = []
    for token in re.split(r"[\s,;、]+", text):
        code = token.strip().upper()
        if code and code not in out:
            out.append(code)
    return tuple(out)



def _pocket_belongs_to(pocket_entry: Any, receptor_entry: Any) -> bool:
    """正式口袋/集合必须明确属于当前受体，避免把别的结构定义导出到这份受体下。"""
    declared = str((getattr(pocket_entry, "meta", {}) or {}).get("receptor") or "").strip()
    if declared:
        return declared == str(receptor_entry.handle)
    parents = [str(item) for item in (getattr(pocket_entry, "parents", ()) or ())]
    return bool(parents) and str(receptor_entry.handle) in parents


def _origin_method(origin: str) -> str:
    return {
        "complex": "rcsb-complex",
        "aligned": "prior-aligned",
        "none": "",
    }.get(origin, "")


def _run_files(target: Path, limit: int = 8) -> str:
    """运行目录顶层有什么：文件名照列，目录带上子项数。

    为什么要写进返回：`write_run` 之后最常被问的一句就是「里面有哪些文件」。
    不列的话模型要么答「不知道」，要么再跑一次 `ls` —— 而那次 `ls` 只是把
    磁盘上已经数得出来的东西重新描述一遍。四条上下文探针里，artifact 那一问
    就卡在这里（见 `docs/history.md` §1.1）。
    """
    try:
        entries = sorted(target.iterdir(), key=lambda item: item.name)
    except OSError:
        return ""
    parts: list[str] = []
    for entry in entries[:limit]:
        if entry.is_dir():
            try:
                count = sum(1 for _ in entry.iterdir())
            except OSError:
                parts.append(f"{entry.name}/")
                continue
            parts.append(f"{entry.name}/（{count} 项）")
        else:
            parts.append(entry.name)
    if len(entries) > limit:
        parts.append(f"另有 {len(entries) - limit} 项")
    return "、".join(parts)


def _run_report(
    *,
    artifact: Any,
    target: Path,
    bundle: Any,
    p0_total: int,
    p0_used: int,
    uniprot: str,
    reference: str,
    note_parts: list[str],
    prior: Sequence[Any] = (),
    docking: dict[str, Any] | None = None,
    view: str = "pockets",
    preprocess_report: Any = None,
) -> str:
    # 延迟导入：`align` 与 `pockets` 都不在模块顶层引，避免绕回成环。
    from . import align as align_module

    lines = [f"已写出运行目录 {target}，登记为 {artifact.handle}。"]
    files = _run_files(target)
    if files:
        # 写成「结果文件」而不是「文件」：`is_key_line` 认的是**行首**的几个词
        # （结论 / 结果 / 命中……）。这一行是这次调用的产出一览，本来就属于「结论」；
        # 不带这个词的话，它会被当成过程输出清掉——实测压缩之后模型就答不出
        # 「里面有哪些文件」了，而这正是它最常被问的一句。
        lines.append(f"  结果文件：{files}")
    if view == "structure":
        lines.append(
            "  展示模式：只展示结构（未计算口袋、未联网）。"
            "要口袋就把 view 改成 pockets 再写一次。"
        )
    elif bundle.pockets:
        lines.append(f"  口袋来源：已登记的正式口袋定义，共 {len(bundle.pockets)} 个口袋。")
    else:
        lines.append(
            f"  口袋来源：{bundle.origin}（{_origin_label(bundle.origin)}）"
            f"，共 {len(bundle.pockets)} 个口袋。"
        )
    if preprocess_report is not None:
        # 前缀写「受体预处理」而不是「结构预处理」：末尾还有一行「配体集累计」，
        # 两行都叫「杂原子组」时，10 与 45 并排读起来像自相矛盾（P3-4）。
        lines.append("  受体预处理：" + preprocess_report.describe() + "。")
    if view == "structure":
        if reference:
            lines.append(f"  参考配体：{reference}。")
        if docking:
            best = docking.get("best_score")
            best_text = (
                f"最佳 {best:.2f} kcal/mol（{docking.get('best_id') or '—'}）"
                if isinstance(best, (int, float))
                else "没有可比较的分数"
            )
            lines.append(
                f"  对接：{docking.get('written', 0)} 个位姿写入 {RUN_LIGANDS}/，{best_text}。"
            )
        lines.append("  提示：用 open_viewer 打开这一份看结构。")
        return "\n".join(lines)
    if bundle.origin == "aligned":
        lines.append(
            f"  先验清单：共 {p0_total} 个编号，通过核对并使用 **{p0_used} 个**"
            "（逐个核对了编号是否存在、链序列是不是受体序列，再按 CA 原子叠合）。"
        )
    elif bundle.origin == "complex":
        lines.append(
            f"  主来源：UniProt {uniprot} 名下**搜到 {p0_total} 个**带配体复合物，"
            f"本次下载并使用 **{p0_used} 个**（只报 used 会让人以为这个蛋白只有这么多）。"
        )
    elif bundle.pockets:
        lines.append("  口袋来自已登记的正式定义。")
    else:
        lines.append("  来源都没有给出结果。")
    if note_parts:
        lines.append("  说明：" + "；".join(part for part in note_parts if part))
    elif bundle.note:
        lines.append("  说明：" + bundle.note)

    if prior:
        lines.extend(align_module.describe(prior))
        lines.append(
            "  提示：剔除的编号不要直接拿去用；要换清单就再调一次本工具，"
            "把新的编号写进 candidates。"
        )

    excluded = dict(bundle.excluded or {})
    if excluded:
        total = sum(excluded.values())
        detail = "、".join(f"{reason} {count} 个" for reason, count in sorted(excluded.items()))
        # 「配体集累计」是**另一个对象、另一个阶段**：上面那一行数的是受体 PDB 里的
        # 杂原子组，这里数的是候选复合物的配体集。两处都叫「杂原子组」而不说对象时，
        # 10 与 45 并排看着像对不上（P3-4）。
        lines.append(f"  配体集累计：筛掉 {total} 个杂原子组（{detail}）。")
    lines.append(
        "  提示：参考配体留空时页面不标 is_reference；用 open_viewer 打开这一份看结构。"
    )
    if reference:
        lines.append(f"  参考配体：{reference}（同名的簇已标 is_reference）。")
    if docking:
        best = docking.get("best_score")
        if isinstance(best, (int, float)):
            best_text = f"最佳 {best:.2f} kcal/mol（{docking.get('best_id') or '—'}）"
        else:
            best_text = "没有可比较的分数"
        lines.append(
            f"  对接：{docking.get('written', 0)} 个位姿写入 {RUN_LIGANDS}/，"
            f"{best_text}；失败 {docking.get('failed', 0)}、"
            f"跳过 {docking.get('skipped', 0)}。"
        )
        lines.append(
            "  提示：分数越低越好，只能在同一受体、同一盒子内比较，不是结合自由能。"
        )
    return "\n".join(lines)


def _origin_label(origin: str) -> str:
    return {
        "complex": "实验复合物共晶配体，实测事实",
        "aligned": "先验清单取证后叠合的共晶配体，实测事实",
        "none": "没有可用来源，口袋留空",
    }.get(origin, origin)


PAGE_FILE = "page.json"


def _overlay_pose_ref(summary: dict[str, Any]) -> Any:
    from . import pose_resolver

    source = str(summary.get("source_ref") or "").strip()
    ligand_id = str(summary.get("ligand_id") or "").strip() or None
    pose_index = summary.get("pose_index")
    if isinstance(pose_index, int) and not isinstance(pose_index, bool):
        return pose_resolver.PoseRef(
            source=source, molecule=ligand_id, pose_index=pose_index
        )
    return pose_resolver.PoseRef(source=source, ligand_id=ligand_id)


def _feature_pdb_line(
    serial: int, chain: str, seq: int, point: Sequence[Any]
) -> str:
    x, y, z = (float(point[index]) for index in range(3))
    return (
        f"HETATM{serial:>5} {'C1':<4} {'FEA':>3} {chain}{seq:>4}    "
        f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          C \n"
    )


def _overlay_from_comparison(
    ledger: SessionLedger, entry: Any, workspace: Any
) -> tuple[dict[str, Any], dict[str, str]]:
    from . import align, interactions, pose_compare, pose_resolver

    comparison = products.read_json(Path(str(entry.path)) / "comparison.json")
    if not isinstance(comparison, dict):
        raise ValueError("comparison.json 不是对象")
    reference_summary = dict(comparison.get("reference") or {})
    candidate_summary = dict(comparison.get("candidate") or {})
    reference_pose = pose_resolver.resolve_pose(
        ledger, workspace, _overlay_pose_ref(reference_summary)
    )
    candidate_pose = pose_resolver.resolve_pose(
        ledger, workspace, _overlay_pose_ref(candidate_summary)
    )
    comparability = pose_compare.assess_comparability(reference_pose, candidate_pose)
    transform = comparability.get("transform")
    candidate_atoms = candidate_pose.ligand_atoms
    if transform is not None:
        candidate_atoms = align.transform_atoms(
            candidate_pose.ligand_atoms,
            transform["matrix"],
            transform["offset"],
        )
    reference_text = reference_pose.ligand_text or "".join(
        str(atom.line) for atom in reference_pose.ligand_atoms
    )
    candidate_text = "".join(str(atom.line) for atom in candidate_atoms)
    receptor_text = reference_pose.receptor_text
    reference_result = interactions.compute(
        receptor_text, reference_text, want_hbond=True, want_plip=True
    )
    candidate_result = interactions.compute(
        receptor_text, candidate_text, want_hbond=True, want_plip=True
    )

    def interaction_items(result: Any, side: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for item in result.interactions:
            items.append(
                {
                    "side": side,
                    "kind": str(item.get("kind") or ""),
                    "label": str(item.get("label") or ""),
                    "residue": str(item.get("residue") or ""),
                    "distance": item.get("distance"),
                    "ligand_atom": str(item.get("ligand_atom") or ""),
                    "detail": str(item.get("detail") or ""),
                    "a": dict(item.get("a") or {}),
                    "b": dict(item.get("b") or {}),
                }
            )
        return items

    metrics = dict(comparison.get("metrics") or {})
    pharmacophore = dict(metrics.get("pharmacophore") or {})
    matched_pairs = list(pharmacophore.get("matched_pairs") or [])
    feature_rows: list[str] = []
    feature_pairs: list[dict[str, Any]] = []
    for index, pair in enumerate(matched_pairs, start=1):
        ref_point = pair.get("ref_point") or [0.0, 0.0, 0.0]
        cand_point = pair.get("cand_point") or [0.0, 0.0, 0.0]
        feature_rows.append(_feature_pdb_line(index * 2 - 1, "R", index, ref_point))
        feature_rows.append(_feature_pdb_line(index * 2, "C", index, cand_point))
        feature_pairs.append(
            {
                "type": str(pair.get("type") or ""),
                "distance": pair.get("distance"),
                "a": {
                    "auth_asym_id": "R",
                    "auth_seq_id": index,
                    "auth_comp_id": "FEA",
                    "auth_atom_id": "C1",
                },
                "b": {
                    "auth_asym_id": "C",
                    "auth_seq_id": index,
                    "auth_comp_id": "FEA",
                    "auth_atom_id": "C1",
                },
            }
        )
    interaction_metrics = dict(metrics.get("interaction") or {})
    shape_metrics = dict(metrics.get("shape") or {})
    mapping_metrics = dict(metrics.get("mapping") or {})
    overlay = {
        "schema_version": 1,
        "kind": "overlay",
        "comparison": str(entry.handle),
        "receptor": {"file": "receptor.pdb"},
        "reference": {
            "label": str(reference_summary.get("ligand_id") or "参考"),
            "source_ref": str(reference_summary.get("source_ref") or ""),
            "evidence_class": str(reference_summary.get("evidence_class") or ""),
            "file": "reference.pdb",
        },
        "candidate": {
            "label": str(candidate_summary.get("ligand_id") or "候选"),
            "source_ref": str(candidate_summary.get("source_ref") or ""),
            "evidence_class": str(candidate_summary.get("evidence_class") or ""),
            "file": "candidate.pdb",
        },
        "features": {
            "file": "features.pdb" if feature_pairs else "",
            "pairs": feature_pairs,
        },
        "interactions": interaction_items(reference_result, "reference")
        + interaction_items(candidate_result, "candidate"),
        "comparability": comparability,
        "metrics": {
            "shape": {
                "available": shape_metrics.get("available"),
                "jaccard": shape_metrics.get("jaccard"),
                "dice": shape_metrics.get("dice"),
            },
            "mapping": {
                "available": mapping_metrics.get("available"),
                "rmsd": mapping_metrics.get("rmsd"),
                "reason": mapping_metrics.get("reason"),
            },
            "interaction": {
                "available": interaction_metrics.get("available"),
                "jaccard_ifp": interaction_metrics.get("jaccard_ifp"),
                "partial": interaction_metrics.get("partial"),
            },
            "pharmacophore": {
                "available": pharmacophore.get("available"),
                "matched_count": pharmacophore.get("matched_count"),
                "ref_feature_count": pharmacophore.get("ref_feature_count"),
                "cand_feature_count": pharmacophore.get("cand_feature_count"),
                "tolerance": pharmacophore.get("tolerance"),
            },
        },
        "limitations": list(comparison.get("limitations") or []),
    }
    files = {
        "receptor.pdb": receptor_text,
        "reference.pdb": reference_text,
        "candidate.pdb": candidate_text,
        "features.pdb": "".join(feature_rows),
    }
    return overlay, files


def _record_overlay_page(
    ledger: SessionLedger, entry: Any, viewer: Any, workspace: Any
) -> ToolResult:
    try:
        overlay, files = _overlay_from_comparison(ledger, entry, workspace)
    except Exception as error:
        return ToolResult(output=f"读取构象比较产物失败：{error}", failed=True)
    params = {
        "schema_version": 1,
        "comparison": str(entry.handle),
        "comparison_fingerprint": str(entry.fingerprint or ""),
        "view_kind": "overlay",
    }
    required = (
        "overlay.json",
        products.PARAMS_FILE,
        "receptor.pdb",
        "reference.pdb",
        "candidate.pdb",
    )
    try:
        target, reused = products.content_dir(
            runs_dir() / "views", "pose-overlay", params, required
        )
        if not reused:
            products.write_json_atomic(target / "overlay.json", overlay)
            for name, text in files.items():
                if text:
                    products.write_text_atomic(target / name, text)
            products.write_json_atomic(target / products.PARAMS_FILE, params)
    except OSError as error:
        return ToolResult(
            output=f"登记叠合视图页失败（{type(error).__name__}：{error}）",
            failed=True,
        )
    view_id = target.name
    route = f"#/overlay/{quote(view_id, safe='')}"
    port = _resolve_port(viewer)
    url = f"http://127.0.0.1:{port}/{route}" if port else ""
    fingerprint = fingerprint_path(target)
    existing = ledger.find(
        kind="artifact", fingerprint=fingerprint, include_archived=True
    )
    page_entry = next(
        (
            item
            for item in existing
            if str(item.meta.get("kind") or "") == "view"
        ),
        None,
    )
    if page_entry is None:
        page_entry = ledger.add(
            "artifact",
            path=target,
            summary=f"叠合视图页 · {entry.handle}",
            fingerprint=fingerprint,
            parents=[entry.handle],
            meta={
                "kind": "view",
                "stage": "view",
                "tool": "record_view_page",
                "view_kind": "overlay",
                "comparison": str(entry.handle),
                "route": route,
                "url": url,
                "file": "overlay.json",
            },
        )
    where = url or "服务未启动，地址暂时留空"
    return ToolResult(
        output=(
            f"叠合视图页已登记：{page_entry.handle}。\n"
            f"参考：{overlay['reference']['label']}；候选：{overlay['candidate']['label']}。\n"
            f"相互作用 {len(overlay['interactions'])} 条，药效匹配 {len(overlay['features']['pairs'])} 对。\n"
            f"地址：{where}\n"
            f"路由：{route}"
        ),
        meta={
            "handle": str(page_entry.handle),
            "reused": reused,
            "comparison": str(entry.handle),
            "view_kind": "overlay",
            "route": route,
            "url": url,
        },
    )


class RecordViewPageTool(Tool):
    """把一次查看登记成可引用的产物，报告里用句柄引用。"""

    spec = ToolSpec(
        name="record_view_page",
        description=(
            "这个结构页面要作为交付物留下句柄吗？\n"
            "输入：run 填运行、结构全景或 pose_comparison 产物；后两者之外可给 pocket 与 molecule"
            "（最多一个），view 取 local 或 whole。\n"
            "输出：kind=view 的 artifact，里面记页面路由、地址与查看条件；pose_comparison 生成"
            "参考与候选叠合页（含关键相互作用与药效匹配线），报告引用它的句柄。\n"
            "边界：只登记页面，不改运行目录与结构数据；服务没启动时地址留空，路由仍可查。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "run": {
                    "type": "string",
                    "description": "运行目录或结构全景的 artifact 句柄（artifact#3）",
                },
                "pocket": {
                    "type": "string",
                    "description": "口袋编号，例如 P2；与 molecule 最多给一个",
                },
                "molecule": {
                    "type": "string",
                    "description": "分子 id，例如 mol-7；与 pocket 最多给一个",
                },
                "view": {
                    "type": "string",
                    "enum": ["local", "whole"],
                    "description": "口袋取景，默认 local（局部）；whole 是整份结构",
                },
            },
            "required": ["run"],
            "additionalProperties": False,
        },
    )
    primary_argument = "run"
    context_argument = "ledger"
    viewer_argument = "viewer"
    workspace_argument = "workspace"
    workspace_optional = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        viewer = arguments.get("viewer")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：record_view_page 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        raw = str(arguments.get("run") or "").strip()
        if not raw:
            return ToolResult(output="缺少参数 run：要登记的是哪一份产物的页面。", failed=True)
        try:
            entry = ledger.get(raw)
            expect_handle(entry, ArtifactHandle, "run")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        pocket = str(arguments.get("pocket") or "").strip()
        molecule = str(arguments.get("molecule") or "").strip()
        if pocket and molecule:
            return ToolResult(
                output="pocket 与 molecule 最多给一个：一次页面只定位一处。",
                failed=True,
            )
        view = str(arguments.get("view") or "local").strip().lower()
        if view not in ("local", "whole"):
            return ToolResult(
                output=f"view 只能是 local / whole，收到 {view!r}", failed=True
            )

        meta = entry.meta or {}
        if str(meta.get("kind") or "") == "pose_comparison":
            if pocket or molecule:
                return ToolResult(
                    output="叠合视图页不接受 pocket 或 molecule：它同时显示参考与候选。",
                    failed=True,
                )
            return _record_overlay_page(
                ledger, entry, viewer, arguments.get("workspace")
            )
        run_id = str(meta.get("run_id") or (entry.path.name if entry.path else ""))
        survey_id = str(meta.get("survey_id") or "")
        if survey_id:
            if pocket or molecule:
                return ToolResult(
                    output="结构全景没有口袋或分子坐标，不能带 pocket / molecule。",
                    failed=True,
                )
            route = f"#/survey/{quote(survey_id, safe='')}"
        elif run_id:
            route = f"#/structure/{quote(run_id, safe='')}"
            if molecule:
                route += f"?molecule={quote(molecule, safe='')}"
            elif pocket:
                route += f"?pocket={quote(pocket, safe='')}&view={view}"
        else:
            return ToolResult(
                output=f"{entry.handle} 没有网页视图：它不是运行目录或结构全景。",
                failed=True,
            )

        port = _resolve_port(viewer)
        url = f"http://127.0.0.1:{port}/{route}" if port else ""
        params = {
            "schema_version": 1,
            "run": str(entry.handle),
            "run_fingerprint": str(entry.fingerprint or ""),
            "route": route,
            "pocket": pocket,
            "molecule": molecule,
            "view": view,
        }
        root = runs_dir() / "views"
        try:
            target, reused = products.content_dir(
                root,
                f"{run_id or survey_id}-page",
                params,
                (PAGE_FILE, products.PARAMS_FILE),
            )
            if not reused:
                page = {
                    "schema_version": 1,
                    "kind": "view",
                    "run": str(entry.handle),
                    "run_id": run_id,
                    "survey_id": survey_id,
                    "route": route,
                    "url": url,
                    "pocket": pocket,
                    "molecule": molecule,
                    "view": view,
                    "session_id": ledger.session_id,
                }
                products.write_json_atomic(target / PAGE_FILE, page)
                products.write_json_atomic(target / products.PARAMS_FILE, params)
        except OSError as error:
            return ToolResult(
                output=f"登记视图页失败（{type(error).__name__}：{error}）",
                failed=True,
            )

        fingerprint = fingerprint_path(target)
        existing = ledger.find(
            kind="artifact", fingerprint=fingerprint, include_archived=True
        )
        page_entry = next(
            (
                item
                for item in existing
                if str(item.meta.get("kind") or "") == "view"
            ),
            None,
        )
        if page_entry is None:
            page_entry = ledger.add(
                "artifact",
                path=target,
                summary=f"视图页 · {run_id or survey_id} · {route}",
                fingerprint=fingerprint,
                parents=[entry.handle],
                meta={
                    "kind": "view",
                    "stage": "view",
                    "tool": "record_view_page",
                    "run": str(entry.handle),
                    "run_id": run_id,
                    "survey_id": survey_id,
                    "route": route,
                    "url": url,
                    "pocket": pocket,
                    "molecule": molecule,
                    "view": view,
                    "file": PAGE_FILE,
                },
            )
        where = url or "服务未启动，地址暂时留空"
        return ToolResult(
            output=(
                f"视图页已登记：{page_entry.handle}。\n"
                f"地址：{where}\n"
                f"路由：{route}\n"
                "报告里引用这个句柄即可；它不改运行目录与结构数据。"
            ),
            meta={
                "handle": str(page_entry.handle),
                "reused": reused,
                "run": str(entry.handle),
                "route": route,
                "url": url,
                "pocket": pocket,
                "molecule": molecule,
                "view": view,
            },
        )


class OpenViewerTool(Tool):
    """给一份运行目录一个网页地址。纯查询，不登记任何东西。"""

    spec = ToolSpec(
        name="open_viewer",
        description=(
            "给一个已写出的产物返回它在**本地网页**上的地址。运行目录形如 "
            "`http://127.0.0.1:<port>/#/structure/<run_id>`；结构全景产物形如"
            " `#/survey/<survey_id>`。\n"
            "消息里出现具体的结构、口袋、位姿或相互作用时，必须用这个工具取地址；"
            "不要自己拼接。默认只返回地址，需要打开浏览器时传 open_browser=true。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "run": {
                    "type": "string",
                    "description": "产物条目引用，如 artifact#3；留空指向首页",
                },
                "open_browser": {
                    "type": "boolean",
                    "description": "用系统浏览器打开，默认否",
                },
                "pocket": {
                    "type": "string",
                    "description": "口袋编号，如 P2",
                },
                "molecule": {
                    "type": "string",
                    "description": "分子 id，如 mol-7",
                },
                "view": {
                    "type": "string",
                    "enum": ["local", "whole"],
                    "description": "pocket 取景：local（默认）或 whole",
                },
            },
        },
    )
    primary_argument = "run"
    context_argument = "ledger"
    viewer_argument = "viewer"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(self._run_sync, arguments)

    def _run_sync(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        viewer = arguments.get("viewer")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：open_viewer 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        run_id = ""
        survey_id = ""
        raw = arguments.get("run")
        if raw is not None and str(raw).strip() != "":
            try:
                entry = ledger.get(raw)
                expect_handle(entry, ArtifactHandle, "run")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            meta = entry.meta or {}
            run_id = str(meta.get("run_id") or (entry.path.name if entry.path else ""))
            # 结构全景是另一种产物，页面地址也不同：
            # 它没有运行目录，只有一份 survey.json 与它的目录名。
            survey_id = str(meta.get("survey_id") or "")

        port = _resolve_port(viewer)
        if not port:
            return ToolResult(
                output=(
                    "本地结构服务没有在监听（从 "
                    f"{PORT_START} 起试了 {PORT_TRIES} 个端口都没连上）。"
                    "先确认应用已启动、端口没被占用，再重试。"
                ),
                failed=True,
            )

        pocket = str(arguments.get("pocket") or "").strip()
        molecule = str(arguments.get("molecule") or "").strip()
        view = str(arguments.get("view") or "local").strip().lower()
        if view not in ("local", "whole"):
            view = "local"
        if (pocket or molecule) and not run_id:
            return ToolResult(
                output="给 pocket 或 molecule 时要同时给 run：地址要指向某一份运行目录。",
                failed=True,
            )

        url = f"http://127.0.0.1:{port}/"
        if survey_id:
            url += f"#/survey/{quote(survey_id, safe='')}"
        elif run_id:
            url = viewer_address(ledger, str(raw).strip(), viewer, port)
            if molecule:
                url += f"?molecule={quote(molecule, safe='')}"
            elif pocket:
                url += f"?pocket={quote(pocket, safe='')}&view={view}"

        opened = False
        if arguments.get("open_browser"):
            try:
                import webbrowser

                opened = bool(webbrowser.open(url))
            except Exception:  # 无头环境、没有默认浏览器
                opened = False

        suffix = "（已尝试打开浏览器）" if arguments.get("open_browser") else "（未打开浏览器，请自行点开）"
        if arguments.get("open_browser") and not opened:
            suffix = "（尝试打开浏览器没成功——环境可能没有默认浏览器，请手动复制地址）"
        target_text = ""
        if survey_id:
            target_text = "（结构全景）"
        elif molecule:
            target_text = f"（分子 {molecule}）"
        elif pocket:
            target_text = f"（口袋 {pocket}，{'局部' if view == 'local' else '全景'}视图）"
        return ToolResult(
            output=f"结构页地址：{url}{target_text}{suffix}",
            meta={
                "url": url,
                "port": port,
                "run_id": run_id,
                "pocket": pocket,
                "molecule": molecule,
                "view": view,
            },
        )


def viewer_address(
    ledger: SessionLedger, handle: str, viewer: Any, port: int | None = None
) -> str:
    """把一个产物条目换成它在本地网页上的地址。

    只认 `ArtifactHandle`：登记表里还有受体、配体集这些条目，它们没有页面。
    地址拼装留在这里，工具与界面共用一份——两处各写一遍，一处加了口袋参数、
    另一处没加，同一个产物会打开两个不同的页面。
    """
    entry = ledger.get(handle)
    expect_handle(entry, ArtifactHandle, "run")
    meta = entry.meta or {}
    run_id = str(meta.get("run_id") or (entry.path.name if entry.path else ""))
    survey_id = str(meta.get("survey_id") or "")
    resolved = port or _resolve_port(viewer)
    if not resolved:
        raise LookupError("本地结构服务没有在监听")
    url = f"http://127.0.0.1:{resolved}/"
    if survey_id:
        return url + f"#/survey/{quote(survey_id, safe='')}"
    if run_id:
        return url + f"#/structure/{quote(run_id, safe='')}"
    raise ValueError(f"{handle} 没有网页视图")


def _resolve_port(viewer: Any) -> int:
    """服务实际监听的端口：优先问注入的 viewer 状态，否则从 8860 起探。"""
    for name in ("port", "web_port"):
        value = getattr(viewer, name, None) if viewer is not None else None
        if isinstance(value, int) and value > 0:
            return value
    return _probe_port()


def _probe_port() -> int:
    """从 8860 起逐个试，返回第一个有人监听的端口；都没有返回 0。"""
    for offset in range(PORT_TRIES):
        port = PORT_START + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.05)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return port
    return 0


def domain_tools() -> list[Tool]:
    """这组模块登记的全部工具。"""
    return [WriteRunTool(), OpenViewerTool(), RecordViewPageTool()]

if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
