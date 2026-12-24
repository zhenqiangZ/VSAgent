"""受体产物验证与下游适用性（PR-01C）。

只读目录，不写登记表、不改产物、不调用 Meeko。不同消费者按自己真正读取的
文件定义适用性：docking 需要 PDB/PDBQT/box，affinity 需要 PDB/box，
redock 需要 PDB/ligand，finetune 需要 PDB。旧格式合法产物缺 manifest 或
report 时按兼容路径读取，存在时做一致性校验。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .conversion import pdbqt_problem
from .products import (
    BOX_FILE,
    LIGAND_PDB,
    PARAMS_FILE,
    RECEPTOR_PDB,
    RECEPTOR_PDBQT,
    REPORT_FILE,
    parse_box,
)
from .types import PreparationError

__all__ = [
    "ValidationIssue", "DownstreamFit", "ValidationResult",
    "validate_receptor_product", "validate_product", "validate_receptor",
    "downstream_fit",
]


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    code: str
    message: str
    severity: str = "deny"
    path: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "path": self.path,
        }


@dataclass(frozen=True, slots=True)
class DownstreamFit:
    name: str
    ok: bool
    requirements: tuple[str, ...]
    missing: tuple[str, ...] = ()
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "requirements": list(self.requirements),
            "missing": list(self.missing),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ValidationResult:
    ok: bool
    directory: str
    issues: tuple[ValidationIssue, ...] = ()
    applicable: Mapping[str, DownstreamFit] = field(default_factory=dict)
    files: tuple[dict[str, Any], ...] = ()
    counts: Mapping[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(
            issue.message for issue in self.issues if issue.severity == "deny"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "directory": self.directory,
            "issues": [issue.as_dict() for issue in self.issues],
            "applicable": {
                name: fit.as_dict() for name, fit in self.applicable.items()
            },
            "files": list(self.files),
            "counts": dict(self.counts),
            "provenance": dict(self.provenance),
            "metadata": dict(self.metadata),
            "missing": list(self.missing),
        }


def _read_json(path: Path) -> tuple[Any, str]:
    if not path.is_file():
        return None, ""
    try:
        return json.loads(path.read_text(encoding="utf-8")), ""
    except (OSError, ValueError) as error:
        return None, f"{path.name} 无法读取（{type(error).__name__}）"


def _single_name(value: Any, default: str) -> str:
    text = str(value or "").strip()
    if not text:
        return default
    name = Path(text).name
    if name != text or text in (".", "..") or "/" in text or "\\" in text:
        return default
    return text


def _pdb_problem(path: Path) -> str:
    if not path.is_file():
        return f"缺少受体结构文件 {path.name}"
    try:
        from vsagent.core.agent.domain import pdbtext
        doc = pdbtext.parse(path.read_text(encoding="utf-8"))
    except Exception as error:
        return f"{path.name} 读不出标准 PDB：{type(error).__name__}：{error}"
    if not doc.atoms:
        return f"{path.name} 里没有 ATOM/HETATM 记录"
    return ""


def _atoms_in_text(path: Path) -> int:
    if not path.is_file():
        return 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return sum(1 for line in text.splitlines() if line.startswith(("ATOM", "HETATM")))


def _files_list(root: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not root.is_dir():
        return out
    for path in sorted(root.iterdir()):
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        out.append({"name": path.name, "path": str(path), "size": size})
    return out


_DOWNSTREAM_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "docking": ("pdb", "pdbqt", "box"),
    "affinity": ("pdb", "box"),
    "redock": ("pdb", "ligand"),
    "finetune": ("pdb",),
    "analysis": ("pdb", "box"),
}


def validate_receptor_product(
    directory: Path | str,
    *,
    downstream: str | None = None,
    expected_frame: str = "",
    expected_source_fingerprint: str = "",
    source_handle: str = "",
    require_ligand: bool = False,
) -> ValidationResult:
    """只读验证一个已制备受体目录，返回问题清单与各下游适用性。"""
    if downstream is not None and downstream not in _DOWNSTREAM_REQUIREMENTS:
        raise ValueError(
            f"不支持的下游适用性检查 {downstream!r}；可用：{', '.join(_DOWNSTREAM_REQUIREMENTS)}"
        )
    root = Path(directory)
    issues: list[ValidationIssue] = []
    files = _files_list(root)
    if not root.is_dir():
        issues.append(ValidationIssue(
            "directory_missing", f"产物目录不存在：{root}", path=str(root)
        ))
        applicable = {}
        if downstream:
            applicable[downstream] = DownstreamFit(
                downstream, False, _DOWNSTREAM_REQUIREMENTS[downstream],
                ("产物目录不存在",), "产物目录不存在",
            )
        return ValidationResult(
            ok=False,
            directory=str(root),
            issues=tuple(issues),
            applicable=applicable,
            files=(),
            counts={"files": 0},
            provenance={"directory": str(root)},
        )

    available = {item["name"] for item in files}
    manifest: dict[str, Any] = {}
    report: dict[str, Any] = {}
    params: dict[str, Any] = {}
    if "manifest.json" in available:
        payload, error = _read_json(root / "manifest.json")
        if error:
            issues.append(ValidationIssue("manifest_invalid", error, path="manifest.json"))
        elif not isinstance(payload, dict):
            issues.append(ValidationIssue("manifest_invalid", "manifest.json 不是对象", path="manifest.json"))
        else:
            manifest = payload
            if manifest.get("kind") not in (None, "", "receptor"):
                issues.append(ValidationIssue(
                    "manifest_kind", f"manifest.json 的 kind 不是 receptor：{manifest.get('kind')!r}",
                    path="manifest.json",
                ))
            if manifest.get("stage") not in (None, "", "prepared"):
                issues.append(ValidationIssue(
                    "manifest_stage",
                    f"manifest.json 的 stage 不是 prepared：{manifest.get('stage')!r}",
                    path="manifest.json",
                ))

    if PARAMS_FILE in available:
        payload, error = _read_json(root / PARAMS_FILE)
        if error:
            issues.append(ValidationIssue("params_invalid", error, path=PARAMS_FILE))
        elif not isinstance(payload, dict):
            issues.append(ValidationIssue("params_invalid", "params.json 不是对象", path=PARAMS_FILE))
        else:
            params = payload
    else:
        issues.append(ValidationIssue(
            "params_missing", "缺少 params.json（旧格式兼容读取）", severity="warn", path=PARAMS_FILE
        ))

    if REPORT_FILE in available:
        payload, error = _read_json(root / REPORT_FILE)
        if error:
            issues.append(ValidationIssue("report_invalid", error, path=REPORT_FILE))
        elif not isinstance(payload, dict):
            issues.append(ValidationIssue("report_invalid", "report.json 不是对象", path=REPORT_FILE))
        else:
            report = payload
            if report.get("kind") not in (None, "", "receptor-prep"):
                issues.append(ValidationIssue(
                    "report_kind", f"report.json 的 kind 不是 receptor-prep：{report.get('kind')!r}",
                    path=REPORT_FILE,
                ))
    else:
        issues.append(ValidationIssue(
            "report_missing", "缺少 report.json（旧格式兼容读取）", severity="warn", path=REPORT_FILE
        ))

    def _pick(key: str, default: str) -> str:
        raw = manifest.get(key) if manifest else None
        if raw is None and isinstance(report.get("files"), dict):
            raw = report["files"].get(key)
        return _single_name(raw, default)

    pdb_name = _pick("pdb_file", RECEPTOR_PDB)
    pdbqt_name = _pick("pdbqt_file", RECEPTOR_PDBQT)
    box_name = _pick("box_file", BOX_FILE)
    if manifest.get("ligand_file") is not None:
        ligand_name = _single_name(manifest.get("ligand_file"), "")
    elif isinstance(report.get("files"), dict) and report["files"].get("ligand_pdb"):
        ligand_name = _single_name(report["files"].get("ligand_pdb"), LIGAND_PDB)
    else:
        ligand_name = LIGAND_PDB if LIGAND_PDB in available else ""

    problems: dict[str, str] = {}
    pdb_problem = _pdb_problem(root / pdb_name)
    if pdb_problem:
        problems["pdb"] = pdb_problem
        issues.append(ValidationIssue("pdb_invalid", pdb_problem, path=pdb_name))
    if pdbqt_name not in available:
        problems["pdbqt"] = f"缺少受体 PDBQT 文件 {pdbqt_name}"
        issues.append(ValidationIssue("pdbqt_missing", problems["pdbqt"], path=pdbqt_name))
    else:
        try:
            pdbqt_text = (root / pdbqt_name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            problems["pdbqt"] = f"{pdbqt_name} 读不出来：{type(error).__name__}"
        else:
            if _atoms_in_text(root / pdbqt_name) <= 0:
                problems["pdbqt"] = f"{pdbqt_name} 读不出 ATOM/HETATM 记录"
            else:
                problem = pdbqt_problem(pdbqt_text)
                if problem:
                    problems["pdbqt"] = f"{pdbqt_name} 不可用：{problem}"
        if "pdbqt" in problems:
            issues.append(ValidationIssue("pdbqt_invalid", problems["pdbqt"], path=pdbqt_name))

    parsed_box = None
    if box_name not in available:
        problems["box"] = f"缺少搜索空间文件 {box_name}"
        issues.append(ValidationIssue("box_missing", problems["box"], path=box_name))
    else:
        try:
            parsed_box = parse_box((root / box_name).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, PreparationError) as error:
            problems["box"] = f"{box_name} 不可用：{error}"
            issues.append(ValidationIssue("box_invalid", problems["box"], path=box_name))

    report_ligand = report.get("ligand") if isinstance(report.get("ligand"), dict) else {}
    ligand_declared = bool(report_ligand.get("written"))
    if ligand_declared and not ligand_name:
        ligand_name = LIGAND_PDB
    if ligand_declared and ligand_name not in available:
        problems["ligand"] = f"缺少共晶配体文件 {ligand_name}"
        issues.append(ValidationIssue("ligand_missing", problems["ligand"], path=ligand_name))
    elif ligand_name and ligand_name in available:
        if _atoms_in_text(root / ligand_name) <= 0:
            problems["ligand"] = f"{ligand_name} 读不出 ATOM/HETATM 记录"
            issues.append(ValidationIssue("ligand_invalid", problems["ligand"], path=ligand_name))
    if require_ligand and "ligand" not in problems and (not ligand_name or ligand_name not in available):
        problems["ligand"] = f"需要共晶配体文件 {ligand_name or LIGAND_PDB}，但目录里没有"
        issues.append(ValidationIssue("ligand_missing", problems["ligand"], path=ligand_name or LIGAND_PDB))

    if params and report.get("params") is not None and report.get("params") != params:
        issues.append(ValidationIssue(
            "params_mismatch", "report.json 与 params.json 的参数不一致", path=REPORT_FILE
        ))
    if parsed_box is not None and isinstance(report.get("box"), dict):
        declared = report["box"]
        try:
            declared_box = (
                tuple(float(item) for item in declared.get("center") or ()),
                tuple(float(item) for item in declared.get("size") or ()),
            )
        except (TypeError, ValueError):
            declared_box = None
        if declared_box and len(declared_box[0]) == 3 and len(declared_box[1]) == 3:
            diff = max(
                abs(parsed_box[0][i] - declared_box[0][i]) for i in range(3)
            )
            diff = max(diff, max(
                abs(parsed_box[1][i] - declared_box[1][i]) for i in range(3)
            ))
            if diff > 1e-3:
                issues.append(ValidationIssue(
                    "box_mismatch", "box.txt 与 report.json 的盒子坐标不一致", path=box_name
                ))

    actual_frame = str(
        ((report.get("source") or {}).get("frame")
         if isinstance(report.get("source"), dict) else "")
        or report.get("frame")
        or params.get("frame")
        or ""
    ).strip()
    if expected_frame:
        if not actual_frame:
            issues.append(ValidationIssue(
                "frame_missing", f"产物没有记录坐标参照，无法匹配期望 {expected_frame}"
            ))
        elif actual_frame != expected_frame:
            issues.append(ValidationIssue(
                "frame_mismatch",
                f"产物坐标参照 {actual_frame} 与期望 {expected_frame} 不一致",
            ))
    actual_source = str(
        params.get("source_fingerprint")
        or ((report.get("source") or {}).get("fingerprint")
            if isinstance(report.get("source"), dict) else "")
        or ""
    ).strip()
    if expected_source_fingerprint and actual_source != expected_source_fingerprint:
        issues.append(ValidationIssue(
            "source_fingerprint_mismatch",
            f"产物来源指纹 {actual_source or '未记录'} 与期望 {expected_source_fingerprint} 不一致",
        ))
    actual_handle = str(
        (report.get("source") or {}).get("handle")
        if isinstance(report.get("source"), dict) else ""
    ).strip()
    if source_handle and actual_handle and actual_handle != source_handle:
        issues.append(ValidationIssue(
            "source_mismatch",
            f"产物来源句柄 {actual_handle} 与期望 {source_handle} 不一致",
        ))

    def _fit(name: str) -> DownstreamFit:
        reqs = _DOWNSTREAM_REQUIREMENTS[name]
        missing: list[str] = []
        for key in reqs:
            if key == "ligand":
                if "ligand" in problems:
                    missing.append(problems["ligand"])
                elif not ligand_name or ligand_name not in available:
                    missing.append(f"缺少共晶配体文件 {ligand_name or LIGAND_PDB}")
            elif key in problems:
                missing.append(problems[key])
        ok = not missing
        return DownstreamFit(
            name=name,
            ok=ok,
            requirements=reqs,
            missing=tuple(dict.fromkeys(missing)),
            reason="" if ok else "；".join(dict.fromkeys(missing)),
        )

    applicable = {name: _fit(name) for name in _DOWNSTREAM_REQUIREMENTS}
    denied = [issue for issue in issues if issue.severity == "deny"]
    ok = not denied
    if downstream is not None:
        ok = ok and applicable[downstream].ok
    if require_ligand:
        ok = ok and applicable["redock"].ok

    metadata = {
        "kind": "receptor",
        "stage": "prepared",
        "purpose": "prepared_receptor",
        "pdb_file": pdb_name,
        "pdbqt_file": pdbqt_name,
        "box_file": box_name,
        "ligand_file": ligand_name or "",
        "params": dict(params),
        "source_handle": actual_handle,
        "frame": actual_frame,
        "params_fingerprint": str(report.get("params_fingerprint") or ""),
    }
    if isinstance(report.get("box"), dict):
        metadata["box"] = dict(report["box"])
    return ValidationResult(
        ok=ok,
        directory=str(root),
        issues=tuple(issues),
        applicable=applicable,
        files=tuple(files),
        counts={
            "files": len(files),
            "pdb_atoms": _atoms_in_text(root / pdb_name),
            "pdbqt_atoms": _atoms_in_text(root / pdbqt_name),
            "ligand_atoms": _atoms_in_text(root / ligand_name) if ligand_name else 0,
        },
        provenance={
            "directory": str(root),
            "manifest": bool(manifest),
            "report": bool(report),
            "params": bool(params),
        },
        metadata=metadata,
    )


validate_product = validate_receptor_product
validate_receptor = validate_receptor_product


def downstream_fit(
    directory: Path | str, name: str = "docking", **kwargs: Any
) -> DownstreamFit:
    """只回答某一下游是否适用；不存在的下游抛 ValueError。"""
    if name not in _DOWNSTREAM_REQUIREMENTS:
        raise ValueError(
            f"不支持的下游适用性检查 {name!r}；可用：{', '.join(_DOWNSTREAM_REQUIREMENTS)}"
        )
    result = validate_receptor_product(directory, downstream=name, **kwargs)
    return result.applicable[name]
