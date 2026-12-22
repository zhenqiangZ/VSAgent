"""三层口袋来源的装配点：P0 复合物配体 → P2 先验清单 → 留空。

这一层**不自己算几何**——几何在 `export.py`，网络在 `complexes.py`，
叠合在 `align.py`。它只做一件事：按优先级把各侧的结果装配成 `meta.json` 里
`pockets[]` 那一种形状，并把「这个数是从哪来的」标清楚。

**每个数标来源**（方案稿 §2.1 / §2.3.8）：

| 字段 | P0（复合物） | P2（先验清单） |
|---|---|---|
| `residues[]` | 从共晶配体圈 5 埃 | 从叠合后的配体圈 5 埃 |
| `center` / `radius` | 配体聚类算，半径固定 5.0 | 同 P0 |
| `score` | **不出现**（实验定位没有打分这回事） | **不出现** |
| `source` | `"ligand"` | `"ligand"` |
| `complexes[]` | **有**（跨哪几个复合物、各哪个配体、分辨率） | **有**，另带 `rmsd` |

P2 与 P0 的分工在**清单从哪来**：P0 拿 UniProt 编号去检索，返回的是「带配体的
已发布复合物」，覆盖到的口袋窄；P2 拿模型凭先验知识给出的编号清单，覆盖面宽，
代价是清单本身不可信——所以 P2 先做两道核对（编号存在、序列是受体序列），
核对不通过的一律剔除并逐条报出来。

**没有来源就留空。** 三态 `origin = "complex" | "aligned" | "none"` 里，
`none` 还要再分「查了没有」与「没查成」——这两者对用户的含义完全不同（§2.3.9）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from vsagent.core.agent.state.ledger import (
    ArtifactHandle,
    ReceptorHandle,
    SessionLedger,
    expect_handle,
    fingerprint_path,
)
from ..tools import Tool, ToolError, ToolResult, ToolSpec
from . import align, complexes, export, http, pdbtext, preprocess, products, structure

__all__ = [
    "PocketBundle",
    "DetectPocketsTool",
    "DefinePocketTool",
    "bundle_from_set",
    "complex_pockets",
    "domain_tools",
    "pockets_dir",
    "prior_pockets",
]

POCKET_RADIUS = export.POCKET_RADIUS


# ---------------------------------------------------------------------------
# 装配结果
# ---------------------------------------------------------------------------
@dataclass
class PocketBundle:
    """一侧装出来的口袋，与一句「怎么来的」。"""

    pockets: list[dict[str, Any]] = field(default_factory=list)
    origin: str = "none"
    """`"complex"` / `"none"`（方案稿 §4.1）。"""

    note: str = ""
    """给 `provenance.pockets.note` 的一句话。`none` 时要分清「查了没有」与「没查成」。"""

    reason: str = ""
    """空结果的原因，三态：`"checked"` / `"failed"` / `""`（有结果时不填）。

    **这是给调用方分档用的结构化字段**，不让调用方去 `note` 里搜「没查成」这几个字——
    措辞会改，而这两档说出的话相反（`checked` = 换个条件重试也没用；
    `failed` = 稍后重试可能就好），搜措辞的分档会在改文案时静默失效。
    `"checked"` = 查了、确实没有；`"failed"` = 没查成（网络或接口不可用）。
    """

    total: int = 0
    """搜到几个复合物（P0 专用）。只报 `used` 会让用户以为这个蛋白只有这么多。"""

    used: int = 0

    excluded: dict[str, int] = field(default_factory=dict)
    """各类被筛掉的杂原子组各几个（§2.3.7：筛选结果必须报出来）。"""

    sources: list[dict[str, Any]] = field(default_factory=list)
    """P0 用的复合物清单（给人看的汇总）。"""

    @property
    def is_empty(self) -> bool:
        return not self.pockets


@dataclass
class _Cluster3D:
    """一个复合物里算出来的一个口袋：中心 + 重原子 + 圈到的残基 + 来源。"""

    center: tuple[float, float, float]
    coords: tuple[tuple[float, float, float], ...]
    residues: tuple[export.PocketResidue, ...]
    origin: dict[str, Any]
    atoms: tuple[pdbtext.AtomRecord, ...] = ()
    """这一簇配体的原子。画像要按元素数它，只有坐标数不出来。"""

    protein: tuple[tuple[float, float, float], ...] = ()
    """算这处口袋的那份结构里受体侧的重原子。空腔体积与包埋度按它算。"""


# ---------------------------------------------------------------------------
# P0：从复合物结构算口袋
# ---------------------------------------------------------------------------
def complex_pockets(
    *,
    uniprot: str,
    receptor_chains: tuple[str, ...] = (),
    top_n: int = complexes.DEFAULT_TOP_N,
    radius: float = POCKET_RADIUS,
    timeout: float | None = None,
    search=None,
    fetch=None,
) -> PocketBundle:
    """P0 主来源：搜该蛋白所有带配体的复合物 → 排序取前 N → 下载 → 取口袋。

    **这是本轮的默认路径。** 返回空 `PocketBundle` 不代表出错——它正是
    「P0 为空」这一态（`reason` 分清「查了没有」与「没查成」）。

    `search` / `fetch` 是给判据打桩留的注入点（默认走 `complexes.py` 的真实实现）。
    打桩的调用方**不改算法**，只是把网络那一段换掉。

    四段：搜 → 排 → 下 → 取口袋。任何一段失败都留空并写明原因，**不编条目**。
    """
    if not (uniprot or "").strip():
        return PocketBundle(
            origin="none", reason="failed", note="没有 UniProt 编号，主来源无所依凭（没查成）"
        )

    search = search or complexes.list_complexes
    fetch = fetch or _default_fetch

    # ---- 1. 搜 ----
    try:
        ids, _body = search(uniprot)
    except complexes.ComplexError as error:
        return PocketBundle(
            origin="none",
            reason="failed",
            note=f"复合物检索没成：{error}（没查成，不是查了没有）",
        )
    if not ids:
        return PocketBundle(
            origin="none",
            reason="checked",
            note=f"{uniprot} 名下没有带配体的已发布结构（查了，确实没有）",
        )

    # ---- 2. 排 ----
    entries = [complexes.ComplexEntry(pdb_id=entry_id) for entry_id in ids]
    chosen, total = complexes.pick_top(
        entries,
        top_n=top_n,
        # 去垢剂代号也算「不像真配体」：只有 DDM 或 LDAO 的条目排在后面，
        # 免得一整个膜蛋白的检索结果都被去垢剂结构占满。几何那四条在这里用不了
        # ——排序时手上只有配体代号，没有坐标。
        excluded_ligands=export.MONATOMIC_IONS | export.BUFFER_LIKE | preprocess.LIPID_NAMES,
    )
    if not chosen:
        return PocketBundle(
            origin="none",
            reason="checked",
            total=total,
            note=f"搜到 {total} 个条目，但排序后一个都没选上",
        )

    # ---- 3. 下 ----
    outcome = fetch(chosen, top_n=top_n, timeout=timeout)
    if not outcome.texts:
        reasons = "；".join(f"{pid}: {why}" for pid, why in outcome.failed[:3])
        return PocketBundle(
            origin="none",
            reason="failed",
            total=total,
            note=f"搜到 {total} 个条目但一个都没下下来（{reasons}）",
        )

    # ---- 4. 取口袋 ----
    clusters = _clusters_from_structures(
        outcome.texts, receptor_chains=receptor_chains, radius=radius
    )
    excluded = clusters.pop("_excluded", {})
    sources = clusters.pop("_sources", [])
    if not clusters:
        return PocketBundle(
            origin="none",
            reason="checked",
            total=total,
            used=outcome.used,
            excluded=excluded,
            sources=sources,
            note="下载到的结构里筛完杂原子后没有剩下可当配体的组（查了，确实没有）",
        )

    merged = _merge(clusters, radius=radius)
    note = f"从 {len(outcome.texts)} 个复合物结构的共晶配体圈出来"
    if outcome.failed:
        note += f"；{len(outcome.failed)} 个条目没下下来（{outcome.failed[0][0]} 等）"
    return PocketBundle(
        pockets=merged,
        origin="complex",
        note=note,
        total=total,
        used=outcome.used,
        excluded=excluded,
        sources=sources,
    )


def _default_fetch(entries, **kwargs):
    return complexes.fetch_top(entries, **kwargs)


def _clusters_from_structures(
    texts: list[tuple[str, str]],
    *,
    receptor_chains: tuple[str, ...],
    radius: float,
) -> dict:
    """把下载到的几份复合物结构各自算出口袋。

    回来的是 `{0: _Cluster3D, 1: ..., "_excluded": {...}, "_sources": [...]}`——
    用字典是为了把两个附带信息（排除统计、来源清单）跟口袋一起带出去，
    调用方不必再扫一遍结构。
    """
    out: dict = {}
    excluded: dict[str, int] = {}
    sources: list[dict[str, Any]] = []
    index = 0

    for pdb_id, text in texts:
        facts = structure.parse_pdb(text, pdb_id=pdb_id)
        doc = pdbtext.parse(text)
        filtered = export.ligand_groups(
            doc, modified_names=[name for name, _count in facts.modified]
        )
        # 只算受体那几条链（复合物里受体只是其中一条，别把配体伴侣当口袋）。
        chains = receptor_chains or tuple(facts.polymer_chains)
        # 名字名单之后再走一遍几何筛查：缓冲液名单永远收不全，靠「重原子太少 /
        # 共价挂在蛋白上 / 只碰到一两个残基」把剩下的溶剂挡掉。
        # **按复合物自己的全部聚合物链判接触**：不同条目的链号未必与受体一致，
        # 传受体链号会把整条配体误判成「接触不足」。
        screened = preprocess.screen_ligands(doc, filtered.kept)
        # 脂质与去垢剂在聚簇之前剔掉：膜蛋白的结构里它们贴着疏水螺旋、接触残基也多，
        # 几何筛查一条都拦不住，而聚成簇之后就是一处看着很像口袋的膜面。
        degreased = preprocess.screen_lipids(screened.kept)
        for reason, count in filtered.counts.items():
            excluded[reason] = excluded.get(reason, 0) + count
        for reason, count in screened.counts.items():
            excluded[reason] = excluded.get(reason, 0) + count
        for reason, count in degreased.counts.items():
            excluded[reason] = excluded.get(reason, 0) + count

        for cluster in export.cluster_ligands(degreased.kept):
            residues = export.pocket_residues(doc, cluster.coords, radius, chains=chains)
            if not residues:
                continue
            out[index] = _Cluster3D(
                center=cluster.center,
                coords=cluster.coords,
                residues=residues,
                origin={
                    "pdb_id": pdb_id,
                    "ligand": "+".join(cluster.resnames),
                    "resolution": facts.resolution,
                },
                atoms=tuple(atom for group in cluster.groups for atom in group.atoms),
                protein=_protein_points(doc, chains),
            )
            index += 1

        sources.append(
            {
                "pdb_id": pdb_id,
                "resolution": facts.resolution,
                "ligands": [name for name, _ in facts.ligands],
            }
        )

    out["_excluded"] = excluded
    out["_sources"] = sources
    return out


def _merge(clusters: dict, *, radius: float) -> list[dict[str, Any]]:
    """跨复合物合并：中心 6 埃以内算同一处（§2.3.5）。

    合并之后残基集合取**并集里最短距离最小的那个值**——同一个残基在两个复合物里
    各有一个最短距离时，给用户看的应当是「它离配体最近能有多近」，也就是较小的那个。
    """
    items = [clusters[key] for key in sorted(k for k in clusters if isinstance(k, int))]
    if not items:
        return []

    # 并查集：中心距 ≤ MERGE_RADIUS 的连起来。
    parent = list(range(len(items)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            dx = items[i].center[0] - items[j].center[0]
            dy = items[i].center[1] - items[j].center[1]
            dz = items[i].center[2] - items[j].center[2]
            if dx * dx + dy * dy + dz * dz <= export.MERGE_RADIUS**2:
                a, b = find(i), find(j)
                if a != b:
                    parent[b] = a

    groups: dict[int, list[int]] = {}
    for i in range(len(items)):
        groups.setdefault(find(i), []).append(i)

    pockets: list[dict[str, Any]] = []
    for members in sorted(groups.values(), key=lambda m: (-len(m), m[0])):
        points: list[tuple[float, float, float]] = []
        best: dict[tuple[str, str, str], export.PocketResidue] = {}
        origins: list[dict[str, Any]] = []
        for m in members:
            points.extend(items[m].coords)
            origins.append(items[m].origin)
            for residue in items[m].residues:
                key = (residue.chain, residue.number, residue.icode)
                current = best.get(key)
                if current is None or residue.min_distance < current.min_distance:
                    best[key] = residue

        ordered = sorted(best.values(), key=lambda r: (r.min_distance, r.chain, r.number, r.icode))
        # 画像按**合并后**的残基集合算：同一个位点在几份结构里支持的残基略有出入，
        # 用户要看的是这一处口袋整体的样子，不是某一份结构的。配体原子取第一份
        # （成员已按支持数排过序），其余几份的配体只影响残基集合，不改画像。
        primary = items[members[0]]
        center = export.ligand_center(points) if points else items[members[0]].center
        pockets.append(
            {
                "center": center,
                "radius": radius,
                # P0 出来的每一条都是「实验配体」——**没有 score**，
                # 实验定位本来就没有打分这回事（§2.1）。
                "source": "ligand",
                "residues": [r.as_dict() for r in ordered],
                "complexes": [_complex_entry(o) for o in origins],
                "profile": build_profile(
                    [r.as_dict() for r in ordered],
                    ligand_atoms=primary.atoms,
                    ligand_names=(str(primary.origin.get("ligand") or ""),),
                    protein=primary.protein,
                    center=center,
                ),
            }
        )

    pockets.sort(key=lambda p: (-len(p["complexes"]), p["center"]))
    return pockets


def _complex_entry(origin: dict[str, Any]) -> dict[str, Any]:
    """一条来源记录。`rmsd` **只在有值时出现**——P0 那一侧没有叠合这回事，
    补一个 `null` 会让「没做叠合」与「叠合出来是空」看起来一样。"""
    entry: dict[str, Any] = {
        "pdb_id": origin.get("pdb_id", ""),
        "ligand": origin.get("ligand", ""),
        "resolution": origin.get("resolution"),
    }
    if origin.get("rmsd") is not None:
        entry["rmsd"] = origin["rmsd"]
    return entry


# ---------------------------------------------------------------------------
# 口袋画像
#
# 用户要挑一处口袋去打，而「18 个残基、中心在这里」回答不了「这是一处什么口袋」。
# 画像补的就是那一句：壁由哪几类残基围成、配体长什么样、四周围得紧不紧。
# **全部由残基名与坐标算出来，不给分**——实验定位没有打分这回事，与口袋集同一口径。
# ---------------------------------------------------------------------------
AROMATIC_RESIDUES = frozenset({"PHE", "TYR", "TRP", "HIS"})
HYDROPHOBIC_RESIDUES = frozenset({"ALA", "VAL", "ILE", "LEU", "MET", "PRO", "GLY"})
POLAR_RESIDUES = frozenset({"SER", "THR", "ASN", "GLN", "CYS"})
CHARGED_RESIDUES = frozenset({"ASP", "GLU", "LYS", "ARG"})
"""壁的四种残基。**四类互不重叠**，计数加起来正好等于残基总数——
重叠的话「芳香 5、带电 2」会读成「有 7 个残基」，而实际可能只有 5 个。"""

TIGHT_CONTACT = 3.5
"""「贴得紧」的距离口径（埃）。重原子之间 3.5 埃以内已经进了范德华距离，
再远就是围一圈而不是贴着。"""

# 可药性的两个可算量。**分开报，不合成一个分数**，与画像其余项同一口径。
#
# 空腔体积：中心 10 埃内、探针球滚不进去的那些 1 埃网格点。药物结合位点常在
# 300–1000 立方埃；低于 250 是浅槽，撑不起三个以上相互作用。
# 包埋度：从中心向 500 个球面方向射线，10 埃内被蛋白挡住的比例。半开放的口袋，
# 配体有一半在水里，形状互补无从谈起。
#
# **原子按「范德华半径 + 探针半径」占位**：只按范德华半径算的话，蛋白内部原子之间
# 那些半埃宽的空隙也会被数成空腔，一个完整折叠的蛋白中心同样能数出几千立方埃，
# 250 这个阈值就失去了判别力。加上 1.4 埃的探针，空隙被填掉，剩下的是配体能真正
# 占住的空间。
VOID_RADIUS = 10.0
VOID_STEP = 1.0
PROBE_RADIUS = 1.4
VOID_MIN_VOLUME = 250.0
ENCLOSURE_RAYS = 500
ENCLOSURE_STEP = 0.5
ENCLOSURE_MIN = 0.5
TIGHT_MIN_RESIDUES = 12

# 范德华半径（埃）。认不出的元素按碳算：宁可把空腔算小一点，也不要凭空造出空腔。
VDW_RADII: dict[str, float] = {
    "C": 1.70, "N": 1.55, "O": 1.52, "S": 1.80, "P": 1.80,
    "F": 1.47, "CL": 1.75, "BR": 1.85, "I": 1.98, "B": 1.92, "SI": 2.10,
}
DEFAULT_VDW = 1.70


def _protein_points(
    doc: pdbtext.PdbDocument, chains: Sequence[str] = ()
) -> tuple[tuple[float, float, float, float], ...]:
    """受体侧的重原子：`(x, y, z, 范德华半径)`。给了链就只取那几条链。

    **只取 `ATOM` 记录**：`HETATM` 里是配体、水、离子，把它们算成「蛋白原子」会把
    空腔填掉一块——而那一块正是配体要占的地方。
    """
    wanted = set(chains)
    points: list[tuple[float, float, float, float]] = []
    for atom in doc.atoms:
        if atom.is_hetero or not pdbtext.is_heavy(atom):
            continue
        if wanted and atom.chain not in wanted:
            continue
        element = pdbtext.element_of(atom) or ""
        points.append((*atom.coord, VDW_RADII.get(element, DEFAULT_VDW)))
    return tuple(points)


def _solid_cells(
    points: Sequence[Sequence[float]],
) -> set[tuple[int, int, int]]:
    """被蛋白（含 1.4 埃探针）占据的 1 埃格子：探针球滚不进去的点。

    以原子为中心标记邻格，比「对每个网格点找最近原子」快两个量级：一处口袋有几千
    个原子、四千多个网格点，反过来做是千万次距离计算。
    """
    cells: set[tuple[int, int, int]] = set()
    for point in points:
        vdw = float(point[3]) if len(point) > 3 else DEFAULT_VDW
        radius = vdw + PROBE_RADIUS
        base = tuple(int(round(value / VOID_STEP)) for value in point[:3])
        reach = int(radius / VOID_STEP) + 1
        for dx in range(-reach, reach + 1):
            for dy in range(-reach, reach + 1):
                for dz in range(-reach, reach + 1):
                    if math.sqrt(dx * dx + dy * dy + dz * dz) * VOID_STEP >= radius:
                        continue
                    cells.add((base[0] + dx, base[1] + dy, base[2] + dz))
    return cells


def _sphere_directions(count: int) -> list[tuple[float, float, float]]:
    """球面上均匀分布的 `count` 个方向（Fibonacci 球）。"""
    golden = math.pi * (3.0 - math.sqrt(5.0))
    out: list[tuple[float, float, float]] = []
    for index in range(count):
        y = 1.0 - 2.0 * index / max(1, count - 1)
        radius = math.sqrt(max(0.0, 1.0 - y * y))
        theta = golden * index
        out.append((math.cos(theta) * radius, y, math.sin(theta) * radius))
    return out


def cavity_facts(
    protein: Sequence[Sequence[float]], center: Sequence[float]
) -> dict[str, Any]:
    """空腔体积与包埋度。没有蛋白坐标或中心时返回空字典，不编一个数。

    两个量都是**几何量**：体积按 1 埃网格点数，包埋度按射线被挡的比例。它们回答的
    是「这处口袋撑不撑得起一个药物分子」，不回答「这处口袋好不好」——后者要看壁的
    组成与配体的形状，那是画像其余几项。
    """
    if not protein or len(center) < 3:
        return {}
    origin = (float(center[0]), float(center[1]), float(center[2]))
    solid = _solid_cells(protein)
    if not solid:
        return {}
    reach = int(VOID_RADIUS / VOID_STEP)
    free = 0
    for dx in range(-reach, reach + 1):
        for dy in range(-reach, reach + 1):
            for dz in range(-reach, reach + 1):
                if math.dist((0.0, 0.0, 0.0), (dx, dy, dz)) * VOID_STEP > VOID_RADIUS:
                    continue
                cell = (
                    int(round(origin[0] / VOID_STEP)) + dx,
                    int(round(origin[1] / VOID_STEP)) + dy,
                    int(round(origin[2] / VOID_STEP)) + dz,
                )
                if cell not in solid:
                    free += 1
    volume = free * VOID_STEP**3

    blocked = 0
    steps = int(VOID_RADIUS / ENCLOSURE_STEP)
    for direction in _sphere_directions(ENCLOSURE_RAYS):
        for step in range(1, steps + 1):
            distance = step * ENCLOSURE_STEP
            point = (
                origin[0] + direction[0] * distance,
                origin[1] + direction[1] * distance,
                origin[2] + direction[2] * distance,
            )
            cell = tuple(int(round(value / VOID_STEP)) for value in point)
            if cell in solid:
                blocked += 1
                break
    return {
        "volume": int(round(volume)),
        "enclosure": round(blocked / ENCLOSURE_RAYS, 2),
        "radius": VOID_RADIUS,
    }


def _residue_class(name: str) -> str:
    if name in AROMATIC_RESIDUES:
        return "aromatic"
    if name in CHARGED_RESIDUES:
        return "charged"
    if name in POLAR_RESIDUES:
        return "polar"
    if name in HYDROPHOBIC_RESIDUES:
        return "hydrophobic"
    return "other"


def _ligand_facts(atoms: Sequence[pdbtext.AtomRecord]) -> dict[str, Any]:
    """配体的元素组成与形状。**只数原子，不猜化学**：没有 SMILES 就不说环数与可旋转键。"""
    heavy = [atom for atom in atoms if pdbtext.is_heavy(atom)]
    if not heavy:
        return {}
    counts: dict[str, int] = {}
    for atom in heavy:
        element = pdbtext.element_of(atom) or "?"
        counts[element] = counts.get(element, 0) + 1
    spans = sorted(
        (
            max(atom.coord[axis] for atom in heavy) - min(atom.coord[axis] for atom in heavy)
            for axis in (0, 1, 2)
        ),
        reverse=True,
    )
    # 每个边长都有下限：平面分子的厚度只有 3.4 埃，直接相除会把「一块平板」算成
    # 「一根长条」。取「最长边 ÷ 另外两边乘积的平方根」，那是截面平均直径，
    # 平板（12×8×3.4）得 2.3、团块（9×8×7）得 1.2，与直觉一致。
    longest, middle, shortest = (max(value, 0.5) for value in spans)
    return {
        "atoms": len(heavy),
        "elements": counts,
        "carbons": counts.get("C", 0),
        "polar": counts.get("N", 0) + counts.get("O", 0) + counts.get("S", 0),
        "extent": [round(value, 1) for value in spans],
        "elongation": round(longest / (middle * shortest) ** 0.5, 1),
    }


def _profile_verdict(profile: dict[str, Any]) -> str:
    """把数字折成一句判断。**只用已经算出来的那几项**，不引入新的推断。"""
    parts: list[str] = []
    ligand = profile.get("ligand") or {}
    elongation = ligand.get("elongation")
    if isinstance(elongation, float):
        if elongation >= 2.5:
            parts.append("窄长")
        elif elongation <= 1.4:
            parts.append("团块状")
    walls = profile.get("walls") or {}
    named = int(walls.get("named") or 0)
    if named:
        dominant = max(
            (("aromatic", "芳香残基夹持"), ("hydrophobic", "以疏水壁为主"),
             ("polar", "极性壁"), ("charged", "带电壁")),
            key=lambda pair: int(walls.get(pair[0]) or 0),
        )
        if int(walls.get(dominant[0]) or 0) > 0:
            parts.append(dominant[1])
    total = int(profile.get("residues") or 0)
    measured = int(profile.get("measured") or 0)
    tight = int(profile.get("tight") or 0)
    # 距离缺失时（预测来源、手给残基）不谈贴得紧不紧：0 个贴紧是「没量」，
    # 写成「只有少数残基贴近」是把没量过的当成量过了。
    if total and measured == total:
        if tight * 10 >= total * 6:
            parts.append("四周围得紧")
        elif tight * 10 <= total * 3:
            parts.append("只有少数残基贴近")
    polar = ligand.get("polar")
    if isinstance(polar, int):
        if polar == 0:
            parts.append("配体全疏水")
        elif polar >= 4:
            parts.append("配体偏极性")
    cavity = profile.get("cavity") or {}
    volume = cavity.get("volume")
    if isinstance(volume, int) and volume < VOID_MIN_VOLUME:
        parts.append("空腔浅")
    enclosure = cavity.get("enclosure")
    if isinstance(enclosure, (int, float)) and float(enclosure) < ENCLOSURE_MIN:
        parts.append("半开放")
    return "、".join(parts)


def build_profile(
    residues: Sequence[dict[str, Any]],
    *,
    ligand_atoms: Sequence[pdbtext.AtomRecord] = (),
    ligand_names: Sequence[str] = (),
    protein: Sequence[Sequence[float]] = (),
    center: Sequence[float] | None = None,
) -> dict[str, Any]:
    """一处口袋的画像。

    `residues` 是 `PocketResidue.as_dict()` 那种形状；只有编号、没有残基名时，
    `walls.named` 会小于总数，壁的组成**照实说算不出来**，不按编号猜残基。

    `ligand_atoms` 为空（用户手给残基的口袋）时画像只有壁那一半——
    没有配体就没有「配体长什么样」这一项，留空而不是编一个。

    `protein` 是受体侧的重原子坐标，`center` 是口袋中心。两者都给了才算空腔体积与
    包埋度；缺一个就不出现这两项——手上没有受体坐标时，编不出来。
    """
    if not residues:
        return {}
    walls = {"aromatic": 0, "hydrophobic": 0, "polar": 0, "charged": 0, "other": 0}
    named = 0
    measured = 0
    tight = 0
    closest: tuple[float, dict[str, Any]] | None = None
    for item in residues:
        name = str(item.get("resname") or "").upper()
        if name:
            named += 1
        walls[_residue_class(name)] += 1
        distance = item.get("min_distance")
        if isinstance(distance, (int, float)):
            measured += 1
            value = float(distance)
            if closest is None or value < closest[0]:
                closest = (value, item)
            if value <= TIGHT_CONTACT:
                tight += 1

    profile: dict[str, Any] = {
        "residues": len(residues),
        "measured": measured,
        "tight": tight,
        "walls": {
            "aromatic": walls["aromatic"],
            "hydrophobic": walls["hydrophobic"],
            "polar": walls["polar"],
            "charged": walls["charged"],
            "other": walls["other"],
            "named": named,
        },
    }
    if closest is not None:
        distance, item = closest
        profile["closest"] = {
            "label": f"{item.get('chain')}:{item.get('resseq')}",
            "resname": str(item.get("resname") or ""),
            "distance": round(distance, 2),
        }
    facts = _ligand_facts(ligand_atoms)
    if facts:
        names = [name for name in ligand_names if name]
        if names:
            facts["names"] = names
        profile["ligand"] = facts
    cavity = cavity_facts(protein, center or ())
    if cavity:
        profile["cavity"] = cavity
    profile["verdict"] = _profile_verdict(profile)
    return profile


def profile_lines(profile: dict[str, Any]) -> list[str]:
    """画像的三行文字。口袋集与单个口袋共用这一份，两处各写一份必然漂移。"""
    if not profile:
        return []
    lines: list[str] = []
    ligand = profile.get("ligand") or {}
    if ligand:
        names = "、".join(ligand.get("names") or []) or "配体"
        elements = " ".join(
            f"{name}{count}"
            for name, count in sorted(
                (ligand.get("elements") or {}).items(), key=lambda pair: (-pair[1], pair[0])
            )
        )
        extent = ligand.get("extent") or [0.0, 0.0, 0.0]
        lines.append(
            f"    配体 {names}：{ligand.get('atoms')} 个重原子（{elements}），"
            f"伸展 {extent[0]:g}×{extent[1]:g}×{extent[2]:g} 埃"
        )
    walls = profile.get("walls") or {}
    total = int(profile.get("residues") or 0)
    named = int(walls.get("named") or 0)
    if named:
        wall_text = (
            f"    壁 芳香 {walls.get('aromatic')} · 疏水 {walls.get('hydrophobic')}"
            f" · 极性 {walls.get('polar')} · 带电 {walls.get('charged')}"
        )
        if named < total:
            wall_text += f"（另有 {total - named} 个残基没有残基名）"
    else:
        wall_text = f"    壁 {total} 个残基，残基名缺失，算不出组成"
    closest = profile.get("closest") or {}
    if closest:
        wall_text += (
            f"；最近 {closest.get('label')} {closest.get('resname') or ''}"
            f" {closest.get('distance')} 埃"
        )
    wall_text += (
        f"；≤{TIGHT_CONTACT:g} 埃 {profile.get('tight')} 个"
        if int(profile.get("measured") or 0) == total
        else "；这一层没有距离，贴紧程度算不出来"
    )
    lines.append(wall_text)
    cavity = profile.get("cavity") or {}
    if cavity:
        lines.append(
            f"    空腔 {cavity.get('volume')} 立方埃 · 包埋度 {cavity.get('enclosure')}"
            f"（判据 ≥{VOID_MIN_VOLUME:g} 立方埃、≥{ENCLOSURE_MIN:g}；"
            f"≤{TIGHT_CONTACT:g} 埃内 {profile.get('tight')} 个残基，判据 ≥{TIGHT_MIN_RESIDUES}）"
        )
    if profile.get("verdict"):
        lines.append(f"    画像：{profile['verdict']}")
    return lines


# ---------------------------------------------------------------------------
# P2：先验清单（模型给出的编号）+ 叠合
# ---------------------------------------------------------------------------
def prior_pockets(
    *,
    receptor_text: str,
    candidates: Sequence[str],
    receptor_chains: tuple[str, ...] = (),
    radius: float = POCKET_RADIUS,
    timeout: float | None = None,
    download=None,
    probe=None,
) -> tuple[PocketBundle, tuple[align.Verdict, ...]]:
    """P2：按模型给出的编号清单取证，再把叠合后的配体聚成口袋。

    四段：取 → 核 → 叠 → 圈。**核对不通过的编号一律剔除并留在结论里**，
    不静默丢掉——「这个编号不是这个蛋白」正是用户要看的那句话。

    与 P0 一样，回来的是 `(PocketBundle, 逐条结论)`；空 `PocketBundle` 不代表出错，
    它正是「清单里没有一个能用的」这一态。

    `download` / `probe` 是给判据打桩留的注入点（默认走 `complexes.py` 与 `http.py`）。
    打桩的调用方**不改算法**，只是把网络那一段换掉。
    """
    download = download or _default_download
    probe = probe or http.probe

    receptor_doc = pdbtext.parse(receptor_text)
    # 受体这一份文件里的聚合物链就是受体自己，所以留空时按它来。
    chains = receptor_chains or tuple(align.sequences(receptor_text))

    clusters: dict = {}
    verdicts: list[align.Verdict] = []
    excluded: dict[str, int] = {}
    sources: list[dict[str, Any]] = []
    index = 0
    seen: set[str] = set()

    for raw in candidates:
        pdb_id = (raw or "").strip().upper()
        if not pdb_id or pdb_id in seen:
            continue
        seen.add(pdb_id)

        try:
            text = download(pdb_id, timeout=timeout)
        except complexes.ComplexError as error:
            state, reason = _classify_failure(pdb_id, error, probe, timeout)
            verdicts.append(align.Verdict(pdb_id, state, reason))
            continue

        verdict, transform = align.align_candidate(receptor_text, text, pdb_id)
        if transform is None:
            verdicts.append(verdict)
            continue

        facts = structure.parse_pdb(text, pdb_id=pdb_id)
        doc = pdbtext.parse(text)
        filtered = export.ligand_groups(
            doc, modified_names=[name for name, _count in facts.modified]
        )
        # 候选结构里的链号未必与受体一致（叠合按序列配对，不按链号），
        # 所以这里按**它自己的全部聚合物链**判接触，不传受体链号。
        screened = preprocess.screen_ligands(doc, filtered.kept)
        degreased = preprocess.screen_lipids(screened.kept)
        for reason, count in filtered.counts.items():
            excluded[reason] = excluded.get(reason, 0) + count
        for reason, count in screened.counts.items():
            excluded[reason] = excluded.get(reason, 0) + count
        for reason, count in degreased.counts.items():
            excluded[reason] = excluded.get(reason, 0) + count

        moved = align.moved_groups(degreased.kept, transform)
        for cluster in export.cluster_ligands(moved):
            residues = export.pocket_residues(
                receptor_doc, cluster.coords, radius, chains=chains
            )
            if not residues:
                # 配体搬到受体上之后周围没有受体残基——多半是叠合到了别处。
                # 留空并让这一条进结论，**不编一个空口袋**。
                continue
            clusters[index] = _Cluster3D(
                center=cluster.center,
                coords=cluster.coords,
                residues=residues,
                origin={
                    "pdb_id": pdb_id,
                    "ligand": "+".join(cluster.resnames),
                    "resolution": facts.resolution,
                    "rmsd": round(verdict.rmsd, 3) if verdict.rmsd is not None else None,
                },
                atoms=tuple(atom for group in cluster.groups for atom in group.atoms),
            )
            index += 1

        ligands = tuple(name for name, _count in facts.ligands)
        verdicts.append(dataclasses.replace(verdict, ligands=ligands))
        sources.append(
            {
                "pdb_id": pdb_id,
                "resolution": facts.resolution,
                "rmsd": round(verdict.rmsd, 3) if verdict.rmsd is not None else None,
                "ligands": list(ligands),
            }
        )

    merged = _merge(clusters, radius=radius)
    if not merged:
        return (
            PocketBundle(
                origin="none",
                reason="checked",
                total=len(seen),
                used=sum(1 for item in verdicts if item.ok),
                excluded=excluded,
                sources=sources,
                note=_empty_note(verdicts, len(seen)),
            ),
            tuple(verdicts),
        )

    passed = sum(1 for item in verdicts if item.ok)
    note = (
        f"从先验清单里 {passed} 个通过核对的复合物结构、按叠合后的共晶配体圈出来"
    )
    if len(seen) > passed:
        note += f"；清单里另有 {len(seen) - passed} 个被剔除"
    return (
        PocketBundle(
            pockets=merged,
            origin="aligned",
            note=note,
            total=len(seen),
            used=passed,
            excluded=excluded,
            sources=sources,
        ),
        tuple(verdicts),
    )


def _empty_note(verdicts: Sequence[align.Verdict], total: int) -> str:
    """一个都没能用时，把「查了确实没有」与「没查成」分开说。"""
    if not total:
        return "清单是空的，没有编号可取（没查成）"
    if not any(item.ok for item in verdicts):
        return f"清单里 {total} 个编号一个都没通过核对（查了，确实没有）"
    return f"清单里 {total} 个编号通过了核对，但叠合后的配体在受体上圈不到残基（查了，确实没有）"


def _default_download(pdb_id: str, **kwargs):
    return complexes.download_entry(pdb_id, **kwargs)


def _classify_failure(
    pdb_id: str, error: Exception, probe, timeout: float | None
) -> tuple[str, str]:
    """下载没成时，用一次 HEAD 把「编号不存在」与「没查成」分开。

    分这两档是有代价的（多一次请求），但不说清的话模型只会看到「下载失败」，
    然后对着一个编错的编号反复重试——而真实原因是那个编号压根不存在。

    404 的话还要留半句余地：RCSB 对超出 PDB 格式上限的条目只提供 mmCIF，
    那也是 404，与「没有这个编号」同码（`http.probe` 的注释记过这件事）。
    """
    url = f"{complexes.RCSB_DOWNLOAD_URL}/{pdb_id}.pdb"
    try:
        status = probe(url, timeout=timeout or http.DEFAULT_TIMEOUT)
    except Exception:  # 探一下也失败：连编号在不在都答不出来
        return "unreachable", f"{error}；编号在不在也没探出来（没查成）"
    if status == 404:
        return (
            "missing",
            "RCSB 上没有这个编号，或它只提供 mmCIF 而取不到 .pdb（查了，确实没有）",
        )
    if status == 200:
        return "unreachable", f"{error}；编号是存在的，这一次没取下来（没查成）"
    return "unreachable", f"{error}；探编号时回的是 HTTP {status}（没查成）"


# ---------------------------------------------------------------------------
# 工具：口袋集与单个口袋
#
# 上面那几段只在 `write_run` 里跑，模型在对接**之前**看不到口袋；而
# `prepare_receptor` 的盒子只有「共晶配体 / 显式坐标 / whole」三选一。
# 没有可查的口袋对象，就回答不了「这个蛋白有几个口袋、该打哪一个」。
#
# 这里不新增 handle 类型：口袋集与单个口袋都登记成 artifact，靠 `meta.kind`
# 区分（`pockets` / `pocket`）。`__init__.py` 那条「只有三类 kind」的纪律继续守。
# ---------------------------------------------------------------------------
POCKETS_DIR_NAME = "pockets"
POCKET_SET_FILE = "pockets.json"
POCKET_FILE = "pocket.json"
SET_PARAMS_FILE = products.PARAMS_FILE

DEFAULT_POCKET_PADDING = 8.0
MAX_POCKET_PADDING = 20.0
MIN_POCKET_RADIUS = 3.0
MAX_POCKET_RADIUS = 8.0
MAX_POCKETS_SHOWN = 5
MAX_POCKETS_LISTED = 20

# 层的优先级只影响**排序**，不改变来源判定。结构自带的配体最可信，先验清单次之。
LAYER_PRIORITY = {"ligand": 0, "complex": 1, "prior": 2}
LAYER_SOURCE = {"ligand": "ligand", "complex": "complex", "prior": "prior"}
KNOWN_LAYERS = tuple(LAYER_PRIORITY)


def pockets_dir() -> Path:
    """口袋产物的根目录。与状态文件、结构缓存同处一个家目录。"""
    return Path.home() / ".vsagent" / POCKETS_DIR_NAME


def _number_argument(
    arguments: dict[str, Any], name: str, default: float, low: float, high: float
) -> float:
    value = arguments.get(name)
    if value is None:
        return float(default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"参数 {name} 应当是数字")
    number = float(value)
    if not low <= number <= high:
        raise ToolError(f"参数 {name} 要在 {low:g} 到 {high:g} 之间（现在是 {number:g}）")
    return number


def _int_argument(
    arguments: dict[str, Any], name: str, default: int, low: int, high: int
) -> int:
    value = arguments.get(name)
    if value is None:
        return int(default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"参数 {name} 应当是整数")
    if not low <= value <= high:
        raise ToolError(f"参数 {name} 要在 {low} 到 {high} 之间（现在是 {value}）")
    return value


def _split_tokens(text: Any) -> list[str]:
    return [token for token in re.split(r"[,\s]+", str(text or "").strip()) if token]


def _inherited_meta(ledger: SessionLedger, entry: Any, key: str) -> str:
    """条目自己没记的字段，沿血缘往上找。

    prepared 受体的 meta 里没有 `pdb_id`（它只记 stage / 链 / 盒子），
    而它的父项 raw 结构有。不往上找的话，对一份准备后的受体做口袋只能靠
    调用方重新给一遍编号，那正是「模型凭记忆编编号」的入口。
    """
    value = str((getattr(entry, "meta", {}) or {}).get(key) or "").strip()
    if value:
        return value
    for parent in ledger.lineage(entry.handle):
        value = str((parent.meta or {}).get(key) or "").strip()
        if value:
            return value
    return ""


EVIDENCE_CLASSES = ("experimental", "transferred", "predicted", "inferred")


def _default_evidence(source: str) -> str:
    if source == "ligand":
        return "experimental"
    if source == "complex":
        return "transferred"
    return "predicted"


def _frame_of(entry: Any, chains: Sequence[str]) -> str:
    raw = str(getattr(entry, "frame", "") or entry.meta.get("frame") or "")
    if raw:
        return raw
    pdb_id = str(entry.meta.get("pdb_id") or entry.meta.get("pdb") or "")
    if not pdb_id:
        return ""
    return f"{pdb_id}:{chains[0]}" if len(chains) == 1 else pdb_id


def _chains_of(entry: Any, facts: structure.StructureFacts) -> tuple[str, ...]:
    """受体要算哪几条链。

    raw 结构的 meta.chains 是**字典列表**（带 seqres_length 等），prepared 的
    是**字符串列表**——两种形状都要认，否则一份结构会按「全部链」算，
    把复合物里的伴侣链也圈进口袋。
    """
    raw = (getattr(entry, "meta", {}) or {}).get("chains")
    chains: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str) and item.strip():
                chains.append(item.strip())
            elif isinstance(item, dict):
                chain_id = str(item.get("chain_id") or "").strip()
                if chain_id:
                    chains.append(chain_id)
    ordered = tuple(dict.fromkeys(chains))
    return ordered or tuple(facts.polymer_chains)


def _coordinate_of(entry: Any) -> Path:
    path = export._receptor_coordinate(entry)
    if path is None:
        raise ToolError(export._no_coordinate_note(entry))
    return path


def _ligand_bundle(
    doc: pdbtext.PdbDocument,
    *,
    ligand_text: str,
    ligand_label: str,
    chains: tuple[str, ...],
    radius: float,
    pdb_id: str,
) -> PocketBundle:
    """准备后的受体：共晶配体已被抽到 `ligand.pdb`，拿它圈口袋。

    不这么做的话，对 prepared 受体做口袋永远只能转复合物或预测——而它手上
    明明留着当初那个配体。圈不到残基时留空，不编中心。
    """
    try:
        ligand_doc = pdbtext.parse(ligand_text)
    except pdbtext.PdbEditError as error:
        return PocketBundle(
            origin="none", reason="failed", note=f"ligand.pdb 读不出来：{error}（没算成）"
        )
    coords = tuple(
        atom.coord for atom in ligand_doc.atoms if pdbtext.is_heavy(atom)
    )
    if not coords:
        return PocketBundle(
            origin="none", reason="checked", note="ligand.pdb 里没有重原子（查了，确实没有）"
        )
    residues = export.pocket_residues(doc, coords, radius, chains=chains)
    if not residues:
        return PocketBundle(
            origin="none",
            reason="checked",
            note="共晶配体周围没有受体残基（查了，确实没有）",
        )
    pocket = {
        "center": export.ligand_center(coords),
        "radius": radius,
        "source": "ligand",
        "residues": [item.as_dict() for item in residues],
        "complexes": [
            {"pdb_id": pdb_id, "ligand": ligand_label, "resolution": None}
        ],
        "profile": build_profile(
            [item.as_dict() for item in residues],
            ligand_atoms=tuple(atom for atom in ligand_doc.atoms if pdbtext.is_heavy(atom)),
            ligand_names=(ligand_label,),
            protein=_protein_points(doc, chains),
            center=export.ligand_center(coords),
        ),
    }
    return PocketBundle(
        pockets=[pocket],
        origin="complex",
        note=f"从准备受体留下的共晶配体（{ligand_label or 'ligand.pdb'}）圈出来",
        total=1,
        used=1,
    )


def _structure_bundle(
    text: str,
    *,
    chains: tuple[str, ...],
    radius: float,
    pdb_id: str,
) -> PocketBundle:
    """这份结构自带的杂原子组 → 口袋。离线、不联网。"""
    clusters = _clusters_from_structures(
        [(pdb_id, text)], receptor_chains=chains, radius=radius
    )
    excluded = clusters.pop("_excluded", {})
    sources = clusters.pop("_sources", [])
    if not clusters:
        return PocketBundle(
            origin="none",
            reason="checked",
            excluded=excluded,
            sources=sources,
            note="这份结构里没有可当配体的杂原子组（水、单原子离子、缓冲液都筛掉了）",
        )
    return PocketBundle(
        pockets=_merge(clusters, radius=radius),
        origin="complex",
        note="从这份结构的共晶配体圈出来",
        total=1,
        used=1,
        excluded=excluded,
        sources=sources,
    )


def bundle_from_set(entry: Any) -> PocketBundle:
    """读一份已经算好的口袋集（`detect_pockets` 的产物），交给 `write_run` 写网页。

    `detect_pockets` 能一次叠多路来源，但它不写运行目录；`write_run` 能写网页，原先
    一次只取一路。这一层把两件事接上：**口袋集的每一条都带着 layer 与画像**，
    网页那边已经能逐条渲染，缺的只是有人把这份清单递过去。

    `origin` 按层归并成既有两档（`complex` / `none`）——网页的措辞表
    只认这两档，多一档会让它退回显示原始字符串。
    """
    path = Path(str(getattr(entry, "path", "") or ""))
    try:
        payload = products.read_json(path / POCKET_SET_FILE)
    except (OSError, ValueError) as error:
        raise ToolError(
            f"{entry.handle} 的口袋集读不出来（{path / POCKET_SET_FILE}）：{error}"
        ) from error
    pockets = [dict(item) for item in (payload.get("pockets") or []) if isinstance(item, dict)]
    if not pockets:
        raise ToolError(
            f"{entry.handle} 里一处口袋都没有。重新跑一次 detect_pockets，"
            "或用 write_run 自己的来源参数（uniprot / candidates）。"
        )
    layers = sorted(
        {str(item.get("layer") or "") for item in pockets if item.get("layer")},
        key=lambda name: LAYER_PRIORITY.get(name, 9),
    )
    if {"ligand", "complex", "prior"} & set(layers):
        origin = "complex"
    else:
        origin = "none"
    return PocketBundle(
        pockets=pockets,
        origin=origin,
        note=(
            f"来自口袋集 {entry.handle}（{len(pockets)} 处，"
            f"层 {'、'.join(layers) or '未知'}）"
        ),
        total=len(pockets),
        used=len(pockets),
    )


def _as_float(value: Any) -> float | None:
    """数字可能是字符串，转一手；转不了给 None，不猜。"""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _center_of(pocket: dict[str, Any]) -> tuple[float, float, float]:
    raw = pocket.get("center")
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        values: list[float] = []
        for item in raw[:3]:
            number = _as_float(item)
            if number is None:
                return (0.0, 0.0, 0.0)
            values.append(round(number, 3))
        return (values[0], values[1], values[2])
    return (0.0, 0.0, 0.0)


def _normalize_pockets(
    pockets: Sequence[dict[str, Any]], *, layer: str, radius: float, padding: float
) -> list[dict[str, Any]]:
    """把三层各自的形状压成同一种。

    三层的字段本来就不同（P0 有 `complexes`、先验有 `rmsd`），这里只统一**下游
    真正要读的**那几个：中心、半径、残基、支持度、盒子。其余字段原样带上，不丢也不编。
    """
    out: list[dict[str, Any]] = []
    size = round(2.0 * (radius + padding), 3)
    for item in pockets:
        if not isinstance(item, dict):
            continue
        center = _center_of(item)
        complexes = [
            dict(entry)
            for entry in (item.get("complexes") or [])
            if isinstance(entry, dict)
        ]
        ligands = sorted(
            {str(entry.get("ligand")) for entry in complexes if entry.get("ligand")}
        )
        pdb_ids = sorted(
            {str(entry.get("pdb_id")) for entry in complexes if entry.get("pdb_id")}
        )
        pocket: dict[str, Any] = {
            "center": list(center),
            "radius": float(item.get("radius") or radius),
            "source": LAYER_SOURCE[layer],
            "layer": layer,
            "residues": [
                dict(residue)
                for residue in (item.get("residues") or [])
                if isinstance(residue, dict)
            ],
            "support": {
                "complexes": len(complexes),
                "pdb_ids": pdb_ids,
                "ligands": ligands,
            },
            # 盒子只由「中心 + 半径 + padding」算：各层里只有结构那一层的残基
            # 一定落在受体自己的编号上，其余层的残基编号未必对得上受体，
            # 拿它们的坐标算包围盒会得到一个看着合理、实际圈错位置的盒子。
            "box": {
                "center": list(center),
                "size": [size, size, size],
                "source": "radius",
            },
        }
        for key in ("score", "probability", "label", "id", "profile"):
            if key in item:
                pocket[key] = item[key]
        out.append(pocket)
    _sort_pockets(out)
    return out


def _sort_pockets(pockets: list[dict[str, Any]]) -> None:
    """层优先级 → 支持复合物数 → 残基数 → 中心。排序稳定，index 重新编号。"""
    pockets.sort(
        key=lambda pocket: (
            LAYER_PRIORITY.get(str(pocket.get("layer") or ""), 9),
            -int((pocket.get("support") or {}).get("complexes") or 0),
            -len(pocket.get("residues") or []),
            pocket.get("center") or [0.0, 0.0, 0.0],
        )
    )
    for index, pocket in enumerate(pockets, start=1):
        pocket["index"] = index


def _set_summary(pockets: Sequence[dict[str, Any]]) -> str:
    layers = {str(pocket.get("layer") or "") for pocket in pockets}
    labels = "、".join(
        {"ligand": "共晶配体", "complex": "复合物", "prior": "先验"}[layer]
        for layer in sorted(layers, key=lambda name: LAYER_PRIORITY.get(name, 9))
        if layer in LAYER_PRIORITY
    )
    return f"口袋集 · {len(pockets)} 处 · {labels or '未知来源'}"


def _register_set(
    ledger: SessionLedger,
    *,
    target: Path,
    fingerprint: str,
    summary: str,
    pockets: Sequence[dict[str, Any]],
    receptor: ReceptorHandle,
    params: dict[str, Any],
) -> tuple[str, bool]:
    existing = ledger.find(
        kind="artifact", fingerprint=fingerprint, include_archived=True
    )
    for candidate in existing:
        if str(candidate.meta.get("kind") or "") == "pockets" and candidate.status == "active" and candidate.file_state == "ok" and candidate.path == target:
            return str(candidate.handle), True
    entry = ledger.add(
        "artifact",
        path=target,
        summary=summary,
        fingerprint=fingerprint,
        parents=[receptor],
        meta={
            "kind": "pockets",
            "stage": "pockets",
            "count": len(pockets),
            "layers": sorted(
                {str(pocket.get("layer") or "") for pocket in pockets},
                key=lambda name: LAYER_PRIORITY.get(name, 9),
            ),
            "params": params,
            "receptor": str(receptor),
        },
    )
    return str(entry.handle), False


def _render_pockets(
    *,
    handle: str,
    pockets: Sequence[dict[str, Any]],
    total: int,
    shown: int,
    reused: bool,
    note: str,
) -> str:
    lines: list[str] = []
    if reused:
        lines.append(f"登记表里已有同一份口袋集：{handle}（未重复计算）。")
    else:
        lines.append(f"已算出 {total} 处口袋，登记为 {handle}。")
    if note:
        lines.append(note)
    labels = {"ligand": "共晶配体", "complex": "复合物", "prior": "先验"}
    counts: dict[str, int] = {}
    for pocket in pockets:
        layer = str(pocket.get("layer") or "")
        counts[layer] = counts.get(layer, 0) + 1
    if len(counts) > 1:
        lines.append(
            "来源分布："
            + "、".join(
                f"{labels.get(layer, layer)} {count}"
                for layer, count in sorted(
                    counts.items(), key=lambda item: LAYER_PRIORITY.get(item[0], 9)
                )
            )
        )
    for pocket in pockets[:shown]:
        center = pocket.get("center") or [0.0, 0.0, 0.0]
        residues = pocket.get("residues") or []
        support = pocket.get("support") or {}
        size = (pocket.get("box") or {}).get("size") or [0.0, 0.0, 0.0]
        line = (
            f"  #{pocket.get('index')} 中心 ({center[0]:g}, {center[1]:g}, {center[2]:g})"
            f" · {len(residues)} 个残基 · 来源 {pocket.get('source')}"
        )
        if support.get("complexes"):
            line += f" · 支持 {support['complexes']} 个复合物"
        line += f" · 盒子 {size[0]:g}×{size[1]:g}×{size[2]:g}"
        overlaps = [
            str(other.get("index"))
            for other in pockets
            if other is not pocket
            and str(other.get("layer") or "") != str(pocket.get("layer") or "")
            and math.dist(_center_of(other), _center_of(pocket)) <= 4.0
        ]
        if overlaps:
            line += f" · 与 #{'、#'.join(overlaps[:3])} 区域重叠（候选保留）"
        lines.append(line)
        lines.extend(profile_lines(pocket.get("profile") or {}))
    rest = total - min(shown, total)
    if rest > 0:
        lines.append(
            f"另有 {rest} 处未显示（limit={shown}）；调大 limit，或直接按 index 取。"
        )
    lines.append(
        f"下一步：define_pocket(pockets={handle}, index=1) 选一处，"
        "再 prepare_receptor(pocket=...)。"
    )
    return "\n".join(lines)


class DetectPocketsTool(Tool):
    """把一个受体的结合口袋列出来，登记成口袋集。"""

    spec = ToolSpec(
        name="detect_pockets",
        description=(
            "这个受体上有哪些结合口袋，各自长什么样？\n"
            "输入：receptor 必填；sources 选来源。auto（默认）按共晶配体、先验编号、"
            "复合物的顺序取第一个非空的；all 叠加全部可用来源；也可写 ligand,complex 指定。\n"
            "输出：口袋集（中心、半径与盒子现算），每处附画像：配体的元素组成与尺寸、壁按芳香/疏水/极性/带电四类计数、最近残基与 3.5 埃内的残基数。\n"
            "边界：不接受模型传的坐标；脂质、磷脂与去垢剂先剔掉并报数；空集不是失败，会分清「确实没有」与「没查成」；画像里没有分数。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "receptor": {
                    "type": "string",
                    "description": "受体 handle（raw 或 prepared 都收），例如 receptor#1",
                },
                "radius": {
                    "type": "number",
                    "description": (
                        f"口袋残基判据（埃），默认 {POCKET_RADIUS:g}，"
                        f"范围 {MIN_POCKET_RADIUS:g}–{MAX_POCKET_RADIUS:g}"
                    ),
                },
                "padding": {
                    "type": "number",
                    "description": (
                        f"由中心算盒子时四周留多少埃，默认 {DEFAULT_POCKET_PADDING:g}，"
                        f"上限 {MAX_POCKET_PADDING:g}"
                    ),
                },
                "sources": {
                    "type": "string",
                    "description": (
                        "来源，逗号分隔：auto / all / ligand / complex / prior。"
                        "auto 只取第一个非空的来源；all 叠加全部可用来源"
                    ),
                },
                "uniprot": {
                    "type": "string",
                    "description": "蛋白编号（如 P00519），复合物来源要用；不给就只能看手上这份结构",
                },
                "candidates": {
                    "type": "string",
                    "description": "先验清单：PDB 编号，逗号或空格分隔（如 \"1M17,2ITY\"）",
                },
                "limit": {
                    "type": "integer",
                    "description": f"最多列几处，默认 {MAX_POCKETS_SHOWN}，上限 {MAX_POCKETS_LISTED}",
                },
            },
            "required": ["receptor"],
            "additionalProperties": False,
        },
    )
    primary_argument = "receptor"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：detect_pockets 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        raw = str(arguments.get("receptor") or "").strip()
        if not raw:
            return ToolResult(
                output="缺少参数 receptor。先 registry 看清有哪份受体。",
                failed=True,
            )
        try:
            entry = ledger.get(raw)
            expect_handle(entry, ReceptorHandle, "receptor")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        try:
            radius = _number_argument(
                arguments, "radius", POCKET_RADIUS, MIN_POCKET_RADIUS, MAX_POCKET_RADIUS
            )
            padding = _number_argument(
                arguments, "padding", DEFAULT_POCKET_PADDING, 0.0, MAX_POCKET_PADDING
            )
            limit = _int_argument(
                arguments, "limit", MAX_POCKETS_SHOWN, 1, MAX_POCKETS_LISTED
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        sources_raw = str(arguments.get("sources") or "auto").strip().lower()
        uniprot = str(arguments.get("uniprot") or "").strip()
        candidates = _split_tokens(arguments.get("candidates"))
        pdb_id = _inherited_meta(ledger, entry, "pdb_id")
        if pdb_id:
            try:
                pdb_id = structure.normalize_pdb_id(pdb_id)
            except ValueError:
                pdb_id = ""

        if sources_raw in ("auto", "all"):
            plan = ["ligand"]
            if candidates:
                plan.append("prior")
            if uniprot:
                plan.append("complex")
            auto = sources_raw == "auto"
        else:
            plan = [token.lower() for token in _split_tokens(sources_raw)]
            unknown = [token for token in plan if token not in KNOWN_LAYERS]
            if unknown:
                return ToolResult(
                    output=(
                        f"sources 里有不认识的值：{'、'.join(unknown)}。"
                        f"只能是 {' / '.join(KNOWN_LAYERS)}，或 auto / all"
                    ),
                    failed=True,
                )
            if not plan:
                return ToolResult(output="sources 不能是空的。", failed=True)
            auto = False

        try:
            coordinate = _coordinate_of(entry)
            text = await asyncio.to_thread(
                coordinate.read_text, encoding="utf-8", errors="replace"
            )
            doc = await asyncio.to_thread(pdbtext.parse, text)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        except OSError as error:
            return ToolResult(
                output=f"读受体文件失败（{type(error).__name__}：{error}）", failed=True
            )
        except pdbtext.PdbEditError as error:
            return ToolResult(
                output=f"受体坐标无法按标准 PDB 列位解析：{error}", failed=True
            )

        facts = await asyncio.to_thread(structure.parse_pdb, text, pdb_id=pdb_id)
        chains = _chains_of(entry, facts)

        collected: list[dict[str, Any]] = []
        notes: list[str] = []
        if sources_raw == "all":
            missing = []
            if not uniprot:
                missing.append("复合物（缺 uniprot）")
            if not candidates:
                missing.append("先验（缺 candidates）")
            if missing:
                notes.append(
                    f"sources=all 未包含 {'、'.join(missing)}；其余来源按可用情况查询"
                )
        excluded_total: dict[str, int] = {}
        for layer in plan:
            if auto and collected:
                break
            bundle = await self._run_layer(
                layer,
                text=text,
                doc=doc,
                entry=entry,
                chains=chains,
                radius=radius,
                uniprot=uniprot,
                candidates=candidates,
                pdb_id=pdb_id,
            )
            if isinstance(bundle, ToolResult):
                return bundle
            if bundle.note:
                notes.append(bundle.note)
            # 排掉了什么要说出来：用户看不到的就是没发生的。脂质那一类尤其要报，
            # 否则「这处口袋怎么没了」与「这份结构本来就没有配体」分不开。
            for reason, count in (bundle.excluded or {}).items():
                excluded_total[reason] = excluded_total.get(reason, 0) + count
            if bundle.pockets:
                collected.extend(
                    _normalize_pockets(
                        bundle.pockets, layer=layer, radius=radius, padding=padding
                    )
                )

        if excluded_total:
            detail = "、".join(
                f"{reason} {count} 个" for reason, count in sorted(excluded_total.items())
            )
            notes.append(f"筛掉的杂原子组：{detail}")

        if not collected:
            return ToolResult(
                output=(
                    "没有算出口袋。\n"
                    + "\n".join(f"  · {note}" for note in notes if note)
                    + "\n要给复合物来源就补 uniprot，要给先验来源就补 candidates。"
                ),
                meta={"count": 0, "layers": plan},
            )

        _sort_pockets(collected)
        params = {
            "receptor": str(entry.fingerprint or entry.path or ""),
            "radius": radius,
            "padding": padding,
            "sources": plan,
            "uniprot": uniprot,
            "candidates": candidates,
            "pdb_id": pdb_id,
            "format": 1,
        }
        stem = f"{entry.handle}-pockets"
        try:
            target, reused = await asyncio.to_thread(
                products.content_dir,
                pockets_dir(),
                stem,
                params,
                (POCKET_SET_FILE, SET_PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(
                output=f"口袋产物目录失败（{type(error).__name__}：{error}）", failed=True
            )

        if reused:
            try:
                payload = await asyncio.to_thread(
                    products.read_json, target / POCKET_SET_FILE
                )
            except (OSError, ValueError) as error:
                return ToolResult(
                    output=f"复用旧产物时读 {POCKET_SET_FILE} 失败（{type(error).__name__}：{error}）",
                    failed=True,
                )
            pockets = payload.get("pockets") or []
            if not pockets:
                return ToolResult(
                    output=f"旧产物 {target} 里没有口袋，无法复用；请核对来源文件。", failed=True
                )
            fingerprint = await asyncio.to_thread(fingerprint_path, target)
            handle, ledger_reused = await asyncio.to_thread(
                _register_set,
                ledger,
                target=target,
                fingerprint=fingerprint,
                summary=_set_summary(pockets),
                pockets=pockets,
                receptor=entry.handle,
                params=params,
            )
            return ToolResult(
                output=_render_pockets(
                    handle=handle,
                    pockets=pockets,
                    total=len(pockets),
                    shown=limit,
                    reused=True,
                    note="",
                ),
                meta={
                    "handle": handle,
                    "count": len(pockets),
                    "reused": ledger_reused,
                },
            )

        payload = {
            "kind": "pockets",
            "receptor": {
                "handle": str(entry.handle),
                "fingerprint": str(entry.fingerprint or ""),
            },
            "params": params,
            "pockets": collected,
            "empty_reason": "",
        }

        def _persist() -> None:
            target.mkdir(parents=True, exist_ok=True)
            products.write_json_atomic(target / POCKET_SET_FILE, payload)
            # 最后写：缺它说明上一次写在中间崩了，不能当完整产物复用。
            products.write_json_atomic(target / SET_PARAMS_FILE, params)

        try:
            await asyncio.to_thread(_persist)
        except OSError as error:
            return ToolResult(
                output=f"写口袋产物失败（{type(error).__name__}：{error}）", failed=True
            )

        fingerprint = await asyncio.to_thread(fingerprint_path, target)
        handle, ledger_reused = await asyncio.to_thread(
            _register_set,
            ledger,
            target=target,
            fingerprint=fingerprint,
            summary=_set_summary(collected),
            pockets=collected,
            receptor=entry.handle,
            params=params,
        )
        return ToolResult(
            output=_render_pockets(
                handle=handle,
                pockets=collected,
                total=len(collected),
                shown=limit,
                reused=False,
                note="；".join(note for note in notes if note),
            ),
            meta={
                "handle": handle,
                "count": len(collected),
                "reused": ledger_reused,
            },
        )

    async def _run_layer(
        self,
        layer: str,
        *,
        text: str,
        doc: pdbtext.PdbDocument,
        entry: Any,
        chains: tuple[str, ...],
        radius: float,
        uniprot: str,
        candidates: Sequence[str],
        pdb_id: str,
    ) -> PocketBundle | ToolResult:
        """跑一层来源。缺参数时返回一条可操作的失败，不静默跳过。"""
        if layer == "ligand":
            ligand_text = ""
            meta = getattr(entry, "meta", {}) or {}
            ligand_file = str(meta.get("ligand_file") or "").strip()
            path = getattr(entry, "path", None)
            if (
                ligand_file
                and path is not None
                and await asyncio.to_thread(Path(path).is_dir)
            ):
                candidate = Path(path) / ligand_file
                if await asyncio.to_thread(candidate.is_file):
                    try:
                        ligand_text = await asyncio.to_thread(
                            candidate.read_text, encoding="utf-8", errors="replace"
                        )
                    except OSError:
                        ligand_text = ""
            if ligand_text:
                return await asyncio.to_thread(
                    _ligand_bundle,
                    doc,
                    ligand_text=ligand_text,
                    ligand_label=str(meta.get("ligand_label") or ""),
                    chains=chains,
                    radius=radius,
                    pdb_id=pdb_id,
                )
            return await asyncio.to_thread(
                _structure_bundle, text, chains=chains, radius=radius, pdb_id=pdb_id
            )

        if layer == "complex":
            if not uniprot:
                return ToolResult(
                    output=(
                        "要走复合物来源就得给 uniprot（如 P00519）。"
                        "不知道编号就先 target_lookup 查。"
                    ),
                    failed=True,
                )
            return await asyncio.to_thread(
                complex_pockets,
                uniprot=uniprot,
                receptor_chains=chains,
                radius=radius,
            )

        if layer == "prior":
            if not candidates:
                return ToolResult(
                    output=(
                        "要走先验来源就得给 candidates（PDB 编号清单）。"
                        "编号要来自用户或 search_pdb 的结果，不要凭记忆写。"
                    ),
                    failed=True,
                )
            bundle, verdicts = await asyncio.to_thread(
                prior_pockets,
                receptor_text=text,
                candidates=candidates,
                receptor_chains=chains,
                radius=radius,
            )
            rejected = [item for item in verdicts if not item.ok]
            if rejected:
                bundle.note += "；剔除：" + "、".join(
                    f"{item.pdb_id}（{item.state}）" for item in rejected[:5]
                )
            return bundle

        return ToolResult(output=f"不认识的来源：{layer}", failed=True)


def _parse_residue_tokens(
    doc: pdbtext.PdbDocument, tokens: Sequence[str]
) -> tuple[list[pdbtext.ResidueKey], list[str]]:
    """把 `A:315` / `A:315A` 解析成残基键。

    序号与插入码分开匹配：`A:315A` 是「315 号、插入码 A」，与 `A:315` 不是同一个
    残基。同号有多个插入码时**不自动猜**——列出同号的候选，让调用方自己说清。
    """
    names: dict[pdbtext.ResidueKey, str] = {}
    for atom in doc.atoms:
        names.setdefault(atom.key, atom.resname)

    exact = {str(key): key for key in names}
    by_number: dict[tuple[str, str], list[pdbtext.ResidueKey]] = {}
    for key in names:
        by_number.setdefault((key.chain, key.number), []).append(key)

    resolved: list[pdbtext.ResidueKey] = []
    problems: list[str] = []
    for token in tokens:
        key = exact.get(token)
        if key is None and ":" in token:
            chain, _, number = token.partition(":")
            candidates = by_number.get((chain, number), [])
            if len(candidates) == 1:
                key = candidates[0]
            elif len(candidates) > 1:
                listed = "、".join(str(item) for item in candidates)
                problems.append(f"{token} 有多个插入码：{listed}（请写全，如 {listed.split('、')[0]}）")
                continue
        if key is None:
            problems.append(f"{token} 在受体里不存在")
            continue
        resolved.append(key)
    return resolved, problems


def _chain_ranges(doc: pdbtext.PdbDocument) -> str:
    bounds: dict[str, tuple[str, str]] = {}
    for atom in doc.atoms:
        if atom.is_hetero:
            continue
        current = bounds.get(atom.chain)
        if current is None:
            bounds[atom.chain] = (atom.number, atom.number)
        else:
            low, high = current
            bounds[atom.chain] = (min(low, atom.number), max(high, atom.number))
    return "、".join(f"{chain or '·'} {low}–{high}" for chain, (low, high) in bounds.items())


def _residue_atoms(
    doc: pdbtext.PdbDocument, keys: Sequence[pdbtext.ResidueKey]
) -> tuple[tuple[float, float, float], ...]:
    wanted = set(keys)
    return tuple(
        atom.coord
        for atom in doc.atoms
        if atom.key in wanted and not atom.is_hetero and pdbtext.is_heavy(atom)
    )


def _vector(raw: str, *, label: str) -> tuple[float, float, float]:
    parts = [part for part in re.split(r"[,\s]+", raw.strip()) if part]
    if len(parts) != 3:
        raise ToolError(f"{label} 要三个数（x,y,z），收到的是 {raw!r}")
    values: list[float] = []
    for part in parts:
        try:
            values.append(float(part))
        except ValueError:
            raise ToolError(f"{label} 里的 {part!r} 不是数字") from None
    # NaN 与任何数比较都是假，后面的范围检查挡不住它。
    if not all(math.isfinite(value) for value in values):
        raise ToolError(f"{label} 里有 NaN 或无穷大：{raw!r}")
    return (values[0], values[1], values[2])


def _register_pocket(
    ledger: SessionLedger,
    *,
    target: Path,
    fingerprint: str,
    summary: str,
    receptor: ReceptorHandle,
    pocket: dict[str, Any],
    source: str,
    site: str = "",
    frame: str = "",
    evidence_class: str = "",
    replaces: str = "",
) -> tuple[str, bool]:
    existing = ledger.find(kind="artifact", fingerprint=fingerprint)
    for candidate in existing:
        if str(candidate.meta.get("kind") or "") == "pocket":
            if replaces:
                ledger.supersede(replaces, candidate.handle)
            return str(candidate.handle), True
    entry = ledger.add(
        "artifact",
        path=target,
        summary=summary,
        fingerprint=fingerprint,
        parents=[receptor],
        site=site,
        frame=frame,
        evidence_class=evidence_class,
        meta={
            "kind": "pocket",
            "stage": "pocket",
            "source": source,
            "center": pocket.get("center"),
            "size": (pocket.get("box") or {}).get("size"),
            "residue_count": len(pocket.get("residues") or []),
            "receptor": str(receptor),
            "site": site,
            "frame": frame,
            "evidence_class": evidence_class,
        },
    )
    if replaces:
        ledger.supersede(replaces, entry.handle)
    return str(entry.handle), False


class DefinePocketTool(Tool):
    """把一处口袋定义成可复用的对象。"""

    spec = ToolSpec(
        name="define_pocket",
        description=(
            "已确定的单个区域或完整候选集合需要正式登记吗？\n"
            "输入：单项可选 pockets+index、receptor+residues 或 receptor+center+size；集合用 receptor+collection_file，各路互斥。\n"
            "输出：核对来源、归属和文件后返回单个口袋或完整集合的稳定引用。\n"
            "边界：临时分析无需登记；登记不代表确认，也不自动计算画像。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "pockets": {
                    "type": "string",
                    "description": "已有可用的口袋集 handle，例如 artifact#3",
                },
                "index": {
                    "type": "integer",
                    "description": "口袋集里的序号（从 1 开始）",
                },
                "receptor": {
                    "type": "string",
                    "description": "受体 handle；用 residues / center+size 时必填",
                },
                "residues": {
                    "type": "string",
                    "description": "残基清单，链:序号，逗号或空格分隔，例如 \"A:315,A:319,A:330\"",
                },
                "center": {
                    "type": "string",
                    "description": "盒子中心，例如 \"12.3,4.5,8.9\"，与 size 成对给",
                },
                "size": {
                    "type": "string",
                    "description": "盒子边长（埃），例如 \"22,18,20\"，与 center 成对给",
                },
                "padding": {
                    "type": "number",
                    "description": (
                        f"由残基算盒子时四周留多少埃，默认 {DEFAULT_POCKET_PADDING:g}，"
                        f"上限 {MAX_POCKET_PADDING:g}"
                    ),
                },
                "name": {
                    "type": "string",
                    "description": "显示名，例如 ATP 位点",
                },
                "site": {
                    "type": "string",
                    "description": "位点标识，例如 pore_region、VSD4；同一受体不同位点靠它区分",
                },
                "frame": {
                    "type": "string",
                    "description": "坐标参照，例如 8I5G:A；留空时尽量从受体登记信息取",
                },
                "evidence_class": {
                    "type": "string",
                    "description": "证据等级：experimental / transferred / predicted / inferred；留空按来源推断",
                },
                "replaces": {
                    "type": "string",
                    "description": "被本口袋替代的旧口袋 handle；给了才建立替代关系",
                },
                "collection_file": {
                    "type": "string",
                    "description": "已生成的候选集合 JSON；与单对象输入互斥",
                },
            },
            "additionalProperties": False,
        },
    )
    primary_argument = "pockets"
    evidence_key = ("receptor",)
    context_argument = "ledger"
    session_argument = "session"
    session_optional = True
    root_argument = "root"
    root_optional = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：define_pocket 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        collection_raw = arguments.get("collection_file")
        if collection_raw is not None:
            if not isinstance(collection_raw, str) or not collection_raw.strip():
                return ToolResult(output="collection_file 应当是非空的本任务文件路径。", failed=True)
            incompatible = ("pockets", "index", "residues", "center", "size", "padding", "name", "site", "frame", "evidence_class", "replaces")
            if any(arguments.get(key) is not None for key in incompatible):
                return ToolResult(output="集合登记与单个口袋定义参数互斥；只提供 collection_file 和 receptor。", failed=True)
            return await self._register_collection(arguments, ledger, collection_raw.strip())

        raw_pockets = str(arguments.get("pockets") or "").strip()
        raw_residues = str(arguments.get("residues") or "").strip()
        center_raw = str(arguments.get("center") or "").strip()
        size_raw = str(arguments.get("size") or "").strip()
        index_raw = arguments.get("index")
        raw_receptor = str(arguments.get("receptor") or "").strip()
        name = str(arguments.get("name") or "").strip()
        site = str(arguments.get("site") or "").strip()
        raw_frame = str(arguments.get("frame") or "").strip()
        evidence_class = str(arguments.get("evidence_class") or "").strip()
        replaces = str(arguments.get("replaces") or "").strip()
        if evidence_class and evidence_class not in EVIDENCE_CLASSES:
            return ToolResult(
                output=(
                    f"evidence_class 只能取 {' / '.join(EVIDENCE_CLASSES)} 之一，"
                    f"收到 {evidence_class!r}"
                ),
                failed=True,
            )

        if bool(center_raw) != bool(size_raw):
            return ToolResult(
                output="center 与 size 必须成对给：只给一个算不出盒子。", failed=True
            )
        manual = bool(raw_residues) or bool(center_raw)
        if raw_pockets and manual:
            return ToolResult(
                output="pockets 与 residues / center+size 只能二选一：前者是选现成的，后者是现定义。",
                failed=True,
            )
        if not raw_pockets and not manual:
            return ToolResult(
                output=(
                    "请提供一路单项定义：pockets+index、receptor+residues 或 "
                    "receptor+center+size；完整集合使用 receptor+collection_file。"
                ),
                failed=True,
            )
        if raw_pockets and index_raw is None:
            return ToolResult(
                output="给了 pockets 还要给 index（从 1 开始），说明选哪一处。",
                failed=True,
            )
        if index_raw is not None and not raw_pockets:
            return ToolResult(
                output="index 只能和 pockets 一起用；现定义口袋请用 residues 或 center+size。",
                failed=True,
            )

        try:
            padding = _number_argument(
                arguments, "padding", DEFAULT_POCKET_PADDING, 0.0, MAX_POCKET_PADDING
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)

        receptor_entry = None
        pockets_entry = None
        if raw_pockets:
            from vsagent.core.agent.validators.inputs import unusable

            bad = await asyncio.to_thread(unusable, [raw_pockets], ledger)
            if bad:
                return ToolResult(output=f"口袋集不可用：{bad[0][1]}", failed=True)
            try:
                pockets_entry = ledger.get(raw_pockets)
                expect_handle(pockets_entry, ArtifactHandle, "pockets")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            if str(pockets_entry.meta.get("kind") or "") != "pockets":
                return ToolResult(
                    output=(
                        f"{pockets_entry.handle} 不是口袋集（meta.kind="
                        f"{pockets_entry.meta.get('kind') or '空'}）。"
                        "请核对集合的类型、状态和来源。"
                    ),
                    failed=True,
                )
            for parent in pockets_entry.parents:
                if isinstance(parent, ReceptorHandle):
                    receptor_entry = ledger.get(parent)
                    break
            if receptor_entry is None:
                return ToolResult(
                    output=f"{pockets_entry.handle} 没有挂受体，找不到它的坐标来源。",
                    failed=True,
                )
        else:
            if not raw_receptor:
                return ToolResult(
                    output="用 residues / center+size 时要给 receptor（这份口袋属于哪条受体）。",
                    failed=True,
                )
            try:
                receptor_entry = ledger.get(raw_receptor)
                expect_handle(receptor_entry, ReceptorHandle, "receptor")
            except Exception as error:
                return ToolResult(output=str(error), failed=True)

        if replaces:
            try:
                old = ledger.get(replaces)
            except Exception as error:
                return ToolResult(output=str(error), failed=True)
            if str(old.meta.get("kind") or "") != "pocket":
                return ToolResult(
                    output=f"replaces 要的是口袋 handle，{replaces} 是 {old.meta.get('kind') or '未知类型'}",
                    failed=True,
                )
            if str(old.meta.get("receptor") or "") != str(receptor_entry.handle):
                return ToolResult(
                    output=(
                        f"{replaces} 属于 {old.meta.get('receptor') or '未登记受体'}，"
                        f"不能替代 {receptor_entry.handle} 下的口袋"
                    ),
                    failed=True,
                )

        try:
            coordinate = _coordinate_of(receptor_entry)
            text = await asyncio.to_thread(
                coordinate.read_text, encoding="utf-8", errors="replace"
            )
            doc = await asyncio.to_thread(pdbtext.parse, text)
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        except OSError as error:
            return ToolResult(
                output=f"读受体文件失败（{type(error).__name__}：{error}）", failed=True
            )
        except pdbtext.PdbEditError as error:
            return ToolResult(
                output=f"受体坐标无法按标准 PDB 列位解析：{error}", failed=True
            )

        facts = await asyncio.to_thread(structure.parse_pdb, text)
        chains = _chains_of(receptor_entry, facts)
        receptor_frame = _frame_of(receptor_entry, chains)
        if raw_frame and receptor_frame and raw_frame != receptor_frame:
            return ToolResult(
                output=(
                    f"frame 写的是 {raw_frame}，但受体 {receptor_entry.handle} 的坐标系是 "
                    f"{receptor_frame}。口袋中心按受体坐标记，两者不一致时下游会把"
                    "数字套到错误的坐标上；先 align_structures 把结构叠合，再来定义口袋。"
                ),
                failed=True,
            )
        frame = receptor_frame or raw_frame
        source = ""
        pocket: dict[str, Any] = {}

        if raw_pockets:
            try:
                index = int(index_raw)
            except (TypeError, ValueError):
                return ToolResult(output="index 应当是整数（从 1 开始）。", failed=True)
            pocket_set_dir = (
                Path(pockets_entry.path) if pockets_entry.path is not None else None
            )
            if pocket_set_dir is None or not await asyncio.to_thread(pocket_set_dir.is_dir):
                return ToolResult(
                    output=(
                        f"{pockets_entry.handle} 的产物目录不在了（{pockets_entry.path}）。"
                        "请核对该集合的持久文件是否仍可用。"
                    ),
                    failed=True,
                )
            try:
                payload = await asyncio.to_thread(
                    products.read_json, pocket_set_dir / POCKET_SET_FILE
                )
            except (OSError, ValueError) as error:
                return ToolResult(
                    output=(
                        f"读口袋集失败（{type(error).__name__}：{error}）。"
                        "请核对该集合的持久文件是否仍可用。"
                    ),
                    failed=True,
                )
            pockets = payload.get("pockets") or []
            chosen = next(
                (
                    item
                    for item in pockets
                    if isinstance(item, dict) and int(item.get("index") or 0) == index
                ),
                None,
            )
            if chosen is None:
                return ToolResult(
                    output=(
                        f"{pockets_entry.handle} 里没有第 {index} 处口袋；"
                        f"现有 {len(pockets)} 处（1–{len(pockets)}）。"
                    ),
                    failed=True,
                )
            pocket = dict(chosen)
            source = str(chosen.get("source") or "ligand")
            pocket["defined_from"] = str(pockets_entry.handle)

        elif raw_residues:
            tokens = _split_tokens(raw_residues)
            if not tokens:
                return ToolResult(output="residues 不能是空的。", failed=True)
            keys, problems = _parse_residue_tokens(doc, tokens)
            if problems:
                return ToolResult(
                    output=(
                        "这些残基对不上：\n  · "
                        + "\n  · ".join(problems)
                        + f"\n这份受体的链与编号范围：{_chain_ranges(doc) or '（没有聚合物残基）'}"
                    ),
                    failed=True,
                )
            coords = _residue_atoms(doc, keys)
            if not coords:
                return ToolResult(
                    output="这些残基上没有重原子，算不出盒子。", failed=True
                )
            try:
                center, size = pdbtext.calc_box(coords, padding)
            except pdbtext.PdbEditError as error:
                return ToolResult(output=str(error), failed=True)
            residues: list[dict[str, Any]] = []
            names = {atom.key: atom.resname for atom in doc.atoms}
            for key in keys:
                entry_dict: dict[str, Any] = {
                    "chain": key.chain,
                    "resseq": int(key.number) if key.number.isdigit() else key.number,
                    "resname": names.get(key, ""),
                }
                if key.icode:
                    entry_dict["icode"] = key.icode
                residues.append(entry_dict)
            pocket = {
                "center": [round(value, 3) for value in center],
                "radius": 0.0,
                "source": "residues",
                "layer": "manual",
                "residues": residues,
                "support": {"complexes": 0, "pdb_ids": [], "ligands": []},
                "box": {
                    "center": [round(value, 3) for value in center],
                    "size": [round(value, 3) for value in size],
                    "source": "residues",
                },
            }
            source = "residues"

        else:
            try:
                center = _vector(center_raw, label="center")
                size = _vector(size_raw, label="size")
            except ToolError as error:
                return ToolResult(output=str(error), failed=True)
            if any(value <= 0 for value in size):
                return ToolResult(
                    output="size 的三个数都要大于 0（单位是埃）。", failed=True
                )
            pocket = {
                "center": [round(value, 3) for value in center],
                "radius": 0.0,
                "source": "explicit",
                "layer": "manual",
                "residues": [],
                "support": {"complexes": 0, "pdb_ids": [], "ligands": []},
                "box": {
                    "center": [round(value, 3) for value in center],
                    "size": [round(value, 3) for value in size],
                    "source": "explicit",
                },
            }
            source = "explicit"

        evidence_class = evidence_class or _default_evidence(source)
        if name:
            pocket["name"] = name
        pocket["receptor"] = str(receptor_entry.handle)
        pocket["chains"] = list(chains)
        pocket["site"] = site
        pocket["frame"] = frame
        pocket["evidence_class"] = evidence_class

        params = {
            "receptor": str(receptor_entry.fingerprint or ""),
            "source": source,
            "center": pocket["center"],
            "size": pocket["box"]["size"],
            "residues": [
                f"{item.get('chain')}:{item.get('resseq')}{item.get('icode') or ''}"
                for item in pocket["residues"]
            ],
            "defined_from": pocket.get("defined_from") or "",
            "site": site,
            "frame": frame,
            "evidence_class": evidence_class,
            "format": 1,
        }
        stem = f"{receptor_entry.handle}-{name or source}-pocket"
        try:
            target, reused = await asyncio.to_thread(
                products.content_dir,
                pockets_dir(),
                stem,
                params,
                (POCKET_FILE, SET_PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(
                output=f"口袋产物目录失败（{type(error).__name__}：{error}）", failed=True
            )

        if reused:
            try:
                payload = await asyncio.to_thread(
                    products.read_json, target / POCKET_FILE
                )
            except (OSError, ValueError) as error:
                return ToolResult(
                    output=f"复用旧产物时读 {POCKET_FILE} 失败（{type(error).__name__}：{error}）",
                    failed=True,
                )
            pocket = payload
            fingerprint = await asyncio.to_thread(fingerprint_path, target)
            handle, ledger_reused = await asyncio.to_thread(
                _register_pocket,
                ledger,
                target=target,
                fingerprint=fingerprint,
                summary=str(pocket.get("summary") or "口袋"),
                receptor=receptor_entry.handle,
                pocket=pocket,
                source=source,
                site=site,
                frame=frame,
                evidence_class=evidence_class,
                replaces=replaces,
            )
            return self._render(handle, pocket, reused=True, ledger_reused=ledger_reused)

        pocket["summary"] = self._summary(pocket, source, name)

        def _persist() -> None:
            target.mkdir(parents=True, exist_ok=True)
            products.write_json_atomic(target / POCKET_FILE, pocket)
            products.write_json_atomic(target / SET_PARAMS_FILE, params)

        try:
            await asyncio.to_thread(_persist)
        except OSError as error:
            return ToolResult(
                output=f"写口袋产物失败（{type(error).__name__}：{error}）", failed=True
            )

        fingerprint = await asyncio.to_thread(fingerprint_path, target)
        handle, ledger_reused = await asyncio.to_thread(
            _register_pocket,
            ledger,
            target=target,
            fingerprint=fingerprint,
            summary=pocket["summary"],
            receptor=receptor_entry.handle,
            pocket=pocket,
            source=source,
            site=site,
            frame=frame,
            evidence_class=evidence_class,
            replaces=replaces,
        )
        return self._render(handle, pocket, reused=False, ledger_reused=ledger_reused)

    async def _register_collection(self, arguments: dict[str, Any], ledger: SessionLedger, raw: str) -> ToolResult:
        from vsagent.core.agent.execution.pocket_scope import scope_for
        from vsagent.core.agent.validators.inputs import unusable

        session = arguments.get("session")
        root = arguments.get("root")
        if session is None or root is None:
            return ToolResult(output="集合登记需要当前任务及工作目录，无法核对来源。", failed=True)
        scope = scope_for(session, root)
        permitted, reason = scope.permitted("read", {"path": raw})
        if not permitted:
            return ToolResult(output=f"集合未登记：{reason}", failed=True)
        given = Path(raw).expanduser()
        source = (given if given.is_absolute() else scope.workspace / given).resolve()
        if not source.is_file() or not source.is_relative_to(scope.writable):
            return ToolResult(output="集合未登记：文件缺失、类型不符或不属于本任务。", failed=True)
        receptor_raw = arguments.get("receptor")
        if not isinstance(receptor_raw, str) or not receptor_raw.strip():
            return ToolResult(output="集合未登记：需要明确 receptor 来源。", failed=True)
        bad = await asyncio.to_thread(unusable, [receptor_raw], ledger)
        if bad:
            return ToolResult(output=f"集合未登记：受体不可用：{bad[0][1]}", failed=True)
        try:
            receptor = ledger.get(receptor_raw)
            expect_handle(receptor, ReceptorHandle, "receptor")
        except Exception as error:
            return ToolResult(output=f"集合未登记：{error}", failed=True)
        try:
            payload = await asyncio.to_thread(products.read_json, source)
        except (OSError, ValueError) as error:
            return ToolResult(output=f"集合未登记：JSON 读取失败：{error}", failed=True)
        if not isinstance(payload, dict) or set(payload) != {"receptor", "pockets"}:
            return ToolResult(output="集合未登记：只接受 receptor 与 pockets 两个字段。", failed=True)
        if payload["receptor"] != str(receptor.handle):
            return ToolResult(output="集合未登记：文件中的受体引用与本次指定受体不一致。", failed=True)
        rows = payload["pockets"]
        if not isinstance(rows, list) or not rows:
            return ToolResult(output="集合未登记：正式集合需要至少一条有效候选。", failed=True)
        validated: list[dict[str, Any]] = []
        for index, item in enumerate(rows, 1):
            if not isinstance(item, dict) or set(item) != {"center", "size", "source"}:
                return ToolResult(output=f"集合未登记：第 {index} 条字段不完整或含未授权状态。", failed=True)
            center, size, provenance = item["center"], item["size"], item["source"]
            if not isinstance(center, list) or not isinstance(size, list) or len(center) != 3 or len(size) != 3 or not isinstance(provenance, str) or not provenance.strip():
                return ToolResult(output=f"集合未登记：第 {index} 条坐标、大小或来源不合格。", failed=True)
            if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in center + size) or any(value <= 0 for value in size):
                return ToolResult(output=f"集合未登记：第 {index} 条包含无效数字。", failed=True)
            if any(item["center"] == center and item["box"]["size"] == size for item in validated):
                return ToolResult(output=f"集合未登记：第 {index} 条区域与已有候选重复。", failed=True)
            validated.append({"index": index, "center": center, "box": {"center": center, "size": size, "source": "explicit"}, "source": provenance.strip(), "layer": "manual", "residues": [], "support": {"complexes": 0, "pdb_ids": [], "ligands": []}})
        params = {"format": 1, "mode": "file", "receptor": str(receptor.handle), "fingerprint": receptor.fingerprint, "source_hash": await asyncio.to_thread(fingerprint_path, source)}
        try:
            target, reused = await asyncio.to_thread(products.content_dir, pockets_dir(), f"{receptor.handle}-collection", params, (POCKET_SET_FILE, SET_PARAMS_FILE))
            if not reused:
                def persist() -> None:
                    target.mkdir(parents=True, exist_ok=True)
                    products.write_json_atomic(target / POCKET_SET_FILE, {"kind": "pockets", "receptor": {"handle": str(receptor.handle), "fingerprint": receptor.fingerprint}, "params": params, "pockets": validated, "empty_reason": ""})
                    products.write_json_atomic(target / SET_PARAMS_FILE, params)
                await asyncio.to_thread(persist)
            else:
                existing_payload = await asyncio.to_thread(products.read_json, target / POCKET_SET_FILE)
                if existing_payload.get("pockets") != validated or existing_payload.get("receptor", {}).get("handle") != str(receptor.handle):
                    return ToolResult(output="集合未登记：同参数旧集合内容与本次候选不一致。", failed=True)
            if await asyncio.to_thread(fingerprint_path, source) != params["source_hash"]:
                return ToolResult(output="集合未登记：写入期间来源文件发生变化。", failed=True)
            fingerprint = await asyncio.to_thread(fingerprint_path, target)
            await asyncio.to_thread(ledger.reconcile)
            handle, ledger_reused = await asyncio.to_thread(_register_set, ledger, target=target, fingerprint=fingerprint, summary=_set_summary(validated), pockets=validated, receptor=receptor.handle, params=params)
        except OSError as error:
            return ToolResult(output=f"集合未登记：持久化失败：{error}", failed=True)
        return ToolResult(output=f"已登记候选集合 {handle}，共 {len(validated)} 项；可用 define_pocket 的 pockets+index 核对单项。",
                          meta={"handle": handle, "count": len(validated), "reused": ledger_reused, "source": str(source)})

    @staticmethod
    def _summary(pocket: dict[str, Any], source: str, name: str) -> str:
        center = pocket.get("center") or [0.0, 0.0, 0.0]
        size = (pocket.get("box") or {}).get("size") or [0.0, 0.0, 0.0]
        head = f"口袋 · {name}" if name else f"口袋 · {source}"
        return (
            f"{head} · 中心 ({center[0]:g}, {center[1]:g}, {center[2]:g})"
            f" · 盒子 {size[0]:g}×{size[1]:g}×{size[2]:g}"
            f" · {len(pocket.get('residues') or [])} 个残基"
        )

    @staticmethod
    def _render(
        handle: str, pocket: dict[str, Any], *, reused: bool, ledger_reused: bool
    ) -> ToolResult:
        center = pocket.get("center") or [0.0, 0.0, 0.0]
        size = (pocket.get("box") or {}).get("size") or [0.0, 0.0, 0.0]
        residues = pocket.get("residues") or []
        head = (
            f"登记表里已有同一处口袋：{handle}（未重复登记）。"
            if reused
            else f"已定义口袋，登记为 {handle}。"
        )
        lines = [
            head,
            f"中心 ({center[0]:g}, {center[1]:g}, {center[2]:g})，"
            f"盒子 {size[0]:g}×{size[1]:g}×{size[2]:g}，{len(residues)} 个残基，"
            f"来源 {pocket.get('source')}。",
        ]
        if residues:
            shown = "、".join(
                f"{item.get('chain')}:{item.get('resseq')}"
                for item in residues[:8]
            )
            rest = len(residues) - 8
            lines.append(f"残基：{shown}" + (f" 等 {len(residues)} 个" if rest > 0 else ""))
        if pocket.get("profile"):
            lines.extend(profile_lines(pocket["profile"]))
        lines.append("已登记对象；需要下游准备时请先核对任务授权与输入。")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "handle": handle,
                "reused": ledger_reused,
                "center": list(center),
                "size": list(size),
                "residue_count": len(residues),
            },
        )


def domain_tools() -> list[Tool]:
    """这组模块登记的全部工具。"""
    return [DetectPocketsTool(), DefinePocketTool()]


if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
