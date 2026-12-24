"""先验清单的取证与叠合：核序列、把配体搬进受体的参考系。

这一层**只做几何与比对，不碰网络**——下载由调用方（`pockets.prior_pockets`）负责，
所以它可被单独验，也不需要给测试留打桩点。

三个动作：

1. **取序列**（`sequences`）——一份坐标里每条聚合物链的一字母序列。
2. **核对并配对**（`best_pair`）——受体的链与候选的链两两比，取同一性最高的一对。
   同一性低于 `IDENTITY_FLOOR`、或覆盖度低于 `COVERAGE_FLOOR`，就是「这不是同一个蛋白」，
   该剔除。两道闸门各管一件事，理由见 `identity` 与 `COVERAGE_FLOOR`。
3. **叠合**（`superpose`）——按那一对链的 CA 原子求变换，把候选搬到受体的参考系里。

`moved_groups` 再把候选的配体坐标用这个变换搬过去。**搬进受体参考系是有意的**：
口袋的中心最终要当盒子用，而盒子是在受体的坐标系里——拿第一份复合物当参考系的话，
算出来的中心对不上受体。

**gemmi 是可选依赖**，所以在函数体里延迟导入，不在模块顶层 import
（这条由 `tests/test_agent.py::check_chemistry_gate` 用 AST 扫全仓守着）。
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, Iterable, Sequence

from vsagent.science import ScienceError
from vsagent.science import alignment as science_alignment
from vsagent.science import mapping as science_mapping
from vsagent.science import structure as science_structure

from ..tools import ToolError
from .chemistry import CHEM_INSTALL_HINT

__all__ = [
    "COVERAGE_FLOOR",
    "IDENTITY_FLOOR",
    "Verdict",
    "align_candidate",
    "best_pair",
    "chain_superposition",
    "identity",
    "moved_groups",
    "pocket_residues_of",
    "pocket_superposition",
    "residue_correspondence",
    "same_protein",
    "sequences",
    "superpose",
    "transform_atoms",
]

IDENTITY_FLOOR = 0.7
"""同一性低于这个值就当「不是同一个蛋白」，剔除。

分母取**较短的那条链**（见 `identity`）。这里曾经取较长的那条，理由是
「候选多出一大截时要看得出来」——但那个判断该由**覆盖度**回答，不该由同一性回答。
按长的那条算，208 aa 的表达构建体对 394 aa 的全长链会得到 0.528，
明明是 208 个残基一个不差，却被判成「另一个蛋白」（实测踩过：9QTN 对 8V8A）。

阈值 0.7 的来处是实测的两个点，不是拍的：同一份结构的受体与候选是 1.000，
而 EGFR（1M17）对 ABL（1IEP）这两条同科不同蛋白的链是 0.356。中间留了很宽的余量，
所以同源突变体（同一性通常在 0.95 以上）不会被误杀。
"""

COVERAGE_FLOOR = 0.5
"""覆盖度低于这个值也剔除。

**同一性只回答「比对区里像不像」，不回答「比上了多少」**。只覆盖两成的片段
哪怕 100% 相同，也不足以拿它的共晶配体当这个受体的口袋先验——配体完全可能
落在那没比上的八成上。所以两道闸门必须同时过：同一性挡住另一个蛋白，
覆盖度挡住「同一个蛋白的一小段」。

