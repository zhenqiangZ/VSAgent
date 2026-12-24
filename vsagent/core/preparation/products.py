"""受体产物文件写入、参数/质量报告与内容寻址（PR-01C）。

只负责文件与结构化报告，不读登记表、不发布、不切换当前对象。
产物文件名和字段与现有消费者保持一致：receptor.pdb、可选 ligand.pdb、
box.txt、receptor.pdbqt、report.json，最后写 params.json 作为提交标记。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core import atomic

from .receptor import KNOWN_LIMITS, Plan
from .types import FormatError, ValueContractError

__all__ = [
    "PARAMS_FILE", "REPORT_FILE", "RECEPTOR_PDB", "RECEPTOR_PDBQT",
    "LIGAND_PDB", "BOX_FILE", "PRODUCT_FILES", "MAX_PRODUCT_NAME_ATTEMPTS",
    "safe_stem", "fingerprint_parts", "read_params", "has_product",
    "format_box", "parse_box", "product_dir", "write_product",
    "quality_report", "prepared_summary", "prepared_metadata",
    "write_receptor_product",
]

PARAMS_FILE = "params.json"
REPORT_FILE = "report.json"
RECEPTOR_PDB = "receptor.pdb"
RECEPTOR_PDBQT = "receptor.pdbqt"
LIGAND_PDB = "ligand.pdb"
BOX_FILE = "box.txt"
PRODUCT_FILES = (
    RECEPTOR_PDB, LIGAND_PDB, BOX_FILE, REPORT_FILE, RECEPTOR_PDBQT, PARAMS_FILE
)
MAX_PRODUCT_NAME_ATTEMPTS = 1000
_UNSAFE_STEM = re.compile(r"[^A-Za-z0-9._-]+")


def safe_stem(text: str, *, fallback: str = "receptor") -> str:
    return _UNSAFE_STEM.sub("_", str(text)).strip("._-") or fallback


def fingerprint_text(text: str, *, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def fingerprint_parts(*parts: object, length: int = 16) -> str:
    payload = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
    return fingerprint_text(payload, length=length)


def read_params(directory: Path | str) -> dict[str, Any] | None:
    try:
        payload = json.loads((Path(directory) / PARAMS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def has_product(directory: Path | str) -> bool:
    root = Path(directory)
    return all(
        (root / name).is_file()
        for name in (PARAMS_FILE, REPORT_FILE, RECEPTOR_PDBQT, RECEPTOR_PDB, BOX_FILE)
    )


def format_box(
    center: Sequence[float], size: Sequence[float]
) -> str:
    if len(center) != 3 or len(size) != 3:
        raise ValueContractError("盒子中心和边长都必须是三个数")
    lines = [f"center_{axis} = {float(center[i]):.3f}" for i, axis in enumerate("xyz")]
    lines += [f"size_{axis} = {float(size[i]):.3f}" for i, axis in enumerate("xyz")]
    return "\n".join(lines) + "\n"


_BOX_LINE = re.compile(
    r"^\s*(center_x|center_y|center_z|size_x|size_y|size_z)\s*=\s*([^\s#]+)\s*$"
)


def parse_box(text: str) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    values: dict[str, float] = {}
    for line in str(text).splitlines():
        match = _BOX_LINE.match(line)
        if not match:
            continue
        try:
            number = float(match.group(2))
        except ValueError as error:
            raise FormatError(f"盒子行不是数字：{line!r}") from error
        if not math.isfinite(number):
            raise FormatError(f"盒子里有 NaN 或无穷大：{line!r}")
        values[match.group(1)] = number
    keys = ("center_x", "center_y", "center_z", "size_x", "size_y", "size_z")
    missing = [key for key in keys if key not in values]
    if missing:
        raise FormatError("盒子缺少字段：" + "、".join(missing))
    center = (values["center_x"], values["center_y"], values["center_z"])
    size = (values["size_x"], values["size_y"], values["size_z"])
    if any(value <= 0 for value in size):
        raise FormatError("盒子边长必须为正数")
    return center, size


def product_dir(
    directory: Path | str,
    stem: str,
    chains: Sequence[str],
    digest: str,
    params: Mapping[str, Any],
) -> tuple[Path, bool]:
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    chain_tag = "+".join(str(chain) or "·" for chain in chains) or "x"
    base = f"{safe_stem(stem)}-{chain_tag}-{digest}"
    for index in range(MAX_PRODUCT_NAME_ATTEMPTS):
        target = root / (base if index == 0 else f"{base}-{index}")
        if not target.exists():
            return target, False
        if read_params(target) == dict(params) and has_product(target):
            return target, True
    raise ValueContractError(
        f"{root} 下有太多同名目录（{base} 系列），无法安全写盘"
    )


def _write_file(path: Path, text: str) -> dict[str, Any]:
    atomic.write_text(path, text, newline="")
    payload = path.read_bytes()
    return {
        "name": path.name,
        "path": str(path),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
    }


def write_product(
    directory: Path | str,
    *,
    receptor_text: str,
    ligand_text: str = "",
    box: tuple[Sequence[float], Sequence[float]],
    pdbqt: str,
    params: Mapping[str, Any],
    report: Mapping[str, Any],
) -> dict[str, Any]:
    """按固定顺序原子写入产物；params.json 最后写入并充当提交标记。"""
    root = Path(directory)
    if not str(receptor_text).strip():
        raise ValueContractError("receptor_text 不能为空")
    if not str(pdbqt).strip():
        raise ValueContractError("pdbqt 不能为空")
    box_text = format_box(box[0], box[1])
    root.mkdir(parents=True, exist_ok=True)
    files: list[dict[str, Any]] = []
    files.append(_write_file(root / RECEPTOR_PDB, receptor_text))
    if ligand_text:
        files.append(_write_file(root / LIGAND_PDB, ligand_text))
    files.append(_write_file(root / BOX_FILE, box_text))
    files.append(_write_file(root / RECEPTOR_PDBQT, pdbqt))
    files.append(
        _write_file(
            root / REPORT_FILE,
            json.dumps(dict(report), ensure_ascii=False, indent=2) + "\n",
        )
    )
    files.append(
        _write_file(
            root / PARAMS_FILE,
            json.dumps(dict(params), ensure_ascii=False, indent=2) + "\n",
        )
    )
    return {
        "ok": True,
        "files": files,
        "counts": {"files": len(files)},
        "issues": [],
        "provenance": {"directory": str(root)},
    }


def quality_report(
    build: Any,
    parameterization: Any | None = None,
    *,
    source: Mapping[str, Any] | None = None,
    params: Mapping[str, Any],
    ligand_written: bool = False,
) -> dict[str, Any]:
    """从 Built/参数化结果生成结构化质量报告，字段与旧 report.json 对齐。"""
    plan: Plan = build.plan
    waters = [group for group in build.hetero_removed if group.resname in ("HOH", "DOD", "WAT")]
    others = [group for group in build.hetero_removed if group.resname not in ("HOH", "DOD", "WAT")]
    source_payload = dict(source or {})
    facts = getattr(build, "source", None)
    source_payload.setdefault("pdb_id", getattr(facts, "pdb_id", ""))
    source_payload.setdefault("title", getattr(facts, "title", ""))
    source_payload.setdefault("method", getattr(facts, "method", ""))
    source_payload.setdefault("resolution", getattr(facts, "resolution", None))
    ligand = None
    if plan.ligand is not None:
        ligand = {
            "label": plan.ligand.label,
            "atoms": plan.ligand.size,
            "written": bool(ligand_written),
        }
    meeko = None
    if parameterization is not None:
        meeko = {
            "version": params.get("meeko"),
            "monomers": parameterization.monomers,
            "pdbqt_atoms": parameterization.atoms,
            "ignored": list(parameterization.ignored),
            "relax": bool(plan.relax),
            "residues_with_added_h": parameterization.residues_with_added_h,
            "residues_with_excess_h": list(parameterization.residues_with_excess_h),
            "excess_bonds": list(parameterization.excess_bonds),
            "chosen_by_fewest_missing_h": list(parameterization.chosen_by_fewest_missing_h),
            "pdbqt_chars": len(parameterization.pdbqt),
        }
    return {
        "kind": "receptor-prep",
        "tool": "prepare_receptor",
        "prepared_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": source_payload,
        "params": dict(params),
        "params_fingerprint": fingerprint_parts(dict(params), length=16),
        "edited": {
            "chains_kept": list(plan.chains),
            "chains_dropped": dict(build.chains_dropped),
            "models_dropped": build.extra_models,
            "altloc_requested": plan.altloc or None,
            "altloc_choices": dict(plan.altloc_choices),
            "altloc_fell_back": list(plan.altloc_fell_back),
            "waters_removed": len(waters),
            "water_atoms_removed": sum(group.size for group in waters),
            "hetero_removed": [
                {"label": group.label, "resname": group.resname, "atoms": group.size}
                for group in others
            ],
            "hetero_kept_names": list(plan.keep_hetero),
            "modified_residue_names": list(plan.modified_names),
            "receptor_atoms": build.receptor_atoms,
            "receptor_residues": build.receptor_residues,
        },
        "ligand": ligand,
        "ligand_note": plan.ligand_note,
        "box": {
            "center": list(plan.box[0]),
            "size": list(plan.box[1]),
            "source": plan.box_source,
            "padding": plan.padding,
        },
        "files": {
            "receptor_pdb": RECEPTOR_PDB,
            "receptor_pdbqt": RECEPTOR_PDBQT,
            "ligand_pdb": LIGAND_PDB if ligand_written else None,
            "box": BOX_FILE,
            "params": PARAMS_FILE,
            "report": REPORT_FILE,
        },
        "meeko": meeko,
        "known_limits": list(KNOWN_LIMITS),
    }


def prepared_summary(
    *,
    chains: Sequence[str],
    receptor_residues: int,
    ligand_label: str = "",
    ligand_written: bool = False,
    ligand_note: str = "",
) -> str:
    parts = [
        "准备后的受体",
        f"链 {'/'.join(str(chain) or '·' for chain in chains)}",
    ]
    if ligand_label:
        parts.append(f"盒子来自 {ligand_label}")
        if ligand_written:
            parts.append(f"配体另存 {LIGAND_PDB}")
    elif ligand_note:
        parts.append(f"不取共晶配体（{ligand_note}）")
    parts.append(f"{receptor_residues} 残基")
    return " · ".join(parts)


def prepared_metadata(
    *,
    source_handle: str,
    params: Mapping[str, Any],
    chains: Sequence[str],
    receptor_residues: int,
    ligand_file: str | None,
    ligand_label: str | None,
    ligand_note: str,
    ligand_written: bool,
    pocket_handle: str = "",
    site: str = "",
    frame: str = "",
    evidence_class: str = "",
) -> dict[str, Any]:
    """供登记层使用的 prepared 受体元数据；不在本模块写登记表。"""
    summary = prepared_summary(
        chains=chains,
        receptor_residues=receptor_residues,
        ligand_label=ligand_label or "",
        ligand_written=ligand_written,
        ligand_note=ligand_note,
    )
    return {
        "stage": "prepared",
        "prepared_from": source_handle,
        "pocket": pocket_handle,
        "site": site,
        "frame": frame,
        "evidence_class": evidence_class,
        "box_file": BOX_FILE,
        "pdbqt_file": RECEPTOR_PDBQT,
        "pdb_file": RECEPTOR_PDB,
        "ligand_file": ligand_file,
        "ligand_label": ligand_label,
        "ligand_note": ligand_note,
        "prep_summary": summary,
        "chains": list(chains),
        "params": dict(params),
    }


def write_receptor_product(
    directory: Path | str,
    *,
    build: Any,
    parameterization: Any,
    source: Mapping[str, Any],
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """将一次结构构建与参数化结果落成可复跑的受体产物目录。"""
    ligand_written = bool(build.ligand_text)
    report = quality_report(
        build,
        parameterization,
        source=source,
        params=params,
        ligand_written=ligand_written,
    )
    return write_product(
        directory,
        receptor_text=build.text,
        ligand_text=build.ligand_text,
        box=build.plan.box,
        pdbqt=parameterization.pdbqt,
        params=params,
        report=report,
    )
