"""格式转换与依赖探测：把「能不能做、做了什么、结果靠不靠得住」分开。

本模块只管转换本身：PDB → PDBQT、mol2 → PDBQT、可执行文件探测与产物核验。
它不碰登记表、工具描述或界面；调用方拿到 ``PdbConversion`` 后自己决定登记与展示。

三条边界：

1. **依赖按功能探测。** ``dependency_status()`` 逐项报告 RDKit / Meeko / obabel
   缺不缺、为什么缺；导入本模块本身不导入它们。
2. **执行与核验分离。** ``convert_pdb`` 只执行并保留实际走通的路由与降级标记；
   ``check_pdbqt_text`` / ``pdbqt_problem`` 只核验文本是否可用。
3. **指定方法不静默替代。** ``convert_pdb(..., route="obabel")`` 只走 obabel 直转，
   失败就抛出并带上原因；只有 ``route="auto"``（默认）才在 Meeko 路线失败后回退直转，
   且回退产物标记 ``quality="degraded"``。

本模块不依赖 ``domain/ligand.py``，避免两边互相导入。
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OBABEL_ENV = "VSA_OBABEL_BIN"
OBABEL_INSTALL_HINT = (
    "本机没有找到 Open Babel。装一个 3.x 的 obabel 可执行文件并放进 PATH，"
    f"或用 {OBABEL_ENV} 指向它的绝对路径。PDB 转 PDBQT 要用它补键级。"
)
CONVERT_TIMEOUT = 60.0

QUALITY_NORMAL = "normal"
QUALITY_DEGRADED = "degraded"

ERROR_MOLECULE = "molecule_error"
ERROR_FORMAT = "format_error"
ERROR_TOOL = "tool_error"
ERROR_ENVIRONMENT = "environment_error"
ERROR_RESOURCE = "resource_error"


# 依赖缺失沿用 01A 的 DependencyError（唯一一份，继承 PreparationError）。
# missing 是模块级辅助函数，不另起同名类，调用方只捕获 PreparationError 即可。
from .types import DependencyError as _DependencyError


def _missing_dependency(message: str, name: str) -> _DependencyError:
    error = _DependencyError(message, reason="dependency_missing")
    error.missing = name  # type: ignore[attr-defined]
    return error


class PdbConversionError(RuntimeError):
    """带故障类别的转换失败；类别写进清单，供熔断与故障统计使用。"""

    def __init__(self, message: str, *, kind: str = ERROR_MOLECULE) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True, slots=True)
class DependencyStatus:
    """某一项依赖的探测结果。``ok`` 为假时 ``reason`` 说明具体缺什么。"""

    name: str
    ok: bool
    version: str = ""
    path: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True)
class DependencyReport:
    """按功能列出的依赖可用性。只读探测，不安装、不联网。"""

    rdkit: DependencyStatus
    meeko: DependencyStatus
    obabel: DependencyStatus

    @property
    def ok(self) -> bool:
        return self.rdkit.ok and self.meeko.ok and self.obabel.ok

    def missing(self) -> tuple[str, ...]:
        return tuple(
            item.name for item in (self.rdkit, self.meeko, self.obabel) if not item.ok
        )

    def as_dict(self) -> dict[str, Any]:
        def _one(item: DependencyStatus) -> dict[str, Any]:
            return {
                "ok": item.ok,
                "version": item.version,
                "path": item.path,
                "reason": item.reason,
            }

        return {
            "rdkit": _one(self.rdkit),
            "meeko": _one(self.meeko),
            "obabel": _one(self.obabel),
            "missing": list(self.missing()),
        }


@dataclass(frozen=True, slots=True)
class PdbConversion:
    """一个 PDB 文件转换出来的结果。

    ``route`` 记的是实际走通的那条路：``meeko`` 经 mol2 与 Meeko，``obabel`` 为
    直转。回退产物的电荷与残基名沿用原文件，``quality`` 标成 ``degraded``，
    交付时要和正常产物分开报数。
    """

    pdbqt: str
    route: str
    quality: str
    heavy_atoms: int
    warnings: tuple[str, ...] = ()
    alternatives: tuple[dict[str, str], ...] = ()


# ---------------------------------------------------------------------------
# 依赖探测：只读，不安装、不联网
# ---------------------------------------------------------------------------
def _probe_module(name: str) -> DependencyStatus:
    try:
        module = importlib.import_module(name)
    except Exception as error:  # 缺库、装坏、传递依赖缺失都归这里
        return DependencyStatus(
            name=name,
            ok=False,
            reason=f"import {name} 失败（{type(error).__name__}：{error}）",
        )
    version = ""
    for attr in ("__version__", "rdkitVersion"):
        value = getattr(module, attr, "")
        if value:
            version = str(value)
            break
    return DependencyStatus(
        name=name, ok=True, version=version, path=str(getattr(module, "__file__", "") or "")
    )


def resolve_obabel() -> str:
    """`VSA_OBABEL_BIN` 优先，否则 PATH 里的 `obabel`。

    显式设了却不可用就直接失败，不静默回退到 PATH：否则排查会指向错误的那个程序。
    """
    raw = os.environ.get(OBABEL_ENV, "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise _missing_dependency(
                f"{OBABEL_ENV} 指向的文件不存在：{path}。{OBABEL_INSTALL_HINT}",
                "obabel",
            )
        if os.name != "nt" and not os.access(path, os.X_OK):
            raise _missing_dependency(
                f"{OBABEL_ENV} 指向的文件不可执行：{path}。{OBABEL_INSTALL_HINT}",
                "obabel",
            )
        return str(path)

    found = shutil.which("obabel")
    if not found:
        raise _missing_dependency(OBABEL_INSTALL_HINT, "obabel")
    return found


def obabel_version(binary: str) -> str:
    """读 obabel -V 的第一行；读不出来返回 ``unknown``。"""
    try:
        done = subprocess.run(
            [binary, "-V"], capture_output=True, text=True, timeout=10.0, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    lines = (done.stdout or done.stderr or "").strip().splitlines()
    return lines[0].strip() if lines else "unknown"


def _probe_obabel() -> DependencyStatus:
    """obabel 能执行、且 `-V` 给出可读版本，才算可用；否则写出具体缺项。"""
    try:
        binary = resolve_obabel()
    except _DependencyError as error:
        return DependencyStatus(name="obabel", ok=False, reason=str(error))
    try:
        done = subprocess.run(
            [binary, "-V"], capture_output=True, text=True, timeout=10.0, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        return DependencyStatus(
            name="obabel",
            ok=False,
            path=binary,
            reason=f"obabel -V 调用失败（{type(error).__name__}：{error}）",
        )
    lines = (done.stdout or done.stderr or "").strip().splitlines()
    first = lines[0].strip() if lines else ""
    if done.returncode != 0:
        return DependencyStatus(
            name="obabel",
            ok=False,
            path=binary,
            reason=(
                f"obabel 不能运行（返回码 {done.returncode}）："
                f"{first or (done.stderr or '').strip()[:200] or '无输出'}"
            ),
        )
    if not first or first.lower() == "unknown":
        return DependencyStatus(
            name="obabel",
            ok=False,
            path=binary,
            reason=f"obabel -V 没有给出可读版本（{binary}）",
        )
    return DependencyStatus(name="obabel", ok=True, version=first, path=binary)


def dependency_status() -> DependencyReport:
    """逐项探测 RDKit / Meeko / obabel。缺哪项、为什么缺都写进报告。"""
    return DependencyReport(
        rdkit=_probe_module("rdkit"),
        meeko=_probe_module("meeko"),
        obabel=_probe_obabel(),
    )


def dependency_available(name: str) -> DependencyStatus:
    """查单项依赖（rdkit / meeko / obabel）；未知名称抛 ValueError。"""
    report = dependency_status()
    if name not in ("rdkit", "meeko", "obabel"):
        raise ValueError(f"未知依赖：{name!r}")
    return getattr(report, name)


# ---------------------------------------------------------------------------
# 结果核验
# ---------------------------------------------------------------------------
def pdbqt_problem(text: str) -> str:
    """一眼能看出的不可用：没有原子、缺 ROOT 或 TORSDOF；可用时返回空串。"""
    atoms = sum(
        1 for line in text.splitlines() if line.startswith(("ATOM", "HETATM"))
    )
    if not atoms:
        return "输出里没有 ATOM/HETATM 行"
    if "ROOT" not in text:
        return "输出里没有 ROOT 段"
    if "TORSDOF" not in text:
        return "输出里没有 TORSDOF"
    return ""


def check_pdbqt_text(text: str) -> tuple[bool, str]:
    """核验一段 PDBQT 文本是否可用；返回 `(可用, 原因)`。"""
    if not str(text or "").strip():
        return False, "PDBQT 内容为空"
    problem = pdbqt_problem(text)
    return (not problem), problem


def pdbqt_atoms(path: Path) -> int:
    """数 PDBQT 里的原子行（ATOM/HETATM），用于重原子数核验。"""
    count = 0
    with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if line.startswith(("ATOM", "HETATM")):
                count += 1
    return count


# ---------------------------------------------------------------------------
# 执行：单条转换
# ---------------------------------------------------------------------------
def _last_line(text: str) -> str:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _obabel_failure_kind(done: subprocess.CompletedProcess[str]) -> str:
    """obabel 非正常退出归环境问题，其余归分子本身。

    134/139 是 SIGABRT/SIGSEGV 经 shell 折算后的返回码，126/127 是「不能执行」，
    负数是被信号直接终止。这些都不是某个分子的化学问题，继续逐条尝试没有意义。
    """
    code = done.returncode
    if code < 0 or code in (126, 127, 134, 139):
        return ERROR_ENVIRONMENT
    return ERROR_MOLECULE


def run_obabel(
    obabel: str, source: Path, target: Path, *, timeout: float = CONVERT_TIMEOUT
) -> subprocess.CompletedProcess[str]:
    """调用 obabel 把 source 转成 target。超时归资源错误，起不来归环境错误。"""
    try:
        return subprocess.run(
            [obabel, str(source), "-O", str(target)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise PdbConversionError(
            f"obabel 转换超过 {timeout:g} 秒没有结束", kind=ERROR_RESOURCE
        ) from error
    except OSError as error:
        raise PdbConversionError(
            f"obabel 调用失败（{type(error).__name__}：{error}）",
            kind=ERROR_ENVIRONMENT,
        ) from error


def prepare_from_mol2(mol2: Path) -> tuple[str, int, int, tuple[str, ...]]:
    """mol2（已有三维坐标与键级）→ Meeko PDBQT。

    返回 `(pdbqt, 重原子数, setup 数, 警告)`。RDKit 读不出或 Meeko 参数化失败都
    按可预期失败抛出，由调用方决定是否走直转回退。
    """
    from meeko import MoleculePreparation, PDBQTWriterLegacy
    from rdkit import Chem, rdBase

    with rdBase.BlockLogs():
        mol = Chem.MolFromMol2File(str(mol2), removeHs=False, sanitize=True)
        if mol is None:
            raise PdbConversionError(
                "RDKit 读不出这份 mol2（键级或芳香性推断失败）", kind=ERROR_MOLECULE
            )
        try:
            setups = MoleculePreparation().prepare(mol)
        except Exception as error:
            raise PdbConversionError(
                f"Meeko 准备失败（{type(error).__name__}：{error}）",
                kind=ERROR_TOOL,
            ) from error
        if not setups:
            raise PdbConversionError("Meeko 没有生成任何 setup", kind=ERROR_TOOL)
        try:
            pdbqt, ok, error = PDBQTWriterLegacy.write_string(setups[0])
        except Exception as raised:
            raise PdbConversionError(
                f"Meeko 写 PDBQT 失败（{type(raised).__name__}：{raised}）",
                kind=ERROR_TOOL,
            ) from raised
        if not ok or not pdbqt.strip():
            raise PdbConversionError(
                error or "Meeko 没有写出 PDBQT 内容", kind=ERROR_TOOL
            )
        warnings: list[str] = []
        if len(setups) > 1:
            warnings.append(f"Meeko 生成了 {len(setups)} 个 setup，只用了第一个")
        return pdbqt, int(mol.GetNumHeavyAtoms()), len(setups), tuple(warnings)


def _route_meeko(path: Path, obabel: str, workdir: Path) -> PdbConversion:
    mol2 = workdir / f"{path.stem}.mol2"
    done = run_obabel(obabel, path, mol2)
    if not mol2.is_file() or mol2.stat().st_size == 0:
        tail = _last_line(done.stderr) or _last_line(done.stdout)
        raise PdbConversionError(
            f"obabel 没有写出 mol2（返回码 {done.returncode}）：{tail or '无输出'}",
            kind=_obabel_failure_kind(done),
        )
    pdbqt, heavy, _setups, warnings = prepare_from_mol2(mol2)
    return PdbConversion(
        pdbqt=pdbqt,
        route="meeko",
        quality=QUALITY_NORMAL,
        heavy_atoms=heavy,
        warnings=warnings,
    )


def _route_obabel(path: Path, obabel: str, workdir: Path) -> PdbConversion:
    pdbqt_path = workdir / f"{path.stem}.pdbqt"
    done = run_obabel(obabel, path, pdbqt_path)
    if not pdbqt_path.is_file() or pdbqt_path.stat().st_size == 0:
        tail = _last_line(done.stderr) or _last_line(done.stdout)
        raise PdbConversionError(
            f"obabel 直转没有写出 PDBQT（返回码 {done.returncode}）：{tail or '无输出'}",
            kind=_obabel_failure_kind(done),
        )
    try:
        text = pdbqt_path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise PdbConversionError(
            f"读直转产物失败（{type(error).__name__}：{error}）",
            kind=ERROR_ENVIRONMENT,
        ) from error
    heavy = pdbqt_atoms(pdbqt_path)
    if heavy <= 0:
        raise PdbConversionError("直转产物里读不出原子记录", kind=ERROR_FORMAT)
    return PdbConversion(
        pdbqt=text,
        route="obabel",
        quality=QUALITY_DEGRADED,
        heavy_atoms=heavy,
        warnings=("直转产物：电荷与残基名沿用原文件，质量降级。",),
    )


def convert_pdb(
    path: Path,
    *,
    obabel: str | None = None,
    workdir: Path,
    route: str = "auto",
) -> PdbConversion:
    """一个配体 PDB → PDBQT。

    ``route="auto"``：先走 mol2 + Meeko，失败后回退 obabel 直转并标 ``degraded``，
    原因记在 ``alternatives`` 里。``route="meeko"`` / ``route="obabel"``：只走指定
    方法，失败直接抛 ``PdbConversionError``，不做静默替代。
    """
    if route not in ("auto", "meeko", "obabel"):
        raise ValueError(f"未知的转换路线：{route!r}")
    binary = obabel or resolve_obabel()
    path = Path(path)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    if route == "meeko":
        return _route_meeko(path, binary, workdir)
    if route == "obabel":
        return _route_obabel(path, binary, workdir)

    reasons: list[str] = []
    try:
        return _route_meeko(path, binary, workdir)
    except PdbConversionError as error:
        reasons.append(f"mol2 路线失败：{error}")
    try:
        degraded = _route_obabel(path, binary, workdir)
    except PdbConversionError as error:
        reasons.append(str(error))
        raise PdbConversionError("；".join(reasons), kind=error.kind) from error
    return PdbConversion(
        pdbqt=degraded.pdbqt,
        route=degraded.route,
        quality=degraded.quality,
        heavy_atoms=degraded.heavy_atoms,
        warnings=degraded.warnings,
        alternatives=tuple({"route": "meeko", "reason": item} for item in reasons),
    )


def preflight_conversion(
    obabel: str,
    version: str,
    sample: Path,
    workdir: Path,
) -> tuple[str, str]:
    """批量开始前真转一个代表性 PDB；返回 `(问题, 类别)`，通过时问题为空。

    只在类别是环境或工具错误时阻断整批：代表性分子本身坏掉（分子错误）
    不能让整批背锅，逐条失败照原样报给模型。
    """
    if not version.strip() or version.strip().lower() == "unknown":
        return f"obabel -V 没有给出可读版本（{obabel}）", ERROR_ENVIRONMENT
    try:
        conversion = convert_pdb(sample, obabel=obabel, workdir=workdir, route="auto")
    except PdbConversionError as error:
        return f"{sample.name} 转换失败：{error}", error.kind
    except OSError as error:
        return f"读 {sample.name} 失败（{type(error).__name__}：{error}）", ERROR_ENVIRONMENT
    if conversion.heavy_atoms <= 0:
        return f"{sample.name} 的输出没有重原子", ERROR_TOOL
    problem = pdbqt_problem(conversion.pdbqt)
    if problem:
        return f"{sample.name} 的输出不可用：{problem}", ERROR_TOOL
    return "", ""


def pdb_sources(source: Path) -> tuple[list[Path], int]:
    """目录里的 .pdb，按文件名排序，跳过符号链接与子目录。

    跳过符号链接：目录里的一条链接可能指向目录之外，按参数判定越界时看不到它。
    排序固定，``offset`` 才能跨批次对齐。
    """
    paths: list[Path] = []
    skipped = 0
    with os.scandir(Path(source)) as entries:
        for entry in entries:
            if entry.is_symlink():
                skipped += 1
                continue
            if not entry.is_file():
                continue
            if Path(entry.name).suffix.lower() != ".pdb":
                continue
            paths.append(Path(source) / entry.name)
    paths.sort(key=lambda item: item.name.lower())
    return paths, skipped