下限取 0.5 而不是 0.7：激酶域、ECD 这类构建体常常只有全长的一半上下，
真实场景里 208/394 = 0.53 就是应当放行的形状。
"""


@dataclasses.dataclass(frozen=True)
class Verdict:
    """一条候选的取证结论。**通过与否都要带原因**，否则报出来也没法查。"""

    pdb_id: str
    state: str
    """`"ok"` / `"missing"` / `"unreachable"` / `"mismatch"` / `"no_polymer"`。

    `missing` 与 `unreachable` 分开是有意的：前者是「这个编号不存在」（换个编号就好），
    后者是「没查成」（稍后重试可能就好），对用户的下一步动作相反。
    """

    reason: str
    pair: str = ""
    """配对的形式，形如 `A→A`。没走到配对这一步时留空。"""

    identity: float | None = None
    coverage: float | None = None
    """比对覆盖了**较短那条**的多少，取值 0–1。

    与 `identity` 并列输出而不是折成一个数：208/394 的构建体是「同一性 1.00、
    覆盖 0.53」，读者要自己判断这个覆盖够不够，工具不替他判断。
    """

    rmsd: float | None = None
    ligands: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.state == "ok"


def _gemmi() -> Any:
    """把 gemmi 取进来。缺依赖时给一条**能照着做**的错。

    刻意不用 `chemistry.require_chem()`：那一个查的是整张化学依赖表，
    本机只缺 rdkit 也会被它拦下，而这一步只要 gemmi。
    """
    try:
        import gemmi
    except ModuleNotFoundError as error:
        raise ToolError(
            f"叠合这一步要 gemmi，本机没有它（{error}）。"
            f"装上它：{CHEM_INSTALL_HINT}，装完重启会话即可。"
        ) from error
    return gemmi


def sequences(text: str) -> dict[str, str]:
    """一份坐标里每条**聚合物**链的一字母序列，键是链编号。

    只留第一个模型：多模型文件（NMR）里各模型的序列是一样的，收进来只是重复。
    非聚合物链（水、离子、配体）没有序列，不收。
    """
    try:
        document = science_structure.read_structure(text, format="pdb", label="<text>")
        return science_structure.get_sequences(document, model=1)
    except ScienceError as error:
        raise ToolError(f"这份坐标读不出来（{error}）") from error


# 同一性与配对规则只有一份实现在 `vsagent.science.mapping`；这里保留现役调用者用的名字。
identity = science_mapping.identity
best_pair = science_mapping.best_pair


def same_protein(
    identity_value: float,
    coverage: float,
    *,
    floor: float = IDENTITY_FLOOR,
    coverage_floor: float = COVERAGE_FLOOR,
) -> bool:
    """两道闸门都过才算同一个蛋白。阈值由本层默认值给出，比较只有一处实现。"""
    return science_mapping.same_protein(
        identity_value, coverage, floor=floor, coverage_floor=coverage_floor
    )


def _replace_coords(line: str, coord: Sequence[float]) -> str:
    if len(line) < 54:
        return line
    return (
        line[:30]
        + f"{coord[0]:8.3f}{coord[1]:8.3f}{coord[2]:8.3f}"
        + line[54:]
    )


def transform_atoms(atoms: Iterable[Any], matrix: Any, offset: Any) -> tuple[Any, ...]:
    """把一组原子坐标搬到参考系，返回新的原子记录，不动原来的那一份。"""
    items = list(atoms)
    try:
        moved = science_alignment.apply_transform(
            matrix, offset, [atom.coord for atom in items]
        )
    except ScienceError as error:
        raise ToolError(str(error)) from error
    return tuple(
        dataclasses.replace(
            atom,
            x=float(coord[0]),
            y=float(coord[1]),
            z=float(coord[2]),
            line=_replace_coords(str(getattr(atom, "line", "")), coord),
        )
        for atom, coord in zip(items, moved)
    )


def _chain_residues(
    text: str, chain: str
) -> list[tuple[tuple[str, str, str, str], tuple[float, float, float] | None]]:
    """一条聚合物链的残基键与 CA 坐标，保持坐标文件里的顺序。"""
    try:
        document = science_structure.read_structure(text, format="pdb", label="<text>")
    except ScienceError as error:
        raise ToolError(f"这份坐标读不出来（{error}）") from error
    residues = science_structure.get_residues(
        document, model=1, chain=chain, entity_type="polymer"
    )
    result: list[
        tuple[tuple[str, str, str, str], tuple[float, float, float] | None]
    ] = []
    for residue in residues:
        key = (residue.chain, str(residue.number), residue.icode, residue.resname)
        ca: tuple[float, float, float] | None = None
        for index in residue.atom_indices:
            atom = document.atoms[index]
            if atom.name.strip().upper() == "CA":
                ca = atom.coord
                break
        result.append((key, ca))
    return result


def _mapping_of(
    fixed_residues: Sequence[tuple[tuple[str, str, str, str], Any]],
    moving_residues: Sequence[tuple[tuple[str, str, str, str], Any]],
) -> dict[tuple[str, str, str, str], tuple[str, str, str, str]]:
    pairs = science_mapping.residue_correspondence(
        [key for key, _ in fixed_residues], [key for key, _ in moving_residues]
    )
    return dict(pairs)


def _fit_rigid(moving_xyz: Any, fixed_xyz: Any) -> tuple[Any, Any, float]:
    try:
        fit = science_alignment.kabsch(moving_xyz, fixed_xyz)
    except ScienceError as error:
        raise ToolError(str(error)) from error
    return fit.rotation, fit.translation, fit.rmsd


def residue_correspondence(
    fixed_text: str,
    moving_text: str,
    fixed_chain: str,
    moving_chain: str,
) -> dict[tuple[str, str, str, str], tuple[str, str, str, str]]:
    """按序列比对建立两条链的残基对应，键包含链、序号、插入码与残基名。

    与只按残基号相交不同，这里按序列比对配对：链编号不同、插入码存在或
    两端各有缺残基时仍能给出对应。方向固定为 fixed → moving。
    """
    fixed_residues = _chain_residues(fixed_text, fixed_chain)
    moving_residues = _chain_residues(moving_text, moving_chain)
    return _mapping_of(fixed_residues, moving_residues)


def chain_superposition(
    fixed_text: str,
    moving_text: str,
    fixed_chain: str,
    moving_chain: str,
) -> dict[str, Any]:
    """按两条链对应的 CA 原子做整链叠合，返回变换、RMSD、配对数与残基映射。"""
    fixed_residues = _chain_residues(fixed_text, fixed_chain)
    moving_residues = _chain_residues(moving_text, moving_chain)
    mapping = _mapping_of(fixed_residues, moving_residues)
    moving_ca = dict(moving_residues)
    pairs: list[tuple[tuple[str, str, str, str], tuple[str, str, str, str]]] = []
    fixed_xyz: list[tuple[float, float, float]] = []
    moving_xyz: list[tuple[float, float, float]] = []
    for fixed_key, fixed_ca in fixed_residues:
        if fixed_ca is None:
            continue
        moving_key = mapping.get(fixed_key)
        if moving_key is None:
            continue
        moving_value = moving_ca.get(moving_key)
        if moving_value is None:
            continue
        pairs.append((fixed_key, moving_key))
        fixed_xyz.append(fixed_ca)
        moving_xyz.append(moving_value)
    if len(pairs) < 3:
        return {
            "ok": False,
            "reason": (
                f"两条链共同带 CA 的对应残基只有 {len(pairs)} 个，"
                "至少 3 个才能做整链叠合"
            ),
            "matrix": None,
            "offset": None,
            "rmsd": None,
            "paired": len(pairs),
            "mapping": mapping,
            "pairs": pairs,
        }
    try:
        matrix, offset, rmsd = _fit_rigid(moving_xyz, fixed_xyz)
    except ToolError as error:
        return {
            "ok": False,
            "reason": str(error),
            "matrix": None,
            "offset": None,
            "rmsd": None,
            "paired": len(pairs),
            "mapping": mapping,
            "pairs": pairs,
        }
    return {
        "ok": True,
        "reason": "",
        "matrix": matrix,
        "offset": offset,
        "rmsd": float(rmsd),
        "paired": len(pairs),
        "mapping": mapping,
        "pairs": pairs,
    }


def pocket_superposition(
    fixed_text: str,
    moving_text: str,
    fixed_chain: str,
    moving_chain: str,
    pocket_residues: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """按口袋残基的 CA 做局部叠合；共同残基不足 3 个时返回原因。"""
    fixed_residues = _chain_residues(fixed_text, fixed_chain)
    moving_residues = _chain_residues(moving_text, moving_chain)
    mapping = _mapping_of(fixed_residues, moving_residues)
    fixed_ca = {key: value for key, value in fixed_residues if value is not None}
    moving_ca = {key: value for key, value in moving_residues if value is not None}
    pairs: list[tuple[tuple[str, str, str, str], tuple[str, str, str, str]]] = []
    fixed_xyz: list[tuple[float, float, float]] = []
    moving_xyz: list[tuple[float, float, float]] = []
    for residue in pocket_residues or ():
        if not isinstance(residue, dict):
            continue
        chain = str(residue.get("chain") or "")
        number = str(residue.get("resseq", residue.get("number", "")) or "")
        icode = str(residue.get("icode") or "")
        resname = str(residue.get("resname") or "")
        candidates = [
            key
            for key in fixed_ca
            if key[0] == chain and key[1] == number and key[2] == icode
            and (not resname or key[3] == resname)
        ]
        if not candidates:
            continue
        fixed_key = candidates[0]
        moving_key = mapping.get(fixed_key)
        if moving_key is None or moving_key not in moving_ca:
            continue
        pairs.append((fixed_key, moving_key))
        fixed_xyz.append(fixed_ca[fixed_key])
        moving_xyz.append(moving_ca[moving_key])
    if len(pairs) < 3:
        return {
            "ok": False,
            "reason": (
                f"共同带 CA 的口袋残基只有 {len(pairs)} 个，"
                "至少 3 个才能做局部口袋叠合"
            ),
            "matrix": None,
            "offset": None,
            "rmsd": None,
            "paired": len(pairs),
            "mapping": mapping,
            "pairs": pairs,
        }
    try:
        matrix, offset, rmsd = _fit_rigid(moving_xyz, fixed_xyz)
    except ToolError as error:
        return {
            "ok": False,
            "reason": str(error),
            "matrix": None,
            "offset": None,
            "rmsd": None,
            "paired": len(pairs),
            "mapping": mapping,
            "pairs": pairs,
        }
    return {
        "ok": True,
        "reason": "",
        "matrix": matrix,
        "offset": offset,
        "rmsd": float(rmsd),
        "paired": len(pairs),
        "mapping": mapping,
        "pairs": pairs,
    }


def pocket_residues_of(entry: Any, ledger: Any) -> dict[str, Any]:
    """从口袋产物读取残基列表与中心；读不到时返回空并说明。"""
    if isinstance(entry, str):
        try:
            entry = ledger.get(entry)
        except Exception as error:
            return {
                "residues": [],
                "center": None,
                "source": "",
                "note": f"口袋产物读不出来：{error}",
            }
    if entry is None:
        return {"residues": [], "center": None, "source": "", "note": "没有给口袋产物"}
    meta = dict(getattr(entry, "meta", {}) or {})
    kind = str(meta.get("kind") or "")
    residues = meta.get("residues") if isinstance(meta.get("residues"), list) else None
    center = meta.get("center")
    note = ""
    if residues is None:
        path = Path(str(getattr(entry, "path", "") or ""))
        payload: Any = None
        filename = ""
        if path.is_dir():
            for candidate_name in ("pocket.json", "pockets.json"):
                candidate = path / candidate_name
                if candidate.is_file():
                    try:
                        from . import products

                        payload = products.read_json(candidate)
                        filename = candidate_name
                        break
                    except Exception as error:
                        return {
                            "residues": [],
                            "center": None,
                            "source": kind,
                            "note": f"读口袋文件失败（{type(error).__name__}：{error}）",
                        }
        if isinstance(payload, dict):
            if filename == "pocket.json":
                residues = payload.get("residues") or []
                center = payload.get("center") or center
            else:
                pockets = payload.get("pockets") or []
                if pockets:
                    first = pockets[0]
                    residues = first.get("residues") or []
                    center = first.get("center") or center
                    if len(pockets) > 1:
                        note = f"取自 pockets.json 的第 1 个口袋（共 {len(pockets)} 个）"
                else:
                    residues = []
    if not residues:
        return {
            "residues": [],
            "center": center,
            "source": kind,
            "note": note or "口袋产物里没有残基列表",
        }
    normalized: list[dict[str, Any]] = []
    for item in residues:
        if not isinstance(item, dict):
            continue
        record = dict(item)
        if "resseq" not in record and "number" in record:
            record["resseq"] = record["number"]
        normalized.append(record)
    return {
        "residues": normalized,
        "center": center,
        "source": kind,
        "note": note,
        "count": len(normalized),
    }


def superpose(
    receptor_text: str,
    candidate_text: str,
    receptor_chain: str,
    candidate_chain: str,
) -> tuple[Any, float]:
    """按两条链的 CA 原子求变换。返回 (变换, rmsd)。

    变换的方向是**把候选搬到受体上**，所以拿它去乘候选的配体坐标，
    得到的就是受体参考系里的坐标。
    """
    result = chain_superposition(
        receptor_text, candidate_text, receptor_chain, candidate_chain
    )
    if not result["ok"]:
        raise ToolError(str(result["reason"]))
    gemmi = _gemmi()
    matrix = result["matrix"]
    offset = result["offset"]
    transform = gemmi.Transform(
        gemmi.Mat33([[float(value) for value in row] for row in matrix]),
        gemmi.Vec3(*(float(value) for value in offset)),
    )
    return transform, float(result["rmsd"])


def align_candidate(
    receptor_text: str,
    candidate_text: str,
    pdb_id: str,
    *,
    floor: float = IDENTITY_FLOOR,
    coverage_floor: float = COVERAGE_FLOOR,
) -> tuple[Verdict, Any | None]:
    """核对一份候选是不是这个受体，并给出叠合变换。返回 (结论, 变换或 None)。

    **只有核对通过才给变换。** 不通过时返回 None 而不是一个「差不多能用」的变换：
    变换在任何一对链之间都算得出来，算得出来不代表那两个东西是一回事。
    """
    try:
        receptor_seqs = sequences(receptor_text)
        candidate_seqs = sequences(candidate_text)
    except ToolError as error:
        return Verdict(pdb_id, "no_polymer", str(error)), None

    if not receptor_seqs:
        return Verdict(pdb_id, "no_polymer", "受体这一侧读不出聚合物链，无从比对"), None
    if not candidate_seqs:
        return Verdict(
            pdb_id, "no_polymer", "这份坐标里没有聚合物链（只有配体或水）"
        ), None

    pair = best_pair(receptor_seqs, candidate_seqs)
    assert pair is not None  # 两边都非空，best_pair 必有结果
    receptor_chain, candidate_chain, score, coverage = pair
    label = f"{receptor_chain}→{candidate_chain}"
    short, long = sorted(
        (len(receptor_seqs[receptor_chain]), len(candidate_seqs[candidate_chain]))
    )
    span = f"{short}/{long} 个残基（{coverage:.2f}）"

    if not same_protein(score, coverage, floor=floor, coverage_floor=coverage_floor):
        # 两道闸门分开说。混成一句「对不上」的话，模型会以为是同一性不够，
        # 转头去找「更完整」的编号——而这次的问题恰恰是构建体本来就该短。
        if score < floor:
            detail = (
                f"链序列与受体对不上：最高同一性只有 {score:.3f}（{label}），"
                f"低于门槛 {floor:.2f}——这一份多半是另一个蛋白"
            )
        else:
            detail = (
                f"比对区里一模一样（同一性 {score:.3f}，{label}），但只覆盖 {span}，"
                f"低于覆盖度下限 {coverage_floor:.2f}——比对上的只是这个蛋白的一小段，"
                "它的配体不能代表受体口袋"
            )
        return (
            Verdict(
                pdb_id,
                "mismatch",
                detail,
                pair=label,
                identity=score,
                coverage=coverage,
            ),
            None,
        )

    try:
        transform, rmsd = superpose(
            receptor_text, candidate_text, receptor_chain, candidate_chain
        )
    except ToolError as error:
        return (
            Verdict(
                pdb_id,
                "mismatch",
                f"叠合没成：{error}",
                pair=label,
                identity=score,
                coverage=coverage,
            ),
            None,
        )

    return (
        Verdict(
            pdb_id,
            "ok",
            f"同一性 {score:.3f}（{label}），覆盖 {span}，叠合 rmsd {rmsd:.3f} 埃",
            pair=label,
            identity=score,
            coverage=coverage,
            rmsd=rmsd,
        ),
        transform,
    )


def moved_groups(groups: Iterable[Any], transform: Any) -> tuple[Any, ...]:
    """把配体组的坐标搬进参考系，返回新的组。

    只重建原子与组，不动别的字段——`HeteroGroup` 与 `AtomRecord` 都是 frozen 的，
    所以这里造新的，不改原来的那一份。
    """
    gemmi = _gemmi()
    out: list[Any] = []
    for group in groups:
        atoms = []
        for atom in group.atoms:
            point = transform.apply(gemmi.Position(atom.x, atom.y, atom.z))
            atoms.append(dataclasses.replace(atom, x=point[0], y=point[1], z=point[2]))
        out.append(dataclasses.replace(group, atoms=tuple(atoms)))
    return tuple(out)


def describe(verdicts: Sequence[Verdict], limit: int = 20) -> list[str]:
    """把取证结论排成人看的几行。**缩进已经排好**，调用方直接铺进报告即可。

    超过 `limit` 条时截断，并写明怎么取全——不写的话读者会以为清单就这么长。
    """
    lines = [f"  先验清单取证：共 {len(verdicts)} 个编号。"]
    for verdict in verdicts[:limit]:
        mark = "通过" if verdict.ok else "剔除"
        lines.append(f"    {mark} {verdict.pdb_id}：{verdict.reason}")
    if len(verdicts) > limit:
        lines.append(
            f"    （只显示前 {limit} 条，另有 {len(verdicts) - limit} 条没显示——"
            "把清单分成几段再各调一次，可以看到全部。）"
        )
    return lines
