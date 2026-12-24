"""受体结构选择、提取与参数化（PR-01C）。

本模块只做结构与计算核心：用 01A 的 read_structure 读入结构，把选链、
共晶配体解析、文本编辑、盒子计算拆成公开函数；不导入 Tool、SessionLedger、
UI、模型、审批或任何登记副作用。文件输出在 products.py，下游适用性校验
在 validation.py。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .io import StructureRead, StructureSource, read_structure
from .types import DependencyError, FormatError, PreparationError, ValueContractError

__all__ = [
    "DEFAULT_PADDING", "MAX_PADDING", "WHOLE", "NONE", "WATER_NAMES",
    "SourceFacts", "ChainFact", "IdentityRecord", "Plan", "Built",
    "ReceptorBuild", "Parameterization", "ReceptorPreparation",
    "ChemRejection", "select_chains", "resolve_ligand", "build_receptor",
    "build", "parameterize", "prepare_receptor", "meeko_version", "source_facts",
]

DEFAULT_PADDING = 4.0
MAX_PADDING = 20.0
WHOLE = "whole"
NONE = "none"
WATER_NAMES = ("HOH", "DOD", "WAT")
BIG_BOX_EDGE = 30.0
BIG_LIGAND_ATOMS = 100

KNOWN_LIMITS = (
    "不生成 3D 坐标、不指派质子化态：它做的是按残基的模板匹配，输入里缺的原子不会凭空补出来",
    "补的氢没做力场优化，键长不是平衡值——不影响对接打分（打分用格点），影响能量分析",
    "重原子要逐个对上模板，少一个或多一个都算匹配失败（这正是严格模式会失败的原因）",
    "不支持 charmm-gui 那种加帽残基",
    "这里只出刚性受体，柔性残基（flexres）没有做",
)


class ChemRejection(PreparationError):
    """Meeko 拒绝了这份输入，而这是可操作的。"""

    reason = "chem_rejection"

    def __init__(self, error: str, recommendations: str = "") -> None:
        super().__init__(error)
        self.error = error
        self.recommendations = recommendations


@dataclass(frozen=True)
class SourceFacts:
    pdb_id: str = ""
    title: str = ""
    method: str = ""
    resolution: float | None = None


@dataclass(frozen=True)
class ChainFact:
    chain_id: str
    observed_residues: int
    first_residue: int | None = None
    last_residue: int | None = None


@dataclass(frozen=True)
class IdentityRecord:
    """操作前后原子身份映射；source_line_index 是原始 PDB 行号索引。"""

    source_line_index: int
    source_atom_index: int
    chain: str
    number: str
    icode: str
    resname: str
    name: str
    status: str
    output_index: int | None = None
    output_role: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_line_index": self.source_line_index,
            "source_atom_index": self.source_atom_index,
            "chain": self.chain,
            "number": self.number,
            "icode": self.icode,
            "resname": self.resname,
            "name": self.name,
            "status": self.status,
            "output_index": self.output_index,
            "output_role": self.output_role,
        }


@dataclass
class Plan:
    chains: tuple[str, ...]
    keep_hetero: tuple[str, ...]
    modified_names: tuple[str, ...]
    ligand: Any
    ligand_note: str
    box: tuple[tuple[float, float, float], tuple[float, float, float]]
    box_source: str
    padding: float
    altloc: str
    altloc_choices: dict[str, str]
    altloc_fell_back: tuple[str, ...]
    relax: bool

    def params(self, *, source_fingerprint: str, meeko_version: str) -> dict[str, Any]:
        return {
            "source_fingerprint": source_fingerprint,
            "chains": list(self.chains),
            "keep_hetero": list(self.keep_hetero),
            "ligand": self.ligand.label if self.ligand else None,
            "box_center": list(self.box[0]),
            "box_size": list(self.box[1]),
            "box_source": self.box_source,
            "padding": self.padding,
            "altloc": self.altloc,
            "altloc_choices": self.altloc_choices,
            "relax": self.relax,
            "meeko": meeko_version,
        }


@dataclass
class Built:
    plan: Plan
    doc: Any
    ligand_text: str
    chains_dropped: dict[str, int]
    hetero_removed: tuple[Any, ...]
    extra_models: int
    setup_warnings: tuple[str, ...] = ()
    identity_map: tuple[IdentityRecord, ...] = ()
    source: SourceFacts = field(default_factory=SourceFacts)
    structure: StructureRead | None = None

    @property
    def text(self) -> str:
        return self.doc.text

    @property
    def receptor_atoms(self) -> int:
        return len(self.doc.atoms)

    @property
    def receptor_residues(self) -> int:
        return len({
            (atom.chain, atom.number, atom.icode, atom.resname)
            for atom in self.doc.atoms
        })

    @property
    def ligand_atoms(self) -> int:
        return sum(
            1 for line in self.ligand_text.splitlines()
            if line.startswith(("ATOM", "HETATM"))
        )

    @property
    def ligand_id(self) -> str:
        return self.plan.ligand.label if self.plan.ligand else ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "chains": list(self.plan.chains),
            "keep_hetero": list(self.plan.keep_hetero),
            "ligand": self.ligand_id,
            "ligand_note": self.plan.ligand_note,
            "box": {
                "center": list(self.plan.box[0]),
                "size": list(self.plan.box[1]),
                "source": self.plan.box_source,
            },
            "receptor_atoms": self.receptor_atoms,
            "receptor_residues": self.receptor_residues,
            "ligand_atoms": self.ligand_atoms,
            "identity": [item.as_dict() for item in self.identity_map],
        }


ReceptorBuild = Built


@dataclass(frozen=True)
class Parameterization:
    pdbqt: str
    atoms: int
    monomers: int
    ignored: tuple[str, ...]
    residues_with_added_h: int
    residues_with_excess_h: tuple[str, ...]
    excess_bonds: tuple[str, ...]
    chosen_by_fewest_missing_h: tuple[str, ...]


@dataclass(frozen=True)
class ReceptorPreparation:
    build: Built
    parameterization: Parameterization

    @property
    def pdbqt(self) -> str:
        return self.parameterization.pdbqt

    def as_dict(self) -> dict[str, Any]:
        return {
            "build": self.build.as_dict(),
            "pdbqt_atoms": self.parameterization.atoms,
            "pdbqt_chars": len(self.parameterization.pdbqt),
            "monomers": self.parameterization.monomers,
        }


# ---------------------------------------------------------------------------
# 参数与结构读取
# ---------------------------------------------------------------------------
def _tokens(raw: str | Sequence[str]) -> list[str]:
    if isinstance(raw, str):
        return [item for item in raw.replace(",", " ").split() if item]
    return [str(item) for item in raw if str(item).strip()]


def _chain_token(token: str) -> str:
    return " " if token in {"_", "·", "-"} else token


def _display_chain(chain: str) -> str:
    return chain or "·"


def _vector(raw: Any, *, label: str) -> tuple[float, float, float]:
    if isinstance(raw, str):
        items = _tokens(raw)
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        items = [item for item in raw]
    elif raw is None:
        items = []
    else:
        raise ValueContractError(f"{label} 需要三个数（x, y, z），收到的是 {raw!r}")
    if len(items) != 3:
        raise ValueContractError(f"{label} 需要三个数（x, y, z），收到的是 {raw!r}")
    try:
        values = tuple(float(item) for item in items)
    except (TypeError, ValueError):
        raise ValueContractError(f"{label} 里的分量不是数字：{raw!r}") from None
    if not all(math.isfinite(value) for value in values):
        raise ValueContractError(f"{label} 里有 NaN 或无穷大：{raw!r}")
    return (values[0], values[1], values[2])


def _pdbtext():
    from vsagent.core.agent.domain import pdbtext

    return pdbtext


def _docking_setup():
    from vsagent.core.agent.domain import docking_setup

    return docking_setup


def _source_facts(text: str) -> SourceFacts:
    pdb_id = ""
    title_parts: list[str] = []
    method_parts: list[str] = []
    resolution: float | None = None
    for line in text.splitlines():
        record = line[:6]
        if record == "HEADER":
            pdb_id = line[62:66].strip().upper()
        elif record == "TITLE ":
            title_parts.append(line[10:80].strip())
        elif record == "EXPDTA":
            method_parts.append(line[10:80].strip())
        elif record == "REMARK" and line.startswith("REMARK   2 RESOLUTION."):
            if resolution is None:
                match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*ANGSTROM", line, re.I)
                if match:
                    try:
                        resolution = float(match.group(1))
                    except ValueError:
                        pass
    title = " ".join(part for part in title_parts if part).strip()
    if len(title) >= 2 and title[0] == "'" and title[-1] == "'":
        title = title[1:-1].strip()
    return SourceFacts(
        pdb_id=pdb_id,
        title=title,
        method=" ".join(part for part in method_parts if part).strip(),
        resolution=resolution,
    )


def source_facts(text: str) -> SourceFacts:
    return _source_facts(str(text))


def _chain_facts(structure: StructureRead) -> tuple[ChainFact, ...]:
    buckets: dict[str, list[Any]] = {}
    for atom in structure.records:
        entity = str(getattr(atom, "entity_type", "") or "").lower()
        hetero = bool(getattr(atom, "hetero", False))
        if hetero and entity != "polymer":
            continue
        chain = str(getattr(atom, "chain", "") or "")
        buckets.setdefault(chain, []).append(atom)
    facts: list[ChainFact] = []
    for chain, atoms in buckets.items():
        keys = {(str(a.number), str(a.icode)) for a in atoms}
        numbers: list[int] = []
        for atom in atoms:
            try:
                numbers.append(int(atom.number))
            except (TypeError, ValueError):
                continue
        facts.append(
            ChainFact(
                chain_id=chain,
                observed_residues=len(keys),
                first_residue=min(numbers) if numbers else None,
                last_residue=max(numbers) if numbers else None,
            )
        )
    return tuple(facts)


def _chain_summary(facts: Sequence[ChainFact]) -> str:
    parts = []
    for chain in facts:
        span = ""
        if chain.first_residue is not None and chain.last_residue is not None:
            span = f"，残基 {chain.first_residue}–{chain.last_residue}"
        parts.append(f"{_display_chain(chain.chain_id)}（{chain.observed_residues} 残基{span}）")
    return "；".join(parts)


def _load_source_text(
    source: StructureRead | StructureSource | Path | str,
) -> tuple[str, StructureRead]:
    if isinstance(source, StructureRead):
        read = source
        path_value = read.provenance.get("source_path")
        if not path_value:
            raise ValueContractError(
                "build_receptor 需要原始坐标文本或文件；仅有 StructureRead 时无法保留原 PDB 行"
            )
        text = Path(str(path_value)).read_text(encoding="utf-8")
    else:
        read = read_structure(source)
        fmt = str(read.provenance.get("format") or "pdb").lower()
        if fmt not in {"pdb", "ent"}:
            raise ValueContractError(
                f"受体结构编辑目前只支持 PDB 文本，收到 {fmt!r}；"
                "mmCIF 请先用 P.io.read_structure 读取，或转换后提供 PDB 文本"
            )
        path_value = read.provenance.get("source_path")
        if path_value:
            try:
                text = Path(str(path_value)).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as error:
                raise FormatError(f"读取结构文本失败：{type(error).__name__}：{error}") from error
        elif isinstance(source, StructureSource) and source.text is not None:
            text = source.text
        else:
            text = str(source)
    if not text.strip():
        raise FormatError("受体坐标文本为空")
    return text, read


# ---------------------------------------------------------------------------
# 公开选择与提取
# ---------------------------------------------------------------------------
def select_chains(
    structure: StructureRead | StructureSource | Path | str,
    requested: Sequence[str] | str = (),
    raw: str = "",
) -> tuple[str, ...]:
    """单独选链；不运行参数化、不写盘。"""
    read = structure if isinstance(structure, StructureRead) else read_structure(structure)
    facts = _chain_facts(read)
    available = [chain.chain_id for chain in facts]
    if not available:
        raise FormatError("这套结构里没有聚合物链（只有杂原子），准备不出受体")
    if isinstance(requested, str):
        if not raw:
            raw = requested
        req: tuple[str, ...] = ()
    else:
        req = tuple(str(item) for item in requested)
    if raw.strip().lower() == "all" or any(item.strip().lower() == "all" for item in req):
        return tuple(available)
    if not req:
        if len(available) == 1:
            return (available[0],)
        raise ValueContractError(
            f"这套结构有 {len(available)} 条聚合物链，用哪条链必须显式指定。"
            f"各条链：{_chain_summary(facts)}。"
            "chain 里给链名（多条用逗号分隔，全要写 chain=all）"
        )
    wanted = tuple(_chain_token(str(token)) for token in req)
    unknown = [chain for chain in wanted if chain not in available]
    if unknown:
        listed = "、".join(_display_chain(chain) for chain in available)
        raise ValueContractError(
            f"这套结构里没有链 {'、'.join(_display_chain(chain) for chain in unknown)}；"
            f"可用的聚合物链是 {listed}（空白链写 _）"
        )
    return tuple(dict.fromkeys(wanted))


def _ligand_selector(group: Any) -> str:
    key = group.key
    chain = key.chain or "_"
    base = f"{group.resname}:{chain}:{key.number}"
    return f"{base}:{key.icode}" if key.icode else base


def _selector_list(groups: Sequence[Any]) -> str:
    listed = "、".join(_ligand_selector(group) for group in groups[:8])
    if len(groups) > 8:
        listed += f" 等 {len(groups)} 组"
    return listed


def resolve_ligand(groups: Sequence[Any], raw: str = "") -> tuple[Any | None, str]:
    """决定用哪一组非水杂原子残基作共晶配体；歧义一律拒绝。"""
    spec = str(raw or "").strip()
    if spec.lower() == NONE:
        return None, "按参数要求不取共晶配体"
    if spec:
        parts = [part.strip() for part in spec.split(":")]
        if len(parts) > 4 or not parts[0]:
            raise ValueContractError(
                "ligand 选择器写成 残基名、残基名:链、残基名:链:序号，"
                "或 残基名:链:序号:插入码，例如 IYJ:A:2003"
            )
        resname = parts[0]
        chain = parts[1] if len(parts) >= 2 else ""
        number = parts[2] if len(parts) >= 3 else ""
        icode = parts[3] if len(parts) >= 4 else ""
        if icode and not number:
            raise ValueContractError(
                "ligand 选择器里给了插入码却没有序号；写成 残基名:链:序号:插入码，例如 IYJ:A:2003:B"
            )
        by_name = [group for group in groups if group.resname == resname]
        candidates = by_name
        if chain:
            wanted = _chain_token(chain)
            candidates = [group for group in candidates if group.key.chain == wanted]
        if number:
            candidates = [group for group in candidates if group.key.number == number]
        if icode:
            candidates = [group for group in candidates if group.key.icode == icode]
        if not candidates:
            if not by_name:
                listed = "、".join(group.label for group in groups[:8]) or "（一组都没有）"
                raise ValueContractError(
                    f"没找到残基名是 {resname!r} 的非水杂原子残基；这套结构里有的是 {listed}"
                )
            raise ValueContractError(
                f"没找到 {spec!r} 对应的杂原子残基；同名的残基有 {_selector_list(by_name)}。"
                "序号与插入码按 PDB 原样比较"
            )
        if len(candidates) > 1:
            first = _ligand_selector(candidates[0])
            raise ValueContractError(
                f"{resname!r} 对应不止一组（{_selector_list(candidates)}），请补序号，例如 ligand={first}"
            )
        return candidates[0], ""
    if not groups:
        return None, "这套结构里没有非水的杂原子残基"
    if len(groups) == 1:
        return groups[0], f"自动取上唯一的那一组（{groups[0].label}）"
    listed = "、".join(f"{group.label}（{group.size} 原子）" for group in groups[:8])
    raise ValueContractError(
        f"这套结构里有 {len(groups)} 组非水杂原子残基，没法自动认定哪个是配体：{listed}。"
        f"请用 ligand 指定残基名（例如 ligand={groups[0].resname}）；"
        f"要盲对接就用 ligand={WHOLE}；确实不需要配体就写 ligand={NONE}"
    )


def _modified_residue_names(text: str) -> tuple[str, ...]:
    names: list[str] = []
    for line in text.splitlines():
        if line[:6] != "MODRES":
            continue
        name = line[12:15].strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _identity_map(
    original_atoms: Sequence[Any],
    kept_atoms: Sequence[Any],
    ligand_atoms: Sequence[Any],
    removed_groups: Sequence[Any],
    chain_removed: set[int],
    altloc_removed: set[int],
) -> tuple[IdentityRecord, ...]:
    kept_positions = {atom.index: position for position, atom in enumerate(kept_atoms)}
    ligand_positions = {atom.index: position for position, atom in enumerate(ligand_atoms)}
    ligand_indices = set(ligand_positions)
    removed_by_index: dict[int, str] = {}
    for group in removed_groups:
        status = "water_removed" if group.resname in WATER_NAMES else "hetero_removed"
        for atom in group.atoms:
            removed_by_index[atom.index] = status
    records: list[IdentityRecord] = []
    for position, atom in enumerate(original_atoms):
        if atom.index in kept_positions:
            status, output_index, role = "kept", kept_positions[atom.index], "receptor"
        elif atom.index in ligand_indices:
            status, output_index, role = "ligand", ligand_positions[atom.index], "ligand"
        elif atom.index in removed_by_index:
            status, output_index, role = removed_by_index[atom.index], None, ""
        elif atom.index in altloc_removed:
            status, output_index, role = "altloc_removed", None, ""
        elif atom.index in chain_removed:
            status, output_index, role = "chain_removed", None, ""
        else:
            status, output_index, role = "removed", None, ""
        records.append(
            IdentityRecord(
                source_line_index=atom.index,
                source_atom_index=position,
                chain=atom.chain,
                number=atom.number,
                icode=atom.icode,
                resname=atom.resname,
                name=atom.name,
                status=status,
                output_index=output_index,
                output_role=role,
            )
        )
    return tuple(records)


def build_receptor(
    source: StructureRead | StructureSource | Path | str,
    *,
    chain: str | Sequence[str] = "",
    ligand: str = "",
    keep_hetero: str | Sequence[str] = "",
    box_center: str | Sequence[float] | None = None,
    box_size: str | Sequence[float] | None = None,
    pocket_box: tuple[Sequence[float], Sequence[float]] | None = None,
    pocket_label: str = "",
    pocket_residues: Sequence[Mapping[str, Any]] = (),
    padding: float = DEFAULT_PADDING,
    altloc: str = "",
    relax: bool = False,
    method: str | None = None,
) -> Built:
    """按已有受体准备规则做纯结构编辑；不调 Meeko、不写盘、不登记。"""
    if method not in (None, "", "meeko"):
        raise ValueContractError(
            f"不支持的受体参数化方法 {method!r}；当前仅支持 meeko（或留空）"
        )
    if isinstance(padding, bool) or not isinstance(padding, (int, float)):
        raise ValueContractError("padding 应当是数字")
    padding = float(padding)
    if padding < 0 or padding > MAX_PADDING:
        raise ValueContractError(
            f"padding 要在 0 到 {MAX_PADDING:g} 之间，收到 {padding:g}"
        )
    altloc = str(altloc or "")
    if len(altloc) > 1:
        raise ValueContractError(f"altloc 只能是单个字符（例如 A），收到的是 {altloc!r}")

    text, structure = _load_source_text(source)
    pdbtext = _pdbtext()
    try:
        original_doc = pdbtext.parse(text)
    except pdbtext.PdbEditError as error:
        raise FormatError(
            f"{error}。这份坐标文件按标准 PDB 列位读不出来："
            "先用 load_structure(source=pdb) 重新取一份，"
            "或把本地文件规整成标准列位再 load_structure(source=file)"
        ) from None
    if not _chain_facts(structure) and original_doc.atoms:
        raise FormatError(
            "这份文件里有坐标行，但按标准 PDB 列位读不出一条聚合物链；"
            "请检查坐标列位与链记录"
        )

    if isinstance(chain, str):
        chain_raw = chain
        requested = _tokens(chain)
    else:
        requested = tuple(str(item) for item in chain)
        chain_raw = ""
    chains = select_chains(structure, requested=requested, raw=chain_raw)
    doc = original_doc
    doc, chains_dropped = pdbtext.keep_chains(doc, chains)
    chain_removed = {
        atom.index for atom in original_doc.atoms if atom.chain not in set(chains)
    }

    pocket_box_values: tuple[tuple[float, float, float], tuple[float, float, float]] | None = None
    if pocket_box is not None:
        pocket_box_values = (
            _vector(pocket_box[0], label="pocket box center"),
            _vector(pocket_box[1], label="pocket box size"),
        )
        if any(value <= 0 for value in pocket_box_values[1]):
            raise ValueContractError("pocket box size 必须为正数")

    setup_issues = _docking_setup().validate_prepare(
        doc.text,
        chains_kept=chains,
        pocket_residues=pocket_residues,
        box=pocket_box_values,
    )
    denied = [item.message for item in setup_issues if item.severity == "deny"]
    if denied:
        raise ValueContractError("；".join(denied))
    setup_warnings = tuple(item.message for item in setup_issues if item.severity != "deny")

    altloc_keys = pdbtext.altloc_residues(doc)
    if altloc_keys and not altloc:
        listed = "、".join(str(key) for key in altloc_keys[:12])
        raise ValueContractError(
            f"这套结构里有 {len(altloc_keys)} 个残基带交替构象：{listed}。"
            "同一条链上它们采了两个位置，取哪个是化学决定，本工具不替你做——"
            '给 altloc 指定一个构象（绝大多数情况是 altloc="A"）'
        )
    altloc_removed: set[int] = set()
    altloc_choices: dict[str, str] = {}
    altloc_fell_back: tuple[str, ...] = ()
    if altloc_keys:
        before_indices = {atom.index for atom in doc.atoms}
        doc, chosen, fell_back = pdbtext.select_altloc(doc, altloc)
        altloc_removed = before_indices - {atom.index for atom in doc.atoms}
        altloc_choices = {str(key): value for key, value in chosen.items()}
        altloc_fell_back = tuple(str(key) for key in fell_back)

    modified_names = _modified_residue_names(text)
    keep_tokens = _tokens(keep_hetero)
    keep_names = tuple(dict.fromkeys([*modified_names, *keep_tokens]))
    groups = pdbtext.hetero_groups(doc, exclude_names=modified_names)
    ligand_omitted = pocket_box_values is not None and not str(ligand or "").strip()
    ligand_raw = str(ligand or "")
    if ligand_omitted:
        ligand_raw = NONE
    if ligand_raw.strip().lower() == WHOLE:
        ligand_group, ligand_note = None, "按参数用整份受体算盒子（盲对接）"
    else:
        ligand_group, ligand_note = resolve_ligand(groups, ligand_raw)
        if ligand_omitted:
            ligand_note = (
                "给了口袋且没有指定 ligand，所以没有抽出共晶配体；"
                "affinity 需要 ligand.pdb，请用 ligand=残基名:链:序号 重新准备"
            )
    ligand_text = ""
    ligand_atoms: tuple[Any, ...] = ()
    if ligand_group is not None:
        ligand_atoms = tuple(ligand_group.atoms)
        doc, ligand_text = pdbtext.take_group(doc, ligand_group)
    doc, removed_groups = pdbtext.strip_hetero(doc, keep_names=keep_names)
    if not doc.atoms:
        raise FormatError(
            "按这些参数删完之后受体一个原子都不剩了（选中的链里没有 ATOM 记录？）。"
            f"这份结构的链清单：{_chain_summary(_chain_facts(structure))}"
        )

    if pocket_box_values is not None:
        box = pocket_box_values
        source_box = f"口袋 {pocket_label}" if pocket_label else "口袋"
    elif str(box_center or "").strip() or str(box_size or "").strip():
        if not (str(box_center or "").strip() and str(box_size or "").strip()):
            raise ValueContractError("盒子要成对给：box_center 与 box_size 必须同时给")
        center = _vector(box_center, label="box_center")
        size = _vector(box_size, label="box_size")
        if any(value <= 0 for value in size):
            raise ValueContractError("box_size 每一维都必须大于 0")
        box = (center, size)
        source_box = "显式给出"
    elif ligand_group is not None:
        box = pdbtext.calc_box(ligand_group.coords, padding)
        source_box = f"共晶配体 {ligand_group.label}"
    elif ligand_raw.strip().lower() == WHOLE:
        box = pdbtext.calc_box([atom.coord for atom in doc.atoms], padding)
        source_box = "整份受体（盲对接）"
    else:
        raise ValueContractError(
            f"没有盒子可用：{ligand_note or '没找到可用的共晶配体'}。"
            "给 box_center 与 box_size 显式指定，或者用 ligand=whole 让整份受体算"
            "（盲对接，搜索空间会很大）"
        )

    identity = _identity_map(
        original_doc.atoms,
        doc.atoms,
        ligand_atoms,
        removed_groups,
        chain_removed,
        altloc_removed,
    )
    plan = Plan(
        chains=chains,
        keep_hetero=keep_names,
        modified_names=modified_names,
        ligand=ligand_group,
        ligand_note=ligand_note,
        box=box,
        box_source=source_box,
        padding=padding,
        altloc=altloc,
        altloc_choices=altloc_choices,
        altloc_fell_back=altloc_fell_back,
        relax=bool(relax),
    )
    return Built(
        plan=plan,
        doc=doc,
        ligand_text=ligand_text,
        chains_dropped=chains_dropped,
        hetero_removed=tuple(removed_groups),
        extra_models=original_doc.extra_models,
        setup_warnings=setup_warnings,
        identity_map=identity,
        source=_source_facts(text),
        structure=structure,
    )


build = build_receptor


# ---------------------------------------------------------------------------
# Meeko 参数化
# ---------------------------------------------------------------------------
def _meeko():
    try:
        import meeko
    except Exception as error:
        raise DependencyError(
            f"参数化受体需要 meeko：{type(error).__name__}：{error}",
            reason="dependency_missing",
            missing="meeko",
        ) from error
    return meeko


def meeko_version() -> str:
    try:
        return str(getattr(_meeko(), "__version__", "unknown"))
    except DependencyError:
        return "unknown"


_TEMPLATES: Any = None


def _templates():
    global _TEMPLATES
    if _TEMPLATES is None:
        _TEMPLATES = _meeko().ResidueChemTemplates.create_from_defaults()
    return _TEMPLATES


def parameterize(receptor_text: str, *, relax: bool = False) -> Parameterization:
    """把受体坐标交给 Meeko：模板匹配 → 参数化 → 刚性 PDBQT。"""
    meeko = _meeko()
    config = meeko.MoleculePreparation.from_config({})
    try:
        polymer = meeko.Polymer.from_pdb_string(
            receptor_text,
            _templates(),
            config,
            allow_bad_res=relax,
        )
    except meeko.PolymerCreationError as exc:
        raise ChemRejection(
            str(getattr(exc, "error", exc)),
            str(getattr(exc, "recommendations", "")),
        ) from None
    rigid, flexible = meeko.PDBQTWriterLegacy.write_from_polymer(polymer)
    if flexible:
        raise ValueContractError(
            "Meeko 给出了柔性残基的 PDBQT，而本接口只做刚性受体"
        )
    log = polymer.log
    anomalies = log.get("matched_with_H_anomaly", {})
    return Parameterization(
        pdbqt=rigid,
        atoms=sum(1 for line in rigid.splitlines() if line.startswith("ATOM")),
        monomers=len(polymer.get_valid_monomers()),
        ignored=tuple(str(key) for key in polymer.get_ignored_monomers()),
        residues_with_added_h=sum(
            1 for info in anomalies.values() if info[1].get("H_miss", 0) > 0
        ),
        residues_with_excess_h=tuple(
            key for key, info in anomalies.items() if info[1].get("H_excess", 0) > 0
        ),
        excess_bonds=tuple(str(key) for key in log.get("matched_with_excess_bond", ())),
        chosen_by_fewest_missing_h=tuple(
            str(key) for key in log.get("chosen_by_fewest_missing_H", ())
        ),
    )


def prepare_receptor(
    source: StructureRead | StructureSource | Path | str,
    *,
    parameterizer: Callable[[str, bool], Parameterization] | None = None,
    **build_options: Any,
) -> ReceptorPreparation:
    """标准组合：结构构建后调用参数化；不写盘、不登记。"""
    built = build_receptor(source, **build_options)
    runner = parameterizer or (lambda text, relax: parameterize(text, relax=relax))
    result = runner(built.text, bool(built.plan.relax))
    return ReceptorPreparation(build=built, parameterization=result)
