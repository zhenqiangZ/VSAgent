"""标记、去重与筛除（PR-01A）。

三个动作拆成独立函数，互不隐式触发：

    flag_records(records, *, pains=False, brenk=False, windows=None, dedupe="none")
        -> 只加标记（flags），一条不删。
    dedupe_records(records, *, equivalence="canonical")
        -> 只按等价定义分组，标出重复，不删。
    exclude_records(records, *, rules=("pains","brenk","windows","dedupe"), ...)
        -> 显式给规则才删；不给就是只标不删。
    curate_records(records, *, pains=False, brenk=False, windows=None,
                   dedupe="none", exclude=())
        -> 组合入口：先标，再按 exclude 决定去向。

任何一步都不触三维后端；RDKit 只在真正算化学时延迟导入，缺了抛
DependencyError。PAINS 命中**不默认删除**：是否删由调用方显式给 exclude。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .types import (
    DependencyError,
    LigandPolicy,
    LigandRecord,
    ValueContractError,
)

__all__ = [
    "flag_records",
    "dedupe_records",
    "exclude_records",
    "curate_records",
    "properties",
    "dedupe_key",
    "window_hits",
    "filter_catalog",
    "DEDUPE_MODES",
]

DEDUPE_MODES = ("none", "canonical", "inchikey", "scaffold")
INCHIKEY_SKELETON = 14


def _rdkit():
    try:
        from rdkit import Chem, rdBase
        return Chem, rdBase
    except Exception as error:
        raise DependencyError(f"标记/去重需要 RDKit：{type(error).__name__}：{error}") from error


def _rdkit_catalog():
    """FilterCatalog 在 rdkit >= 2023.09 挪进了 rdfiltercatalog，两处都试。"""
    try:
        from rdkit.Chem import rdfiltercatalog as catalog_module
        from rdkit.Chem.rdfiltercatalog import FilterCatalogParams
    except ImportError:
        from rdkit.Chem import FilterCatalog as catalog_module
        from rdkit.Chem.FilterCatalog import FilterCatalogParams
    return catalog_module, FilterCatalogParams


def filter_catalog(kinds: Sequence[str]):
    """把若干 FilterCatalogParams.FilterCatalogs 拼成一个目录。"""
    catalog_module, params_class = _rdkit_catalog()
    params = params_class()
    for kind in kinds:
        params.AddCatalog(getattr(params_class.FilterCatalogs, kind))
    return catalog_module.FilterCatalog(params)


def properties(mol: Any) -> dict[str, float]:
    """理化性质（描述符）。缺 RDKit 时在调用处抛 DependencyError。"""
    try:
        from rdkit.Chem import Descriptors, Lipinski
    except Exception as error:
        raise DependencyError(f"计算性质需要 RDKit：{type(error).__name__}：{error}") from error
    return {
        "mw": float(Descriptors.MolWt(mol)),
        "logp": float(Descriptors.MolLogP(mol)),
        "tpsa": float(Descriptors.TPSA(mol)),
        "hbd": float(Lipinski.NumHDonors(mol)),
        "hba": float(Lipinski.NumHAcceptors(mol)),
        "rotb": float(Lipinski.NumRotatableBonds(mol)),
    }


def dedupe_key(mol: Any, smiles: str, mode: str) -> str:
    """去重键。scaffold 用 InChIKey 前 14 位（骨架段），不是 Murcko 骨架。"""
    Chem, _ = _rdkit()
    if mode == "canonical":
        return Chem.MolToSmiles(mol)
    inchikey = Chem.MolToInchiKey(mol)
    if mode == "scaffold":
        return inchikey[:INCHIKEY_SKELETON] or smiles
    return inchikey or smiles


def window_hits(
    values: Mapping[str, float],
    windows: Mapping[str, tuple[float | None, float | None]],
) -> list[str]:
    """闭区间判据：正好等于上限的保留，超过才算命中。"""
    hits: list[str] = []
    for name, (low, high) in windows.items():
        value = values.get(name)
        if value is None:
            continue
        if low is not None and value < low:
            hits.append(f"{name}<{low:g}")
        elif high is not None and value > high:
            hits.append(f"{name}>{high:g}")
    return hits


# ---------------------------------------------------------------------------
# 标记
# ---------------------------------------------------------------------------
def _with_flags(record: LigandRecord, extra: Sequence[str]) -> LigandRecord:
    if not extra:
        return record
    merged = tuple(record.flags) + tuple(extra)
    return LigandRecord(**{**record.as_dict(), "flags": merged, "output_refs": record.output_refs,
                           "fields_missing": record.fields_missing})


def _mol_of(smiles: str, Chem: Any):
    """SMILES → mol；解析不了返回 None（记录级失败，不抛）。"""
    try:
        return Chem.MolFromSmiles(smiles)
    except Exception:
        return None


def flag_records(
    records: Sequence[LigandRecord],
    *,
    pains: bool = False,
    brenk: bool = False,
    windows: Mapping[str, tuple[float | None, float | None]] | None = None,
    dedupe: str = "none",
) -> tuple[LigandRecord, ...]:
    """给记录加标记，一条不删、不改顺序。

    标记是数据：``PAINS:<名字>`` / ``Brenk:<名字>`` / ``mw>500`` /
    ``重复:<先出现记录的 record_id>``。坏记录原样返回（标记不上）。
    """
    if dedupe not in DEDUPE_MODES:
        raise ValueContractError(f"dedupe 只能是 {', '.join(DEDUPE_MODES)}，收到 {dedupe!r}")
    if not (pains or brenk or windows or dedupe != "none"):
        return tuple(records)

    Chem, rdBase = _rdkit()
    catalogs: list[tuple[str, Any]] = []
    if pains:
        catalogs.append(("PAINS", filter_catalog(["PAINS_A", "PAINS_B", "PAINS_C"])))
    if brenk:
        catalogs.append(("Brenk", filter_catalog(["BRENK"])))

    out: list[LigandRecord] = []
    seen: dict[str, str] = {}
    with rdBase.BlockLogs():
        for record in records:
            if not record.ok:
                out.append(record)
                continue
            mol = _mol_of(record.smiles, Chem)
            if mol is None:
                out.append(record)
                continue
            flags: list[str] = []
            for label, catalog in catalogs:
                for match in catalog.GetMatches(mol):
                    flags.append(f"{label}:{match.GetDescription()}")
            if windows:
                flags.extend(window_hits(properties(mol), windows))
            if dedupe != "none":
                key = dedupe_key(mol, record.smiles, dedupe)
                first = seen.get(key)
                if first is not None:
                    flags.append(f"重复:{first}")
                else:
                    seen[key] = record.record_id or record.source_id
            out.append(_with_flags(record, flags))
    return tuple(out)


# ---------------------------------------------------------------------------
# 去重（分组，不删）
# ---------------------------------------------------------------------------
def dedupe_records(
    records: Sequence[LigandRecord],
    *,
    equivalence: str = "canonical",
) -> tuple[LigandRecord, ...]:
    """按等价定义分组：同组第一条保留，其余加 ``重复:<第一条 record_id>``。

    只标不删。``equivalence="none"`` 原样返回（不建组）。
    """
    if equivalence not in DEDUPE_MODES:
        raise ValueContractError(
            f"equivalence 只能是 {', '.join(DEDUPE_MODES)}，收到 {equivalence!r}"
        )
    if equivalence == "none":
        return tuple(records)
    return flag_records(records, dedupe=equivalence)


# ---------------------------------------------------------------------------
# 筛除（显式给规则才删）
# ---------------------------------------------------------------------------
_RULE_OF_FLAG = {
    "PAINS": "pains",
    "Brenk": "brenk",
    "重复": "dedupe",
}


def _rule_of(flag: str) -> str:
    head = flag.split(":", 1)[0]
    if head in _RULE_OF_FLAG:
        return _RULE_OF_FLAG[head]
    # 性质窗口：mw>500 / logp>5 / tpsa<20 ...
    return "windows"


def exclude_records(
    records: Sequence[LigandRecord],
    *,
    exclude: Sequence[str] = (),
) -> tuple[tuple[LigandRecord, ...], tuple[LigandRecord, ...], dict[str, Any]]:
    """按 ``exclude`` 里列出的规则名，把命中那些规则的记录排除掉。

    返回 ``(保留, 排除, counts)``；排除的记录仍在返回的“排除”里（不消失）。
    ``exclude`` 为空 → 一条不删，excluded=0。
    """
    allowed = {"pains", "brenk", "windows", "dedupe"}
    unknown = [name for name in exclude if name not in allowed]
    if unknown:
        raise ValueContractError(
            f"exclude 里有不认识的规则：{unknown}；可用：{sorted(allowed)}"
        )
    if not exclude:
        return tuple(records), (), {"excluded": 0, "duplicate": 0, "kept": len(records)}

    wanted = set(exclude)
    kept: list[LigandRecord] = []
    removed: list[LigandRecord] = []
    duplicate = 0
    for record in records:
        hit = next((flag for flag in record.flags if _rule_of(flag) in wanted), None)
        if hit is None:
            kept.append(record)
            continue
        removed.append(record)
        if _rule_of(hit) == "dedupe":
            duplicate += 1
    return tuple(kept), tuple(removed), {
        "excluded": len(removed),
        "duplicate": duplicate,
        "kept": len(kept),
    }


def curate_records(
    records: Sequence[LigandRecord],
    *,
    pains: bool = False,
    brenk: bool = False,
    windows: Mapping[str, tuple[float | None, float | None]] | None = None,
    dedupe: str = "none",
    exclude: Sequence[str] = (),
) -> tuple[tuple[LigandRecord, ...], tuple[LigandRecord, ...], dict[str, Any]]:
    """组合入口：先标记，再按 ``exclude`` 决定保留/排除。"""
    flagged = flag_records(
        records, pains=pains, brenk=brenk, windows=windows, dedupe=dedupe
    )
    return exclude_records(flagged, exclude=exclude)


def policy_of(policy: LigandPolicy) -> dict[str, Any]:
    """LigandPolicy → curate_records 的关键字参数（便于调用方一次传）。"""
    return {
        "pains": "pains" in policy.rules,
        "brenk": "brenk" in policy.rules,
        "windows": dict(policy.windows) or None,
        "dedupe": policy.equivalence if "dedupe" in policy.rules else "none",
        "exclude": tuple(policy.exclude),
    }
