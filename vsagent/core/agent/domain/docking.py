"""AutoDock Vina 对接：读已准备的受体与配体，逐条跑引擎，登记成 artifact。

这个模块是领域工具里**第一个调用外部可执行文件**的。规矩只有三条：

- 用 `create_subprocess_exec`，参数数组化，绝不拼 shell；
- 超时/取消都杀整棵进程树（复用内核 `tools.py` 的 `terminate_tree`）；
- 单条失败不中断整批，失败原因逐条写进 manifest 并回灌。

分数只从 Vina 输出里读，**不接受模型传进来的数**；排序、配体效率都由代码算。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import shutil
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core.agent.budget import PROCESS_BUDGET, BudgetExceeded
from vsagent.core.agent.state.ledger import (
    LigandSetHandle,
    ReceptorHandle,
    SessionLedger,
    expect_handle,
    fingerprint_parts,
    fingerprint_path,
)
from ..tools import (
    DependencyError,
    Tool,
    ToolError,
    ToolResult,
    ToolSpec,
    decode_output,
    release_pipes,
    terminate_tree,
)
from ..compute import device as compute_device
from ..compute import lease as compute_lease
from . import computation_quality, jobs, products
from . import docking_setup
from .chemistry import CHEM_TOOL_DESCRIPTION_NOTE, require_chem

MANIFEST_FILE = "manifest.json"
PARAMS_FILE = products.PARAMS_FILE
PROGRESS_FILE = "progress.json"
POSE_DIR = "poses"
LOG_DIR = "logs"
VINA_ENV = "VSA_VINA_BIN"
GNINA_ENV = "VSA_GNINA_BIN"
CPU_BUDGET_ENV = "VSA_DOCK_CPU_BUDGET"

VINA_INSTALL_HINT = (
    "本机没有找到 AutoDock Vina。装一个 1.2.x 的 vina 可执行文件并放进 PATH、"
    f"放进主环境的 bin 目录，或用 {VINA_ENV} 指向它的绝对路径。"
    "对接引擎不随本应用打包。"
)
GNINA_INSTALL_HINT = (
    "本机没有找到 GNINA。装 GNINA 并放进 PATH、放进主环境的 bin 目录，"
    f"或用 {GNINA_ENV} 指向它的绝对路径；没有 GNINA 时继续用 backend=vina。"
    "对接引擎不随本应用打包。"
)

BACKENDS: tuple[str, ...] = ("vina", "gnina")
DEFAULT_BACKEND = "vina"
DEVICES: tuple[str, ...] = ("auto", "cpu", "cuda")
DEFAULT_DEVICE = "auto"
DEFAULT_GPU_ID = 0
MAX_GPU_ID = 15
CNN_SCORINGS: tuple[str, ...] = ("none", "rescore", "refinement", "all")
DEFAULT_CNN_SCORING = "rescore"
GNINA_DEFAULT_CNN_WEIGHTS = "default"

AUTOGRID_ENV = "VSA_AUTOGRID_BIN"
AUTOGRID_INSTALL_HINT = (
    "AD4 打分要先用 autogrid4 算亲和力图，而本机没有找到它。"
    "装 ADFR Suite 或 AutoDock-GPU（两者都带 autogrid4）并放进 PATH、"
    f"放进主环境的 bin 目录，或用 {AUTOGRID_ENV} 指向它的绝对路径。"
    "装不上就先改用 scoring=vina / vinardo——它们不需要图，跑的仍是同一个 vina 可执行文件。"
)

SCORINGS: tuple[str, ...] = ("vina", "vinardo", "ad4")
"""三种力场。**分数互相不可比**（官方文档原话：AutoDock 与 Vina 的分数不能互相比）。

- `vina` / `vinardo`：vina 自己算网格，只要受体 + 盒子。
- `ad4`：AutoDock4 力场。要先 `autogrid4` 把亲和力图算出来，vina 只读图
  （`--maps`，**不能再给 `--receptor` 或盒子参数**）。
"""
DEFAULT_SCORING = "vina"

AD4_MAX_BOX_EDGE = 40.0
"""`ad4` 的盒子边长上限。**这是 autogrid 的代价，不是 Vina 的限制。**

网格点数是 `边长 / 0.375`，三边相乘再乘图的张数。2026-10-29 用 1M17-A 实测：

| 盒子 | 点数 | autogrid 耗时 | 图占盘 | autogrid 峰值内存 |
|---|---|---|---|---|
| 26 Å | 68³ | 5.5 s | 16 MB | — |
| 39 Å | 104³ | 17.1 s | 50 MB | 7.8 MB |
| 126 Å（Vina 上限） | 336³ | ≈10 分钟（外推） | ≈1.7 GB | 未知 |

注意内存几乎不随盒子涨（autogrid 边算边写盘），涨的是**时间与磁盘**。
40 Å 这个数取的是「典型口袋 ≤ 30 Å、留一点余量」：再大就该先想清楚是不是盒子画错了。

**2026-10-29 决定：先留着 40 Å。** 实测 39 Å 只花 17 秒、50 MB，说明这个上限偏保守
——真需要时改这一个常数就够（60 Å 约 1 分钟）。留着的理由不是性能，而是「超过 40 Å
绝大多数是盒子画错了」；放宽它等于把这个提醒也一起删掉。
"""
GRID_SPACING = 0.375

# autogrid 的 `receptor_types` 声明。与 meeko 的 `mk_prepare_receptor.py` 用同一份超集：
# 不存在的类型 autogrid 会自己跳过，写全了才不会漏掉金属。
AD4_RECEPTOR_TYPES: tuple[str, ...] = (
    "HD", "C", "A", "N", "NA", "OA", "F", "P", "SA", "S",
    "Cl", "Br", "I", "Mg", "Ca", "Mn", "Fe", "Zn",
)
GRID_MARKER = "receptor.maps.fld"

FORCEFIELD_LABELS = {"vina": "Vina", "vinardo": "Vinardo", "ad4": "AutoDock4"}
"""给人看的力场名。产物、返回、报告里都用它，别把 `ad4` 原样印出去——模型会把它
当成另一个引擎，而实际上跑的还是同一个 vina 可执行文件。"""

DEFAULT_EXHAUSTIVENESS = 8
MAX_EXHAUSTIVENESS = 64
DEFAULT_NUM_MODES = 9
MAX_NUM_MODES = 20
DEFAULT_SEED = 42
DEFAULT_CPU = 0
MAX_CPU = 256
DEFAULT_JOBS = 1
MAX_JOBS = 64

# 批量熔断：连续这么多条都是工具或环境错误时，后面的不再提交。
DOCK_BREAKER_THRESHOLD = 5
DOCK_BREAKER_KINDS = frozenset({"tool_error", "environment_error"})
DEFAULT_ENERGY_RANGE = 3.0
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
# offset 是「配体集里的第几条」，上限跟导入上限同量级（库最多 5 万条）。
# 与 limit 绑定会让 500 之后的分子永远对不到——那正是这次要修的问题。
MAX_OFFSET = 50_000
# 大配体、多链受体与较高的 exhaustiveness 下 300 秒会在第一条就整批超时；
# 默认放宽到 900 秒，单条仍可用 timeout 收窄。
DEFAULT_TIMEOUT = 900.0
MIN_TIMEOUT = 10.0
MAX_TIMEOUT = 3600.0
GRID_TIMEOUT = 600.0
"""autogrid4 的超时。与单个配体的超时分开：它是**一次算一整套图**，
40 Å 的盒子要几十秒到几分钟，跟「一个配体多久」不是一个量级。"""

MAX_BOX_EDGE = 126.0
MAX_LOG_CHARS = 512 * 1024
LOG_KEEP_CHARS = 64 * 1024
MAX_EXCERPT_CHARS = 2000
MAX_FAILURES_INLINE = 5

_VINA_RESULT = re.compile(
    r"^REMARK VINA RESULT:\s+"
    r"(-?\d+(?:\.\d+)?)\s+"
    r"(-?\d+(?:\.\d+)?)\s+"
    r"(-?\d+(?:\.\d+)?)\s*$",
    re.MULTILINE,
)


@dataclass(frozen=True, slots=True)
class VinaBinary:
    path: str
    version: str = ""


@dataclass(frozen=True, slots=True)
class Box:
    center: tuple[float, float, float]
    size: tuple[float, float, float]
    source: str


@dataclass(frozen=True, slots=True)
class DockParams:
    scoring: str = DEFAULT_SCORING
    backend: str = DEFAULT_BACKEND
    device: str = DEFAULT_DEVICE
    gpu_id: int = DEFAULT_GPU_ID
    cnn_scoring: str = DEFAULT_CNN_SCORING
    exhaustiveness: int = DEFAULT_EXHAUSTIVENESS
    num_modes: int = DEFAULT_NUM_MODES
    seed: int = DEFAULT_SEED
    cpu: int = DEFAULT_CPU
    jobs: int = DEFAULT_JOBS
    energy_range: float = DEFAULT_ENERGY_RANGE
    limit: int = DEFAULT_LIMIT
    offset: int = 0
    timeout: float = DEFAULT_TIMEOUT
    only_ids: tuple[str, ...] = ()
    exclude_ids: tuple[str, ...] = ()
    force: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "scoring": self.scoring,
            "backend": self.backend,
            "device": self.device,
            "gpu_id": self.gpu_id,
            "cnn_scoring": self.cnn_scoring,
            "exhaustiveness": self.exhaustiveness,
            "num_modes": self.num_modes,
            "seed": self.seed,
            "cpu": self.cpu,
            "jobs": self.jobs,
            "energy_range": self.energy_range,
            "limit": self.limit,
            "offset": self.offset,
            "timeout": self.timeout,
        }

    def cache_dict(self) -> dict[str, Any]:
        """并发、线程数与卡号不改变单个配体的结果，不能进入复用指纹。"""
        values = self.as_dict()
        for key in ("jobs", "cpu", "gpu_id"):
            values.pop(key)
        return values


@dataclass(frozen=True, slots=True)
class Scheduling:
    jobs: int
    effective_jobs: int
    cpu_per_job: int
    cpu_budget: int
    order: str = "heavy_atoms_desc"

    def as_dict(self) -> dict[str, Any]:
        return {
            "jobs": self.jobs,
            "effective_jobs": self.effective_jobs,
            "cpu_per_job": self.cpu_per_job,
            "cpu_budget": self.cpu_budget,
            "order": self.order,
        }


@dataclass(frozen=True, slots=True)
class DockPlan:
    index: int
    record: dict[str, Any]
    out_pdbqt: Path
    pose_pdb: Path
    log_path: Path
    log_relative: str
    pose_pdbqt_relative: str
    pose_pdb_relative: str
    argv: tuple[str, ...]
    backend: str = DEFAULT_BACKEND


@dataclass(frozen=True, slots=True)
class DockOutcome:
    index: int
    result: dict[str, Any] | None = None
    failure: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class VinaMode:
    score: float
    rmsd_lb: float
    rmsd_ub: float


@dataclass(frozen=True, slots=True)
class GninaMode:
    affinity: float | None
    cnn_score: float | None
    cnn_affinity: float | None


@dataclass(frozen=True, slots=True)
class VinaRun:
    argv: tuple[str, ...]
    returncode: int
    output: str
    timed_out: bool
    log_path: Path


def dockings_dir() -> Path:
    """对接产物的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / "docking"


# ---------------------------------------------------------------------------
# 引擎与盒子
# ---------------------------------------------------------------------------
def _venv_binary(name: str) -> str | None:
    """主环境 bin 目录里的外部程序。

    以核心依赖方式装进 .venv 的二进制不必依赖用户先 activate 环境。
    """
    candidate = Path(sys.prefix) / "bin" / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def resolve_vina() -> VinaBinary:
    """`VSA_VINA_BIN` 优先，其次 PATH 与主环境 bin 目录里的 `vina`。

    显式设了却不可用就**直接失败，不静默回退**：那会让排查指向错误的那个
    引擎。版本留空，由 `vina_version` 异步补。
    """
    raw = os.environ.get(VINA_ENV, "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise DependencyError(f"{VINA_ENV} 指向的文件不存在：{path}。{VINA_INSTALL_HINT}")
        if os.name != "nt" and not os.access(path, os.X_OK):
            raise DependencyError(f"{VINA_ENV} 指向的文件不可执行：{path}。{VINA_INSTALL_HINT}")
        return VinaBinary(str(path))

    found = shutil.which("vina") or _venv_binary("vina")
    if not found:
        raise DependencyError(VINA_INSTALL_HINT)
    return VinaBinary(found)


async def vina_version(binary: str) -> str:
    """跑一次 `--version`；失败返回 `"unknown"`，不阻断对接。"""
    extra: dict[str, Any] = {} if sys.platform == "win32" else {"start_new_session": True}
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **extra,
        )
    except OSError:
        return "unknown"

    try:
        raw, _ = await asyncio.wait_for(process.communicate(), timeout=5.0)
    except asyncio.TimeoutError:
        terminate_tree(process)
        await process.communicate()
        return "unknown"
    except asyncio.CancelledError:
        terminate_tree(process)
        raise
    finally:
        release_pipes(process)

    text = decode_output(raw or b"").strip()
    return text.splitlines()[0] if text else "unknown"


def resolve_gnina() -> VinaBinary:
    """与 `resolve_vina` 同一套定位规则，显式配置不可用时直接失败。"""
    raw = os.environ.get(GNINA_ENV, "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise DependencyError(f"{GNINA_ENV} 指向的文件不存在：{path}。{GNINA_INSTALL_HINT}")
        if os.name != "nt" and not os.access(path, os.X_OK):
            raise DependencyError(f"{GNINA_ENV} 指向的文件不可执行：{path}。{GNINA_INSTALL_HINT}")
        return VinaBinary(str(path))

    found = shutil.which("gnina") or _venv_binary("gnina")
    if not found:
        raise DependencyError(GNINA_INSTALL_HINT)
    return VinaBinary(found)


async def gnina_version(binary: str) -> str:
    return await vina_version(binary)


def grids_dir() -> Path:
    """AD4 亲和力图的根。测试替换它，避免写用户家目录。

    图只依赖受体与盒子，与「这一批是哪些配体」无关，所以放在对接产物之外复用：
    换一份配体库重跑不该再花一次 autogrid 的时间。
    """
    return Path.home() / ".vsagent" / "grids"


def resolve_autogrid() -> str:
    """`VSA_AUTOGRID_BIN` 优先，否则 PATH 里的 `autogrid4`。与 `resolve_vina` 同一套规矩：
    显式设了却不可用就直接失败，不静默回退——否则排查会指向错误的那个程序。"""
    raw = os.environ.get(AUTOGRID_ENV, "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise DependencyError(f"{AUTOGRID_ENV} 指向的文件不存在：{path}。{AUTOGRID_INSTALL_HINT}")
        if os.name != "nt" and not os.access(path, os.X_OK):
            raise DependencyError(f"{AUTOGRID_ENV} 指向的文件不可执行：{path}。{AUTOGRID_INSTALL_HINT}")
        return str(path)

    found = shutil.which("autogrid4") or _venv_binary("autogrid4")
    if not found:
        raise DependencyError(AUTOGRID_INSTALL_HINT)
    return found


def pdbqt_types(path: Path) -> list[str]:
    """一份 PDBQT 里出现过的原子类型（第 77–78 列），按出现顺序去重。

    GPF 的 `ligand_types` 决定 autogrid 要算哪几张图，少写一张那一类原子就没有图，
    autogrid 会报错；多写一张只是白算一张。
    """
    types: list[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise ToolError(f"读配体 PDBQT 失败（{type(error).__name__}：{error}）") from error
    for line in text.splitlines():
        if line[:6].strip() not in {"ATOM", "HETATM"} or len(line) < 79:
            continue
        name = line[77:79].strip()
        if name and name not in types:
            types.append(name)
    return types


GRID_PARAM_FILE = "boron-silicon-atom_par.dat"
"""autogrid 的参数文件。meeko 自带这一份（只含 B 与 Si），GPF 用 `parameter_file` 指过去；
不写它，autogrid 会去当前目录找 `ad4_parameters.dat` 然后报「找不到参数文件」。"""


async def prepare_grids(
    *,
    autogrid: str,
    receptor_pdbqt: Path,
    box: Box,
    ligand_types: Sequence[str],
    cache_key: dict[str, Any],
) -> tuple[Path, bool]:
    """算（或复用）一套 AD4 亲和力图，返回 `(地图前缀, 是否复用)`。

    产出目录里要同时有：`receptor.pdbqt`（GPF 里写的是它的**文件名**，autogrid 在 cwd
    里找）、`receptor.gpf`、参数文件、`receptor.maps.fld` 与每类原子一张 `.map`。
    `receptor.maps.fld` 是「这套图算完了」的标记——它不存在就当没算过重来。
    """
    stem = products.safe_stem(f"{receptor_pdbqt.parent.name}-ad4")

    def _prepare_inputs() -> tuple[Path, bool]:
        try:
            found, reused = products.content_dir(
                grids_dir(), stem, cache_key, (GRID_MARKER,)
            )
        except OSError as error:
            raise ToolError(
                f"亲和力图目录失败（{type(error).__name__}：{error}）"
            ) from error
        if reused:
            return found, True
        try:
            found.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(receptor_pdbqt, found / "receptor.pdbqt")
            # 只在函数体里导入 RDKit 那一家（纪律 8 的同一条理由；meeko 会连带拉起 RDKit）
            from meeko import gridbox

            (found / GRID_PARAM_FILE).write_text(
                gridbox.boron_silicon_atompar, encoding="utf-8"
            )
            gpf, _npts = gridbox.get_gpf_string(
                box.center,
                box.size,
                "receptor.pdbqt",
                list(AD4_RECEPTOR_TYPES),
                list(ligand_types),
                ff_param_fname=GRID_PARAM_FILE,
            )
            (found / "receptor.gpf").write_text(gpf, encoding="utf-8")
        except OSError as error:
            raise ToolError(
                f"写 autogrid 输入失败（{type(error).__name__}：{error}）"
            ) from error
        return found, False

    target, reused = await asyncio.to_thread(_prepare_inputs)
    prefix = target / "receptor"
    if reused:
        return prefix, True

    log_path = target / "autogrid.log"
    run = await run_autogrid(
        [autogrid, "-p", "receptor.gpf", "-l", "autogrid.log"],
        cwd=target,
        timeout=GRID_TIMEOUT,
        log_path=log_path,
    )
    if run.timed_out:
        raise ToolError(
            f"autogrid4 超过 {GRID_TIMEOUT:g} 秒还没算完（盒子 {box.size[0]:g}×"
            f"{box.size[1]:g}×{box.size[2]:g} Å）。缩小盒子，或先用 scoring=vina。"
        )
    if run.returncode != 0:
        raise ToolError(
            f"autogrid4 非零退出（{run.returncode}）。{_log_excerpt(run.output)}"
        )
    if not await asyncio.to_thread((target / GRID_MARKER).is_file):
        raise ToolError(
            "autogrid4 退出 0，但没有写出 receptor.maps.fld。"
            f"{_log_excerpt(run.output)}"
        )

    def _missing_maps() -> list[str]:
        return [
            name
            for name in ligand_types
            if not (target / f"receptor.{name}.map").is_file()
        ]

    missing = await asyncio.to_thread(_missing_maps)
    if missing:
        raise ToolError(
            f"autogrid4 算完了，但缺这几张图：{'、'.join(missing)}。"
            "通常是受体 PDBQT 里没有该类型的原子——检查配体 PDBQT 的类型列。"
        )
    # **最后写**：`content_dir` 靠它判断「这份产物是不是用同一套参数算的」，缺它永远
    # 不会复用（每次都重算一遍 autogrid）。放在校验之后写，崩溃在半路时它不存在，
    # 于是下一次会重算，而不是拿半套图去对接。
    def _write_params() -> None:
        try:
            products.write_json_atomic(target / PARAMS_FILE, cache_key)
        except OSError as error:
            raise ToolError(f"写图的参数文件失败（{type(error).__name__}：{error}）") from error

    await asyncio.to_thread(_write_params)
    return prefix, False


def read_box(receptor_dir: Path, meta: dict[str, Any]) -> Box:
    """优先读 `box.txt`；文件不在才回退 `meta.params`。

    文件在但内容坏掉时**不静默回退**：那说明产物被改过，换一个盒子对接出来的
    结果与登记的参数对不上，比直接报错更危险。
    """
    box_name = str(meta.get("box_file") or "box.txt")
    if Path(box_name).name != box_name:
        raise ToolError(f"受体 meta 里的 box_file 不是文件名：{box_name}")
    box_path = Path(receptor_dir) / box_name
    if box_path.is_file():
        return _parse_box_file(box_path)

    params = meta.get("params") or {}
    center = params.get("box_center")
    size = params.get("box_size")
    if _is_triple(center) and _is_triple(size):
        return _make_box(center, size, "meta.params")
    raise ToolError(
        f"受体缺少盒子：{box_path} 不存在，meta.params 里也没有 box_center/box_size。"
        "重新跑 prepare_receptor，或显式给盒子。"
    )


def _parse_box_file(path: Path) -> Box:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise ToolError(f"读盒子文件失败（{type(error).__name__}：{error}）") from error
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            continue
        values[key.strip().lower()] = value.strip()

    required = ("center_x", "center_y", "center_z", "size_x", "size_y", "size_z")
    missing = [key for key in required if key not in values]
    if missing:
        raise ToolError(f"盒子文件缺字段：{', '.join(missing)}（{path}）")
    try:
        numbers = {key: float(values[key]) for key in required}
    except ValueError as error:
        raise ToolError(f"盒子文件里有非数字：{path}（{error}）") from error
    return _make_box(
        (numbers["center_x"], numbers["center_y"], numbers["center_z"]),
        (numbers["size_x"], numbers["size_y"], numbers["size_z"]),
        "box.txt",
    )


def _is_triple(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 3
        and not isinstance(value, (str, bytes))
    )


def _make_box(center: Sequence[Any], size: Sequence[Any], source: str) -> Box:
    try:
        center_f = tuple(float(item) for item in center)
        size_f = tuple(float(item) for item in size)
    except (TypeError, ValueError) as error:
        raise ToolError(f"盒子坐标不是数字：{center!r} / {size!r}") from error
    if len(center_f) != 3 or len(size_f) != 3:
        raise ToolError("盒子要三个中心坐标与三个边长")
    if not all(math.isfinite(item) for item in (*center_f, *size_f)):
        raise ToolError("盒子坐标里有 NaN 或无穷大")
    if any(item <= 0 for item in size_f):
        raise ToolError(f"盒子边长必须大于 0：{size_f}")
    if any(item > MAX_BOX_EDGE for item in size_f):
        raise ToolError(f"盒子边长超过 Vina 的 {MAX_BOX_EDGE:g} Å 上限：{size_f}")
    return Box(center=center_f, size=size_f, source=source)  # type: ignore[arg-type]


def build_command(
    binary: str,
    receptor_pdbqt: Path,
    ligand_pdbqt: Path,
    out_pdbqt: Path,
    box: Box,
    params: DockParams,
    *,
    maps: str = "",
) -> list[str]:
    """命令行数组。**不要**把它拼成一个字符串交给 shell。

    `ad4` 走另一条形态：vina 只读 `--maps <前缀>`（读 `<前缀>.maps.fld`），
    **既不能给 `--receptor`，也不能给盒子参数**——盒子已经烘进图里了，再给一遍会被
    当成参数冲突。其余参数两边一样。
    """
    tail = [
        "--num_modes",
        str(params.num_modes),
        "--seed",
        str(params.seed),
        "--cpu",
        str(params.cpu),
        "--energy_range",
        f"{params.energy_range:g}",
        "--out",
        str(out_pdbqt),
    ]
    if params.scoring == "ad4":
        return [
            binary,
            "--ligand",
            str(ligand_pdbqt),
            "--maps",
            maps,
            "--scoring",
            "ad4",
            "--exhaustiveness",
            str(params.exhaustiveness),
            *tail,
        ]
    return [
        binary,
        "--receptor",
        str(receptor_pdbqt),
        "--ligand",
        str(ligand_pdbqt),
        "--scoring",
        params.scoring,
        "--center_x",
        f"{box.center[0]:.3f}",
        "--center_y",
        f"{box.center[1]:.3f}",
        "--center_z",
        f"{box.center[2]:.3f}",
        "--size_x",
        f"{box.size[0]:.3f}",
        "--size_y",
        f"{box.size[1]:.3f}",
        "--size_z",
        f"{box.size[2]:.3f}",
        "--exhaustiveness",
        str(params.exhaustiveness),
        *tail,
    ]


def build_gnina_command(
    binary: str,
    receptor_pdbqt: Path,
    ligand_pdbqt: Path,
    out_pdbqt: Path,
    box: Box,
    params: DockParams,
) -> list[str]:
    """GNINA 的命令行数组。GPU 卡号由租约的 CUDA_VISIBLE_DEVICES 限定为 0 号可见卡。"""
    argv = [
        binary,
        "--receptor",
        str(receptor_pdbqt),
        "--ligand",
        str(ligand_pdbqt),
        "--scoring",
        params.scoring,
        "--cnn_scoring",
        params.cnn_scoring,
        "--center_x",
        f"{box.center[0]:.3f}",
        "--center_y",
        f"{box.center[1]:.3f}",
        "--center_z",
        f"{box.center[2]:.3f}",
        "--size_x",
        f"{box.size[0]:.3f}",
        "--size_y",
        f"{box.size[1]:.3f}",
        "--size_z",
        f"{box.size[2]:.3f}",
        "--exhaustiveness",
        str(params.exhaustiveness),
        "--num_modes",
        str(params.num_modes),
        "--seed",
        str(params.seed),
        "--out",
        str(out_pdbqt),
    ]
    if params.cpu > 0:
        argv.extend(["--cpu", str(params.cpu)])
    if params.device == "cuda":
        argv.extend(["--device", "0"])
    else:
        argv.append("--no_gpu")
    return argv


async def run_vina(
    argv: Sequence[str], *, cwd: Path, timeout: float, log_path: Path
) -> VinaRun:
    """跑一次 Vina。超时/取消都终止整棵进程树，输出写到日志文件。"""
    return await _run_subprocess(argv, cwd=cwd, timeout=timeout, log_path=log_path)


async def run_gnina(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    log_path: Path,
    env: Mapping[str, str] | None = None,
) -> VinaRun:
    return await _run_subprocess(
        argv, cwd=cwd, timeout=timeout, log_path=log_path, env=env
    )


async def run_autogrid(
    argv: Sequence[str], *, cwd: Path, timeout: float, log_path: Path
) -> VinaRun:
    """跑一次 autogrid4。与 `run_vina` 的进程管理完全一样，分开命名是为了让测试能各自打桩
    （把图生成的成功当成配体对接的成功，会让「图没算出来」这类故障在断言里消失）。"""
    return await _run_subprocess(argv, cwd=cwd, timeout=timeout, log_path=log_path)


async def _run_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    log_path: Path,
    env: Mapping[str, str] | None = None,
) -> VinaRun:
    extra: dict[str, Any] = {} if sys.platform == "win32" else {"start_new_session": True}
    child_env = {**os.environ, **env} if env else None
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(cwd),
        env=child_env,
        **extra,
    )
    collect = asyncio.ensure_future(process.communicate())
    timed_out = False
    try:
        raw, _ = await asyncio.wait_for(asyncio.shield(collect), timeout)
    except asyncio.TimeoutError:
        timed_out = True
        terminate_tree(process)
        raw, _ = await collect
    except asyncio.CancelledError:
        terminate_tree(process)
        await collect
        raise
    finally:
        release_pipes(process)

    output = decode_output(raw or b"")
    try:
        await asyncio.to_thread(
            products.write_text_atomic, log_path, _truncate_log(output)
        )
    except OSError:
        # 日志写不下不该把已经跑完的对接整批丢掉；manifest 里还有截断后的摘要。
        pass
    return VinaRun(
        argv=tuple(argv),
        returncode=int(process.returncode if process.returncode is not None else -1),
        output=output,
        timed_out=timed_out,
        log_path=log_path,
    )


def parse_vina_results(pdbqt_text: str) -> list[VinaMode]:
    """按 `REMARK VINA RESULT` 逐行读；Vina 把最佳位姿写在最前面。"""
    modes: list[VinaMode] = []
    for match in _VINA_RESULT.finditer(pdbqt_text):
        try:
            modes.append(
                VinaMode(
                    score=float(match.group(1)),
                    rmsd_lb=float(match.group(2)),
                    rmsd_ub=float(match.group(3)),
                )
            )
        except ValueError:
            continue
    return modes


def parse_gnina_results(pdbqt_text: str) -> list[GninaMode]:
    """按 MODEL 块读取 GNINA 的 minimizedAffinity、CNNscore 与 CNNaffinity。

    GNINA 不写 `REMARK VINA RESULT`，也没有 RMSD 字段；缺失的分数保持 None。
    """
    fields = {
        "minimizedAffinity": "affinity",
        "CNNscore": "cnn_score",
        "CNNaffinity": "cnn_affinity",
    }
    modes: list[GninaMode] = []
    current: dict[str, float | None] | None = None

    def finish(values: dict[str, float | None] | None) -> None:
        if values is None:
            return
        modes.append(
            GninaMode(
                affinity=values.get("affinity"),
                cnn_score=values.get("cnn_score"),
                cnn_affinity=values.get("cnn_affinity"),
            )
        )

    for raw_line in pdbqt_text.splitlines():
        line = raw_line.strip()
        if line.startswith("MODEL"):
            finish(current)
            current = {}
            continue
        if line.startswith("ENDMDL"):
            finish(current)
            current = None
            continue
        if not line.startswith("REMARK"):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        key = fields.get(parts[1])
        if key is None:
            continue
        if current is None:
            current = {}
        try:
            value = float(parts[2])
        except ValueError:
            value = None
        if value is not None and not math.isfinite(value):
            value = None
        current[key] = value
    finish(current)
    return modes


def ligand_efficiency(score: float, heavy_atoms: int) -> float | None:
    """LE = -ΔG / 重原子数；分数非有限或重原子为 0 时不给值。"""
    if heavy_atoms <= 0 or not math.isfinite(score):
        return None
    return round(-score / heavy_atoms, 3)


def score_health(
    scores: Sequence[float], warnings: Sequence[str] = ()
) -> dict[str, Any]:
    """一整批分数的健康读数。

    全零不作为失败判据：真实打分也可能接近零。它只说明这次结果需要复核，
    真正的前提错误由 `docking_setup` 在计算前拦住。
    """
    notes = [str(item) for item in warnings if str(item).strip()]
    values = sorted(float(value) for value in scores if math.isfinite(float(value)))
    if not values:
        return {
            "zero_score_count": 0,
            "score_min": None,
            "score_median": None,
            "score_max": None,
            "warnings": notes,
        }
    zero = sum(1 for value in values if abs(value) < 1e-3)
    middle = len(values) // 2
    median = (
        values[middle]
        if len(values) % 2
        else (values[middle - 1] + values[middle]) / 2
    )
    if zero == len(values):
        notes.append(
            f"degenerate_distribution：{len(values)} 个配体的最佳分数全部接近零。"
            "先核对受体、盒子与口袋是否落在同一处，再解释为不结合。"
        )
    elif zero >= max(3, len(values) // 2):
        notes.append(
            f"degenerate_distribution：{zero}/{len(values)} 个配体的最佳分数接近零。"
        )
    return {
        "zero_score_count": zero,
        "score_min": round(values[0], 3),
        "score_median": round(median, 3),
        "score_max": round(values[-1], 3),
        "warnings": notes,
    }


def best_pose_to_pdb(pose_pdbqt: Path, dest: Path) -> bool:
    """把 Vina 输出里的第一个 pose 转成 PDB。

    Meeko 的 `RDKitMolCreate` 用 PDBQT 里的 `REMARK SMILES` 重建键级；Vina 默认会
    保留这行。读不出来就返回 False，让上层记 `no_pdb`，不要吞成“没有位姿”。
    """
    from meeko import PDBQTMolecule, RDKitMolCreate
    from rdkit import Chem, rdBase

    for skip_typing in (True, False):
        try:
            with rdBase.BlockLogs():
                pdbqt_mol = PDBQTMolecule.from_file(
                    str(pose_pdbqt), skip_typing=skip_typing
                )
                molecules = RDKitMolCreate.from_pdbqt_mol(pdbqt_mol)
                if not molecules or molecules[0] is None:
                    continue
                mol = molecules[0]
                if mol.GetNumConformers() == 0:
                    continue
                block = Chem.MolToPDBBlock(mol, confId=0)
        except Exception:
            continue
        if "ATOM" not in block and "HETATM" not in block:
            continue
        try:
            products.write_text_atomic(dest, block)
        except OSError:
            return False
        return True
    return False


# ---------------------------------------------------------------------------
# 输入
# ---------------------------------------------------------------------------
def _meta_chains(entry: Any) -> tuple[str, ...]:
    raw = (getattr(entry, "meta", None) or {}).get("chains")
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(item).strip() for item in raw if str(item).strip())
    return ()


def _receptor_inputs(entry: Any) -> tuple[Path, Box]:
    meta = dict(entry.meta or {})
    if str(meta.get("stage") or "") != "prepared":
        raise ToolError(
            "受体还不处于 prepared 状态。先用 prepare_receptor 的 confirm=true 写盘，"
            "再把它拿来对接。"
        )
    directory = Path(entry.path) if entry.path is not None else None
    if directory is None or not directory.is_dir():
        raise ToolError("prepared 受体的产物目录不在了；重新跑 prepare_receptor。")
    name = str(meta.get("pdbqt_file") or "receptor.pdbqt")
    if Path(name).name != name:
        raise ToolError(f"受体 meta 里的 pdbqt_file 不是文件名：{name}")
    pdbqt = directory / name
    if not pdbqt.is_file():
        raise ToolError(f"受体的 PDBQT 不在：{pdbqt}；重新跑 prepare_receptor。")
    return pdbqt, read_box(directory, meta)


def _ligand_records(entry: Any) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """可对接的记录，外加「清单里有哪些 id」与「哪些 id 没有可用 PDBQT」。

    后两份名单是给 `only_ids` 用的：未知编号与「在库里但没准备好」是两种错误，
    不能混成一句「跳过」，否则模型会以为分子被跑过了。
    """
    meta = dict(entry.meta or {})
    if str(meta.get("stage") or "") != "prepared":
        raise ToolError(
            "配体集还不处于 prepared 状态。先跑 prepare_ligands（confirm=true），"
            "再把它的 handle 拿来对接。"
        )
    directory = Path(entry.path) if entry.path is not None else None
    if directory is None or not directory.is_dir():
        raise ToolError("prepared 配体集的产物目录不在了；重新跑 prepare_ligands。")
    manifest_path = directory / MANIFEST_FILE
    if not manifest_path.is_file():
        raise ToolError(f"配体集缺少 {MANIFEST_FILE}：{directory}")
    try:
        manifest = products.read_json(manifest_path)
    except (OSError, json.JSONDecodeError) as error:
        raise ToolError(f"读配体集 manifest 失败（{type(error).__name__}：{error}）") from error
    if str(manifest.get("stage") or "") != "prepared":
        raise ToolError("配体集的 manifest 不是 prepared 状态；重新跑 prepare_ligands。")

    root = directory.resolve()
    records: list[dict[str, Any]] = []
    known: list[str] = []
    unusable: list[str] = []
    for index, record in enumerate(manifest.get("records") or [], start=1):
        identifier = str(record.get("id") or f"LIG-{index:04d}")
        known.append(identifier)
        if str(record.get("status") or "") != "ok":
            unusable.append(identifier)
            continue
        relative = str(record.get("pdbqt") or "")
        if not relative:
            unusable.append(identifier)
            continue
        source = (root / relative).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            unusable.append(identifier)
            continue
        records.append(
            {
                "id": identifier,
                "name": str(record.get("name") or identifier),
                "smiles": str(record.get("smiles") or ""),
                "heavy_atoms": _as_int(record.get("heavy_atoms")),
                "quality_status": str(record.get("quality_status") or ""),
                "source": source,
            }
        )
    return records, {"known": known, "unusable": unusable}


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# 产物与报告
# ---------------------------------------------------------------------------
def _safe_name(identifier: str, used: set[str]) -> str:
    base = products.safe_stem(identifier or "ligand")
    candidate = base
    index = 2
    while candidate.lower() in used:
        candidate = f"{base}-{index}"
        index += 1
    used.add(candidate.lower())
    return candidate


def _relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _truncate_log(text: str) -> str:
    if len(text) <= MAX_LOG_CHARS:
        return text
    omitted = len(text) - 2 * LOG_KEEP_CHARS
    return (
        text[:LOG_KEEP_CHARS]
        + f"\n...（日志过长，中间省略 {omitted} 字符）...\n"
        + text[-LOG_KEEP_CHARS:]
    )


def _log_excerpt(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines[-20:])[:MAX_EXCERPT_CHARS]


def _failure(
    record: dict[str, Any],
    *,
    reason: str,
    detail: str,
    log_relative: str,
    log_text: str,
) -> dict[str, Any]:
    return {
        "id": record["id"],
        "reason": reason,
        "detail": detail[:500],
        "log": log_relative,
        "log_excerpt": _log_excerpt(log_text),
    }


def _failure_digest(failures: Sequence[dict[str, Any]]) -> str:
    if not failures:
        return ""
    lines = ["失败的："]
    for item in failures[:MAX_FAILURES_INLINE]:
        lines.append(f"  · {item['id']}：{item['reason']}：{item['detail']}")
    rest = len(failures) - MAX_FAILURES_INLINE
    if rest > 0:
        lines.append(f"  还有 {rest} 条，完整记录见 {MANIFEST_FILE}。")
    return "\n".join(lines)


def _dock_failure_kind(reason: str) -> str:
    """把单条失败归类，供连续错误熔断使用。

    引擎起不来、非正常退出码是环境问题；输出缺失或不可解析是工具问题；
    时限与资源问题单独一类，避免一个特别大的分子把整批判成环境坏了。
    """
    if reason == "engine_error":
        return "environment_error"
    if reason in ("no_output", "no_result"):
        return "tool_error"
    prefix = next(
        (item for item in ("vina_exit_", "gnina_exit_") if reason.startswith(item)), ""
    )
    if prefix:
        try:
            code = int(reason.removeprefix(prefix))
        except ValueError:
            return "tool_error"
        if code < 0 or code in (126, 127, 134, 139):
            return "environment_error"
        return "molecule_error"
    if reason == "timeout":
        return "resource_error"
    return "molecule_error"


async def _dock_one(
    plan: DockPlan,
    *,
    target: Path,
    timeout: float,
    gpu_env: Mapping[str, str] | None = None,
    cnn_scoring: str = DEFAULT_CNN_SCORING,
) -> DockOutcome:
    if plan.backend == "gnina":
        return await _dock_gnina(
            plan,
            target=target,
            timeout=timeout,
            gpu_env=gpu_env,
            cnn_scoring=cnn_scoring,
        )
    return await _dock_vina(plan, target=target, timeout=timeout)


async def _dock_vina(
    plan: DockPlan, *, target: Path, timeout: float
) -> DockOutcome:
    try:
        run = await run_vina(
            plan.argv, cwd=target, timeout=timeout, log_path=plan.log_path
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="engine_error",
                detail=f"起 Vina 失败（{type(error).__name__}：{error}）",
                log_relative=plan.log_relative,
                log_text="",
            ),
        )

    if run.timed_out:
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="timeout",
                detail=f"超过 {timeout:g} 秒，进程树已终止",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )
    if run.returncode != 0:
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason=f"vina_exit_{run.returncode}",
                detail=f"Vina 非零退出（{run.returncode}）",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )
    if not await asyncio.to_thread(plan.out_pdbqt.is_file):
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="no_output",
                detail=f"Vina 退出 0，但没有写出 {plan.out_pdbqt.name}",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )
    try:
        text = await asyncio.to_thread(
            plan.out_pdbqt.read_text, encoding="utf-8", errors="replace"
        )
    except OSError as error:
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="no_output",
                detail=f"读 Vina 输出失败（{type(error).__name__}：{error}）",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )

    modes = await asyncio.to_thread(parse_vina_results, text)
    if not modes or not math.isfinite(modes[0].score):
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="no_result",
                detail="Vina 输出里没有可解析的 REMARK VINA RESULT",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )

    best = modes[0]
    converted = await asyncio.to_thread(best_pose_to_pdb, plan.out_pdbqt, plan.pose_pdb)
    result = {
        "id": plan.record["id"],
        "name": plan.record["name"],
        "smiles": plan.record["smiles"],
        "heavy_atoms": plan.record["heavy_atoms"],
        "score": best.score,
        "rmsd_lb": best.rmsd_lb,
        "rmsd_ub": best.rmsd_ub,
        "ligand_efficiency": ligand_efficiency(best.score, plan.record["heavy_atoms"]),
        "modes": len(modes),
        "pose_pdbqt": plan.pose_pdbqt_relative,
        "pose_pdb": plan.pose_pdb_relative if converted else "",
        "log": plan.log_relative,
        "status": "ok" if converted else "no_pdb",
        "error": "" if converted else "最佳 pose 转不成 PDB",
    }
    failure = None
    if not converted:
        failure = _failure(
            plan.record,
            reason="no_pdb",
            detail="Vina 有分数，但最佳 pose 转不成 PDB（通常缺 REMARK SMILES）",
            log_relative=plan.log_relative,
            log_text=run.output,
        )
    return DockOutcome(plan.index, result=result, failure=failure)


async def _dock_gnina(
    plan: DockPlan,
    *,
    target: Path,
    timeout: float,
    gpu_env: Mapping[str, str] | None,
    cnn_scoring: str,
) -> DockOutcome:
    try:
        run = await run_gnina(
            plan.argv,
            cwd=target,
            timeout=timeout,
            log_path=plan.log_path,
            env=gpu_env,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="engine_error",
                detail=f"起 GNINA 失败（{type(error).__name__}：{error}）",
                log_relative=plan.log_relative,
                log_text="",
            ),
        )

    if run.timed_out:
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="timeout",
                detail=f"超过 {timeout:g} 秒，进程树已终止",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )
    if run.returncode != 0:
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason=f"gnina_exit_{run.returncode}",
                detail=f"GNINA 非零退出（{run.returncode}）",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )
    if not await asyncio.to_thread(plan.out_pdbqt.is_file):
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="no_output",
                detail=f"GNINA 退出 0，但没有写出 {plan.out_pdbqt.name}",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )
    try:
        text = await asyncio.to_thread(
            plan.out_pdbqt.read_text, encoding="utf-8", errors="replace"
        )
    except OSError as error:
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="no_output",
                detail=f"读 GNINA 输出失败（{type(error).__name__}：{error}）",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )

    modes = await asyncio.to_thread(parse_gnina_results, text)
    best = modes[0] if modes else None
    if best is None or best.affinity is None or not math.isfinite(best.affinity):
        return DockOutcome(
            plan.index,
            failure=_failure(
                plan.record,
                reason="no_result",
                detail="GNINA 输出里没有可解析的 minimizedAffinity",
                log_relative=plan.log_relative,
                log_text=run.output,
            ),
        )

    converted = await asyncio.to_thread(best_pose_to_pdb, plan.out_pdbqt, plan.pose_pdb)
    result = {
        "id": plan.record["id"],
        "name": plan.record["name"],
        "smiles": plan.record["smiles"],
        "heavy_atoms": plan.record["heavy_atoms"],
        "score": best.affinity,
        "rmsd_lb": None,
        "rmsd_ub": None,
        "minimized_affinity": best.affinity,
        "cnn_score": best.cnn_score,
        "cnn_affinity": best.cnn_affinity,
        "scoring": {
            "vina_score": best.affinity,
            "cnn_score": best.cnn_score,
            "cnn_scoring_mode": cnn_scoring,
        },
        "ligand_efficiency": ligand_efficiency(best.affinity, plan.record["heavy_atoms"]),
        "modes": len(modes),
        "pose_pdbqt": plan.pose_pdbqt_relative,
        "pose_pdb": plan.pose_pdb_relative if converted else "",
        "log": plan.log_relative,
        "status": "ok" if converted else "no_pdb",
        "error": "" if converted else "最佳 pose 转不成 PDB",
    }
    failure = None
    if not converted:
        failure = _failure(
            plan.record,
            reason="no_pdb",
            detail="GNINA 有分数，但最佳 pose 转不成 PDB（通常缺 REMARK SMILES）",
            log_relative=plan.log_relative,
            log_text=run.output,
        )
    return DockOutcome(plan.index, result=result, failure=failure)


def _render_docked(
    *,
    handle: str,
    reused: bool,
    target: Path,
    manifest: dict[str, Any],
) -> str:
    counts = manifest.get("counts") or {}
    results = manifest.get("results") or []
    failures = manifest.get("failures") or []
    box = (manifest.get("receptor") or {}).get("box") or {}
    engine = manifest.get("engine") or {}

    if reused:
        lines = [f"登记表里已有同一份：{handle}（未重复对接）。"]
    else:
        lines = [f"已对接 {counts.get('docked', 0)} 个配体，登记为 {handle}。"]

    scoring = str(engine.get("scoring") or "vina")
    forcefield = FORCEFIELD_LABELS.get(scoring, scoring)
    name = str(engine.get("name") or "vina")
    version = str(engine.get("version") or "unknown")
    # vina 的 `--version` 输出是 "AutoDock Vina v1.2.5"，名字已经在里面了，
    # 再拼一次会变成 "vina AutoDock Vina v1.2.5"。
    label = version if name.lower() in version.lower() else f"{name} {version}"
    center = box.get("center") or [0, 0, 0]
    size = box.get("size") or [0, 0, 0]
    lines.append(
        f"引擎：{label}（{forcefield} 力场）；"
        f"盒子中心 ({center[0]:g}, {center[1]:g}, {center[2]:g})，"
        f"边长 ({size[0]:g}, {size[1]:g}, {size[2]:g})。"
    )
    scheduling = manifest.get("scheduling") or {}
    execution = manifest.get("execution") or {}
    if int(scheduling.get("jobs") or 1) > 1:
        cpu_text = (
            "全部" if not scheduling.get("cpu_per_job") else str(scheduling.get("cpu_per_job"))
        )
        lines.append(
            f"并发：{scheduling.get('jobs')} 个 Vina，每个 {cpu_text} 核，"
            f"预算 {scheduling.get('cpu_budget')} 核。"
        )
    if name.lower() == "gnina":
        cnn_mode = str((manifest.get("scoring") or {}).get("cnn_scoring_mode") or "none")
        lines.append(
            f"执行：backend=gnina，设备 {execution.get('device') or 'cpu'}，"
            f"CPU 线程 {execution.get('cpu_threads') or '自动'}，"
            f"CNN 打分 {cnn_mode}。"
        )
        lines.append(
            f"分数是 {forcefield} 力场的 minimizedAffinity，**不能**和 Vina 后端的分数比较；"
            "CNNscore 与 CNNaffinity 是另一套量纲，也不能和 minimizedAffinity 互相替代或混排。"
        )
    else:
        lines.append(
            f"分数是 {forcefield} 的，**不能**和另外两种力场的分数比较；换力场等于换一套数，"
            "要整批重跑再比。"
        )
    lines.append(
        f"可打分 {counts.get('docked', 0)}、转出 PDB {counts.get('pdb', 0)}、"
        f"失败 {counts.get('failed', 0)}、未处理 {counts.get('remaining', 0)}；"
        f"本次选中 {counts.get('selected', counts.get('input', 0))} / "
        f"可用 {counts.get('input', 0)}。"
    )
    if counts.get("pose_pdb_exportable_rate") is not None:
        lines.append(
            f"位姿可导出 PDB 的比例 {counts['pose_pdb_exportable_rate']}；"
            "没有 PDB 的条目仍有分数，但按原子坐标复核时要先补导出。"
        )
    for note in (manifest.get("scientific") or {}).get("warnings") or ():
        lines.append(f"科学复核提示：{note}")
    quality_block = manifest.get("quality") or {}
    if quality_block and computation_quality.overall_status(quality_block) != "ok":
        lines.append(computation_quality.summary(quality_block))
    unusable_ids = manifest.get("unusable_ids") or []
    if unusable_ids:
        sample = "、".join(str(item) for item in unusable_ids[:8])
        lines.append(
            f"以下 {len(unusable_ids)} 个编号没有可用 PDBQT，本次没有跑：{sample}"
            + ("……" if len(unusable_ids) > 8 else "")
            + "；先用 prepare 修复，再用 only_ids 重跑。"
        )
    offset = int((manifest.get("params") or {}).get("offset") or 0)
    if offset:
        lines.append(f"本批从第 {offset + 1} 个配体开始（offset={offset}）。")
    if results:
        best = results[0]
        efficiency = best.get("ligand_efficiency")
        value = f"{efficiency:.2f}" if isinstance(efficiency, (int, float)) else "—"
        lines.append(
            f"最佳：{best['score']:.2f} kcal/mol（{best['id']}），配体效率 {value}。"
        )
    digest = _failure_digest(failures)
    if digest:
        lines.append(digest)
    if counts.get("not_attempted"):
        lines.append(
            f"另有 {counts['not_attempted']} 个因连续工具或环境错误没有提交；"
            "修好环境后用 only_ids 或同一 offset 重跑剩余部分。"
        )
    lines.append(f"产物目录：{target}")
    lines.append(f"下一步：write_run(receptor=..., docking={handle})。")
    return "\n".join(lines)


def _render_no_docked(
    *, target: Path, counts: dict[str, Any], failures: Sequence[dict[str, Any]]
) -> str:
    lines = [
        f"没有产生可用的对接结果：失败 {counts.get('failed', 0)}、"
        f"未处理 {counts.get('remaining', 0)}。"
    ]
    digest = _failure_digest(failures)
    if digest:
        lines.append(digest)
    if counts.get("not_attempted"):
        lines.append(
            f"另有 {counts['not_attempted']} 个因连续工具或环境错误没有提交；"
            "修好环境后用同一 offset 重跑剩余部分。"
        )
    lines.append(f"产物目录（未登记）：{target}")
    return "\n".join(lines)


def _docking_meta(manifest: dict[str, Any]) -> dict[str, Any]:
    meta = {
        "kind": "docking",
        "stage": "docking",
        "tool": "dock",
        "schema_version": manifest.get("schema_version", 1),
        "input_key": manifest.get("input_key") or "",
        "execution_index": manifest.get("execution_index", 1),
        "selected_ids": list(manifest.get("selected_ids") or []),
        "engine": manifest.get("engine") or {},
        "execution": manifest.get("execution") or {},
        "scoring_config": manifest.get("scoring") or {},
        "scheduling": manifest.get("scheduling") or {},
        "receptor": (manifest.get("receptor") or {}).get("handle") or "",
        "ligands": (manifest.get("ligands") or {}).get("handle") or "",
        "counts": manifest.get("counts") or {},
        "manifest": MANIFEST_FILE,
        "pose_dir": POSE_DIR,
    }
    if manifest.get("quality"):
        meta["quality"] = computation_quality.meta(manifest["quality"])
    return meta


def _docking_entry_complete(entry: Any) -> bool:
    """`manifest.json` + `params.json` 都在就算完整。

    `params.json` 只在一批至少有一条 Vina 结果之后才写，所以它同时是提交标记。
    这里**不要求**一定有 PDB：全部 pose 都转不出来时仍是一份有效的打分结果，
    `write_run` 会在需要位姿时明确失败，而不是让这里反复新建 artifact。
    """
    path = getattr(entry, "path", None)
    if path is None:
        return False
    directory = Path(path)
    if not directory.is_dir():
        return False
    return (directory / MANIFEST_FILE).is_file() and (directory / PARAMS_FILE).is_file()


def _register_docking(
    ledger: SessionLedger,
    *,
    target: Path,
    fingerprint: str,
    summary: str,
    manifest: dict[str, Any],
    receptor: ReceptorHandle,
    ligands: LigandSetHandle,
) -> tuple[str, bool]:
    existing = ledger.find(
        kind="artifact", fingerprint=fingerprint, include_archived=True
    )
    for candidate in existing:
        if str(candidate.meta.get("kind") or "") == "docking" and _docking_entry_complete(candidate):
            return str(candidate.handle), True
    entry = ledger.add(
        "artifact",
        path=target,
        summary=summary,
        fingerprint=fingerprint,
        parents=[receptor, ligands],
        meta=_docking_meta(manifest),
    )
    return str(entry.handle), False


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
def _int_argument(
    arguments: dict[str, Any], name: str, default: int, low: int, high: int
) -> int:
    value = arguments.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"参数 {name} 应当是整数")
    if not low <= value <= high:
        raise ToolError(f"参数 {name} 要在 {low} 到 {high} 之间（现在是 {value}）")
    return value


def _float_argument(
    arguments: dict[str, Any], name: str, default: float, low: float, high: float
) -> float:
    value = arguments.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"参数 {name} 应当是数字")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise ToolError(f"参数 {name} 要在 {low:g} 到 {high:g} 之间（现在是 {value}）")
    return number


def cpu_budget() -> int:
    """本机给对接用的 CPU 预算；其他程序占用的核心用环境变量扣掉。"""
    raw = os.environ.get(CPU_BUDGET_ENV)
    if raw is None or not raw.strip():
        return max(1, os.cpu_count() or 1)
    try:
        value = int(raw.strip())
    except ValueError:
        raise ToolError(f"{CPU_BUDGET_ENV} 应当是正整数（现在是 {raw!r}）") from None
    if value < 1:
        raise ToolError(f"{CPU_BUDGET_ENV} 应当是正整数（现在是 {value}）")
    return value


def _reserved_cores(scheduling: Scheduling) -> int:
    """这次执行要占住的核心数：jobs=1 且 cpu=0 时一个 Vina 吃满预算。"""
    per_job = scheduling.cpu_per_job or scheduling.cpu_budget
    return max(1, scheduling.effective_jobs * per_job)


def _reserve_cores(cores: int, scheduling: Scheduling) -> str:
    """并发额度只在进程内共享：单次调用内的 jobs × cpu 校验拦不住多个后台作业。"""
    reservation_id = f"dock_cpu:{os.getpid()}:{secrets.token_hex(6)}"
    try:
        PROCESS_BUDGET.reserve(
            "dock_cpu",
            cores,
            reservation_id,
            limit=scheduling.cpu_budget,
            reason="对接作业占用 CPU",
        )
    except BudgetExceeded as error:
        per_job = scheduling.cpu_per_job or error.limit
        raise ToolError(
            f"对接 CPU 预算已被其他作业占用：预算 {error.limit} 核，已用 {error.used} 核，"
            f"预留中 {error.reserved} 核，剩 {error.remaining} 核，本次要 {cores} 核"
            f"（jobs={scheduling.jobs}，每个 {per_job} 核）。"
            "等前面的作业结束再提交，或把 jobs 调小到剩余额度以内。"
        ) from None
    PROCESS_BUDGET.activate(reservation_id)
    return reservation_id


def _release_cores(reservation_id: str, outcome: str = "release") -> None:
    PROCESS_BUDGET.settle(reservation_id, outcome)


def _resolve_scheduling(params: DockParams, selected_count: int) -> Scheduling:
    budget = cpu_budget()
    requested = params.jobs
    if params.backend == "gnina" and requested != 1:
        raise ToolError("GNINA 后端固定 jobs=1，不支持同时跑多个进程。")
    if params.cpu > 0:
        cpu_per_job = params.cpu
    elif requested == 1:
        cpu_per_job = budget if params.backend == "gnina" else 0
    else:
        cpu_per_job = budget // requested
        if cpu_per_job < 1:
            raise ToolError(
                f"jobs={requested} 超过 CPU 预算 {budget}。降低 jobs，"
                f"或用 {CPU_BUDGET_ENV} 调高预算。"
            )
    if cpu_per_job > 0 and requested * cpu_per_job > budget:
        max_jobs = max(1, budget // cpu_per_job)
        max_cpu = max(1, budget // requested)
        raise ToolError(
            f"jobs × cpu = {requested} × {cpu_per_job} = {requested * cpu_per_job}，"
            f"超过 CPU 预算 {budget}。把 jobs 调到 {max_jobs} 以下，"
            f"或把 cpu 调到 {max_cpu} 以下，或用 {CPU_BUDGET_ENV} 调高预算。"
        )
    return Scheduling(
        jobs=requested,
        effective_jobs=min(requested, max(selected_count, 1)),
        cpu_per_job=cpu_per_job,
        cpu_budget=budget,
    )


def _scoring_argument(arguments: dict[str, Any]) -> str:
    """力场。写错**不回落**：三个力场的分数互不可比，猜错一个得到的是另一套数，
    而产物里看不出区别。"""
    value = arguments.get("scoring")
    if value is None:
        return DEFAULT_SCORING
    text = str(value).strip().lower()
    if text not in SCORINGS:
        raise ToolError(
            f"参数 scoring 只能是 {' / '.join(SCORINGS)}（现在是 {value!r}）。"
            "三者的分数不能互相比较。"
        )
    return text


def _backend_argument(arguments: dict[str, Any]) -> str:
    value = arguments.get("backend")
    if value is None:
        return DEFAULT_BACKEND
    text = str(value).strip().lower()
    if text not in BACKENDS:
        raise ToolError(f"参数 backend 只能是 {' / '.join(BACKENDS)}（现在是 {value!r}）")
    return text


def _device_argument(arguments: dict[str, Any]) -> str:
    value = arguments.get("device")
    if value is None:
        return DEFAULT_DEVICE
    text = str(value).strip().lower()
    if text not in DEVICES:
        raise ToolError(f"参数 device 只能是 {' / '.join(DEVICES)}（现在是 {value!r}）")
    return text


def _cnn_scoring_argument(arguments: dict[str, Any], backend: str) -> str:
    value = arguments.get("cnn_scoring")
    text = (
        DEFAULT_CNN_SCORING
        if value is None or str(value).strip() == ""
        else str(value).strip().lower()
    )
    if text not in CNN_SCORINGS:
        raise ToolError(
            f"参数 cnn_scoring 只能是 {' / '.join(CNN_SCORINGS)}（现在是 {value!r}）"
        )
    if backend == "vina" and text != DEFAULT_CNN_SCORING:
        raise ToolError(
            "cnn_scoring 只对 backend=gnina 有效；backend=vina 只接受默认值或省略。"
        )
    return text


def _id_argument(arguments: dict[str, Any], name: str) -> tuple[str, ...]:
    raw = arguments.get(name)
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        raise ToolError(f"参数 {name} 要写成编号清单（数组），例如 [\"LIG-001\"]")
    values: list[str] = []
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        if text not in values:
            values.append(text)
    return tuple(values)


def _dock_params(arguments: dict[str, Any]) -> DockParams:
    only_ids = _id_argument(arguments, "only_ids")
    exclude_ids = _id_argument(arguments, "exclude_ids")
    if only_ids and exclude_ids:
        raise ToolError(
            "only_ids 与 exclude_ids 只能给一个：前者只跑这些，后者跳过这些。"
            "两者同时给会让「跑哪些」自相矛盾。"
        )
    backend = _backend_argument(arguments)
    scoring = _scoring_argument(arguments)
    if backend == "gnina" and scoring == "ad4":
        raise ToolError(
            "GNINA 后端不支持 scoring=ad4；改用 vina 或 vinardo，"
            "或把 backend 设为 vina 走 autogrid4。"
        )
    device = _device_argument(arguments)
    if backend == "vina" and device == "cuda":
        raise ToolError(
            "backend=vina 只用 CPU，不能指定 device=cuda；"
            "要用 GPU 请改 backend=gnina，或把 device 设为 auto / cpu。"
        )
    jobs = _int_argument(arguments, "jobs", DEFAULT_JOBS, 1, MAX_JOBS)
    if backend == "gnina" and jobs != DEFAULT_JOBS:
        raise ToolError("GNINA 后端固定 jobs=1，不支持同时跑多个进程。")
    return DockParams(
        scoring=scoring,
        backend=backend,
        device=device,
        gpu_id=_int_argument(
            arguments, "gpu_id", DEFAULT_GPU_ID, 0, MAX_GPU_ID
        ),
        cnn_scoring=_cnn_scoring_argument(arguments, backend),
        exhaustiveness=_int_argument(
            arguments, "exhaustiveness", DEFAULT_EXHAUSTIVENESS, 1, MAX_EXHAUSTIVENESS
        ),
        num_modes=_int_argument(arguments, "num_modes", DEFAULT_NUM_MODES, 1, MAX_NUM_MODES),
        seed=_int_argument(arguments, "seed", DEFAULT_SEED, 0, 2_147_483_647),
        cpu=_int_argument(arguments, "cpu", DEFAULT_CPU, 0, MAX_CPU),
        jobs=jobs,
        energy_range=_float_argument(
            arguments, "energy_range", DEFAULT_ENERGY_RANGE, 0.1, 100.0
        ),
        limit=_int_argument(arguments, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT),
        offset=_int_argument(arguments, "offset", 0, 0, MAX_OFFSET),
        timeout=_float_argument(
            arguments, "timeout", DEFAULT_TIMEOUT, MIN_TIMEOUT, MAX_TIMEOUT
        ),
        only_ids=only_ids,
        exclude_ids=exclude_ids,
        force=bool(arguments.get("force")),
    )


def _unknown_ids(unknown: Sequence[str], known: Sequence[str]) -> str:
    sample = "、".join(str(item) for item in sorted(known)[:5])
    return (
        f"这些编号不在配体集里：{'、'.join(unknown)}。"
        f"可用示例：{sample or '（配体集是空的）'}；"
        "完整名单用 registry(handles=[配体集], detail=members)。"
    )


def _next_execution_index(root: Path, input_key: str) -> int:
    """同一输入已有几份完成产物，下一份就是第几版。只看清单里的 input_key，
    不看目录名：改名不影响「这是同一组输入」的判定。"""
    if not root.is_dir():
        return 1
    count = 0
    for directory in root.iterdir():
        if not directory.is_dir() or directory.name == ".locks":
            continue
        manifest = directory / MANIFEST_FILE
        if not manifest.is_file():
            continue
        try:
            data = products.read_json(manifest)
        except (OSError, json.JSONDecodeError):
            continue
        if str(data.get("input_key") or "") == input_key:
            count += 1
    return count + 1


def _reuse_existing_docking(
    root: Path, input_key: str, required: Sequence[str]
) -> Path | None:
    """已有同输入完成产物时直接返回它（取最新的一版）。

    目录名带参数指纹，`force` 的执行版本会多一个 `run_index`；只按目录名找不到
    非 force 的那一份。按清单里的 `input_key` 找，换过执行版本也还是同一组输入。
    """
    if not root.is_dir():
        return None
    candidates: list[Path] = []
    for directory in root.iterdir():
        if not directory.is_dir() or directory.name == ".locks":
            continue
        if not products.has_product(directory, required):
            continue
        manifest = directory / MANIFEST_FILE
        try:
            data = products.read_json(manifest)
        except (OSError, json.JSONDecodeError):
            continue
        if str(data.get("input_key") or "") == input_key:
            candidates.append(directory)
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path / MANIFEST_FILE).stat().st_mtime)


def _lock_key(arguments: dict[str, Any]) -> str | None:
    """同一组输入落到同一把锁上；参数本身写错时不加锁，交给 run 报错。

    键里带的是规范化后的参数而不是模型给的原始字典：省略默认值与显式写出默认值
    是同一次计算，不该排在两把锁后面。
    """
    try:
        params = _dock_params(arguments)
    except ToolError:
        return None
    payload = {
        "receptor": str(arguments.get("receptor") or "").strip(),
        "ligands": str(arguments.get("ligands") or "").strip(),
        "params": params.cache_dict(),
        "only_ids": list(params.only_ids),
        "exclude_ids": list(params.exclude_ids),
        "force": params.force,
    }
    return fingerprint_parts(payload, length=24)


def _lock_path(key: str) -> Path:
    return dockings_dir() / ".locks" / f"{key}.lock"


def _try_acquire_lock(path: Path, *, stale_after: float) -> bool:
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            age = time.time() - path.stat().st_mtime
        except FileNotFoundError:
            return False
        if age > stale_after:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        return False
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    finally:
        os.close(fd)
    return True


def _release_lock(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


@asynccontextmanager
async def _input_lock(key: str, *, timeout: float = 1800.0):
    """同一输入同时只让一个调用算，其余等着它写完再复用。

    锁是占位文件（`O_CREAT|O_EXCL`），进程崩溃留下的陈旧锁按修改时间清掉；
    等待用 `asyncio.sleep`，不占住事件循环。
    """
    path = _lock_path(key)
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        if await asyncio.to_thread(_try_acquire_lock, path, stale_after=timeout * 2):
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(key)
        await asyncio.sleep(0.1)
    try:
        yield path
    finally:
        await asyncio.to_thread(_release_lock, path)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class DockTool(Tool):
    """把已准备的受体与配体交给 AutoDock Vina。"""

    spec = ToolSpec(
        name="dock",
        description=(
            "已准备的受体和一组配体，对出来哪个位姿最可信？\n"
            "输入：receptor 与 ligands 必须来自准备产物；backend 选 vina（默认）或 gnina；scoring 选 vina（默认）、vinardo 或 ad4；limit 与 offset 分批，jobs 控制 Vina 并发，only_ids 或 exclude_ids 收窄编号。\n"
            "输出：对接产物（位姿、分数与结果表），分数越低越好，登记成 artifact；background=true 立即返回作业编号。\n"
            "边界：Vina、GNINA 与不同力场的分数互不可比，不跨受体或盒子比较，不混排；gnina 可用 GPU（device、gpu_id），CNN 分数另记；ad4 需要 autogrid4 且盒子边长不超过 40 埃；参数由用户定；后台作业用 job 查看、取消或续跑。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "receptor": {
                    "type": "string",
                    "description": "已准备的受体 handle，例如 receptor#2；不要传原始结构",
                },
                "ligands": {
                    "type": "string",
                    "description": "已准备的配体集 handle，例如 ligandset#3；不要传原始配体集",
                },
                "backend": {
                    "type": "string",
                    "enum": list(BACKENDS),
                    "description": "对接引擎，默认 vina；gnina 支持 GPU 与 CNN 打分",
                },
                "scoring": {
                    "type": "string",
                    "enum": list(SCORINGS),
                    "description": "力场，默认 vina；vinardo 是改良版；ad4 需 autogrid4。不同力场分数不可比",
                },
                "device": {
                    "type": "string",
                    "enum": list(DEVICES),
                    "description": "设备，默认 auto；vina 只能用 auto/cpu；gnina 自动选 GPU 或 CPU",
                },
                "gpu_id": {
                    "type": "integer",
                    "description": "gnina 用哪张卡，默认 0，范围 0–15；同一卡独占执行",
                },
                "cnn_scoring": {
                    "type": "string",
                    "enum": list(CNN_SCORINGS),
                    "description": "gnina 的 CNN 打分模式，默认 rescore；vina 只接受默认值或省略",
                },
                "exhaustiveness": {
                    "type": "integer",
                    "description": f"搜索强度，默认 {DEFAULT_EXHAUSTIVENESS}，范围 1–{MAX_EXHAUSTIVENESS}",
                },
                "num_modes": {
                    "type": "integer",
                    "description": f"每个配体最多保留的位姿数，默认 {DEFAULT_NUM_MODES}，范围 1–{MAX_NUM_MODES}",
                },
                "seed": {
                    "type": "integer",
                    "description": f"随机种子，默认 {DEFAULT_SEED}；0 为随机",
                },
                "cpu": {
                    "type": "integer",
                    "description": (
                        f"每个任务的 CPU 线程数，默认 {DEFAULT_CPU}；vina jobs=1 时用全部，"
                        f"范围 0–{MAX_CPU}，受 {CPU_BUDGET_ENV} 约束"
                    ),
                },
                "jobs": {
                    "type": "integer",
                    "description": (
                        f"同时运行的 Vina 进程数，默认 {DEFAULT_JOBS}，范围 1–{MAX_JOBS}；"
                        f"GNINA 固定 1；总线程受 {CPU_BUDGET_ENV} 约束"
                    ),
                },
                "energy_range": {
                    "type": "number",
                    "description": (
                        f"保留位姿的能量窗口 kcal/mol，默认 {DEFAULT_ENERGY_RANGE:g}，"
                        "范围 0.1–100；GNINA 不使用"
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": f"本批最多对接几个配体，默认 {DEFAULT_LIMIT}，上限 {MAX_LIMIT}",
                },
                "offset": {
                    "type": "integer",
                    "description": "从第几个配体开始（按配体集顺序），默认 0",
                },
                "only_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "只对接这些编号，与 exclude_ids 二选一；未知编号报错",
                },
                "exclude_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "跳过这些编号，与 only_ids 二选一；未知编号报错",
                },
                "force": {
                    "type": "boolean",
                    "description": "true 时忽略已有同输入产物新建执行版本；默认 false 复用",
                },
                "timeout": {
                    "type": "number",
                    "description": (
                        f"单条超时秒数，默认 {DEFAULT_TIMEOUT:g}，"
                        f"范围 {MIN_TIMEOUT:g}–{MAX_TIMEOUT:g}；只跳过该配体"
                    ),
                },
                "background": {
                    "type": "boolean",
                    "description": "true 时立即返回作业编号，进度用 job 查看",
                },
            },
            "required": ["receptor", "ligands"],
            "additionalProperties": False,
        },
    )
    primary_argument = "receptor"
    # 换一份配体库重跑是两次不同的调用：只按受体命名会让后一条覆盖前一条。
    evidence_key = ("ligands",)
    context_argument = "ledger"

    async def execute(self, arguments: dict[str, Any], **kwargs: Any) -> ToolResult:
        """同一输入的并发调用只算一次：先拿锁，算完的后来者直接复用产物。

        后台提交不拿这把锁：真正跑的任务还会以同样的参数再进来一次，那时才需要
        锁；提交这一步只写作业记录，先去重再排队，否则会等正在跑的那一份空转。
        """
        if arguments.get("background"):
            return await super().execute(arguments, **kwargs)
        key = _lock_key(arguments)
        if key is None:
            return await super().execute(arguments, **kwargs)
        try:
            async with _input_lock(key):
                return await super().execute(arguments, **kwargs)
        except TimeoutError:
            return ToolResult(
                output=(
                    "同一输入正在对接，等待其完成超时。过一会儿再调用会直接复用其结果；"
                    "确认要另起一次执行时带 force=true。"
                ),
                failed=True,
            )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：dock 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        try:
            require_chem()
        except ToolError as error:
            return error.as_result()

        raw_receptor = str(arguments.get("receptor") or "").strip()
        raw_ligands = str(arguments.get("ligands") or "").strip()
        if not raw_receptor:
            return ToolResult(
                output="缺少参数 receptor。先 registry 看清有哪份已准备的受体。",
                failed=True,
            )
        if not raw_ligands:
            return ToolResult(
                output="缺少参数 ligands。先 registry 看清有哪份已准备的配体集。",
                failed=True,
            )
        try:
            receptor_entry = ledger.get(raw_receptor)
            expect_handle(receptor_entry, ReceptorHandle, "receptor")
            ligand_entry = ledger.get(raw_ligands)
            expect_handle(ligand_entry, LigandSetHandle, "ligands")
        except Exception as error:
            return ToolResult(output=str(error), failed=True)

        try:
            params = _dock_params(arguments)
        except ToolError as error:
            return error.as_result()

        try:
            if params.backend == "gnina":
                binary = await asyncio.to_thread(resolve_gnina)
                version = binary.version or await gnina_version(binary.path)
            else:
                binary = await asyncio.to_thread(resolve_vina)
                version = binary.version or await vina_version(binary.path)
        except ToolError as error:
            return error.as_result()

        try:
            if params.backend == "gnina":
                resolved_device = await asyncio.to_thread(
                    compute_device.resolve_device, params.device, params.gpu_id
                )
            else:
                resolved_device = "cpu"
        except compute_device.DeviceError as error:
            return ToolResult(output=str(error), failed=True)
        cnn_mode = params.cnn_scoring if params.backend == "gnina" else "none"

        try:
            receptor_pdbqt, box = await asyncio.to_thread(_receptor_inputs, receptor_entry)
            records, inventory = await asyncio.to_thread(_ligand_records, ligand_entry)
        except ToolError as error:
            return error.as_result()
        except OSError as error:
            return ToolResult(
                output=f"读对接输入失败（{type(error).__name__}：{error}）", failed=True
            )
        try:
            receptor_text = await asyncio.to_thread(
                receptor_pdbqt.read_text, encoding="utf-8", errors="replace"
            )
        except OSError as error:
            return ToolResult(
                output=f"读取受体 PDBQT 失败（{type(error).__name__}：{error}）",
                failed=True,
            )
        # 盒子与受体必须在同一处。空网格交给 Vina 也会返回一堆接近零的分数，
        # 看起来像「分子都不结合」，实际上是计算前提错了。
        setup_issues = await asyncio.to_thread(
            docking_setup.validate_dock,
            receptor_text,
            box=(box.center, box.size),
            chains_kept=_meta_chains(receptor_entry),
        )
        denied = [item.message for item in setup_issues if item.severity == "deny"]
        if denied:
            return ToolResult(output="；".join(denied), failed=True)
        setup_warnings = tuple(
            item.message for item in setup_issues if item.severity != "deny"
        )
        if not records:
            return ToolResult(
                output=(
                    "配体集里没有可对接的记录：prepare_ligands 的产物里 status 全是失败，"
                    "或者 PDBQT 文件都不在了。重新跑 prepare_ligands。"
                ),
                failed=True,
            )

        if arguments.get("background"):
            return await jobs.submit(
                self,
                arguments,
                kind="dock",
                fingerprint=(
                    f"{receptor_entry.fingerprint or raw_receptor}"
                    f"|{ligand_entry.fingerprint or raw_ligands}"
                ),
                inputs={
                    "receptor": raw_receptor,
                    "receptor_fingerprint": str(receptor_entry.fingerprint or ""),
                    "ligands": raw_ligands,
                    "ligands_fingerprint": str(ligand_entry.fingerprint or ""),
                },
            )

        known = set(inventory["known"])
        unusable = inventory["unusable"]
        available = len(records)
        narrowed = records
        not_usable: list[str] = []
        if params.only_ids:
            unknown = [item for item in params.only_ids if item not in known]
            if unknown:
                return ToolResult(
                    output=_unknown_ids(unknown, inventory["known"]), failed=True
                )
            wanted = set(params.only_ids)
            narrowed = [record for record in records if record["id"] in wanted]
            not_usable = [item for item in params.only_ids if item in set(unusable)]
        elif params.exclude_ids:
            unknown = [item for item in params.exclude_ids if item not in known]
            if unknown:
                return ToolResult(
                    output=_unknown_ids(unknown, inventory["known"]), failed=True
                )
            dropped = set(params.exclude_ids)
            narrowed = [record for record in records if record["id"] not in dropped]

        requested = len(narrowed)
        selected = narrowed[params.offset : params.offset + params.limit]
        remaining = max(requested - params.offset - len(selected), 0)
        if not selected:
            if not narrowed:
                return ToolResult(
                    output=(
                        "指定的编号里没有可用 PDBQT："
                        + "、".join(not_usable or params.only_ids)
                        + "。先用 registry(detail=members, status=failed) 看原因，"
                        "再由 prepare 修复后重跑。"
                    ),
                    failed=True,
                )
            return ToolResult(
                output=(
                    f"offset={params.offset} 已经越过末尾：可对接的配体一共 {requested} 个，"
                    f"从第 {params.offset + 1} 个开始没有可用的。"
                ),
                failed=True,
            )

        try:
            scheduling = _resolve_scheduling(params, len(selected))
        except ToolError as error:
            return error.as_result()
        effective_params = replace(
            params,
            cpu=scheduling.cpu_per_job,
            device=resolved_device,
            cnn_scoring=cnn_mode,
        )

        # AD4 要先有亲和力图。放在这里而不是 run 的开头：图只依赖「受体 + 盒子 + 这一批
        # 配体的原子类型」，所以要先知道 selected 才谈得上复用。
        grid_prefix: Path | None = None
        if params.backend == "vina" and params.scoring == "ad4":
            oversized = [edge for edge in box.size if edge > AD4_MAX_BOX_EDGE]
            if oversized:
                return ToolResult(
                    output=(
                        f"AD4 的盒子边长上限是 {AD4_MAX_BOX_EDGE:g} Å，现在是 "
                        f"({box.size[0]:g}, {box.size[1]:g}, {box.size[2]:g})。"
                        "图的代价是边长的三次方：26 Å 的盒子 autogrid 要 5.5 秒、16 MB，"
                        "39 Å 要 17 秒、50 MB，再往上就是分钟级与 GB 级。"
                        "缩小盒子，或改用 scoring=vina / vinardo"
                        "（它们不需要图，盒子可以到 Vina 的 126 Å）。"
                    ),
                    failed=True,
                )
            try:
                autogrid = await asyncio.to_thread(resolve_autogrid)
                ligand_types: list[str] = []

                def _ligand_types() -> list[str]:
                    found: list[str] = []
                    for record in selected:
                        for name in pdbqt_types(record["source"]):
                            if name not in found:
                                found.append(name)
                    return found

                ligand_types = await asyncio.to_thread(_ligand_types)
                if not ligand_types:
                    return ToolResult(
                        output=(
                            "配体的 PDBQT 里读不出原子类型（第 77–78 列为空）。"
                            "重新跑 prepare_ligands。"
                        ),
                        failed=True,
                    )
                grid_prefix, grid_reused = await prepare_grids(
                    autogrid=autogrid,
                    receptor_pdbqt=receptor_pdbqt,
                    box=box,
                    ligand_types=ligand_types,
                    cache_key={
                        "receptor_fingerprint": str(receptor_entry.fingerprint or ""),
                        "center": [round(item, 3) for item in box.center],
                        "size": [round(item, 3) for item in box.size],
                        "ligand_types": sorted(ligand_types),
                        "spacing": GRID_SPACING,
                    },
                )
            except ToolError as error:
                return error.as_result()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                return ToolResult(
                    output=f"算 AD4 亲和力图失败（{type(error).__name__}：{error}）",
                    failed=True,
                )

        engine_cache: dict[str, Any] = {
            "name": params.backend,
            "version": version,
            "scoring": params.scoring,
        }
        if params.backend == "gnina":
            engine_cache["cnn_scoring"] = cnn_mode
            engine_cache["cnn_weights"] = GNINA_DEFAULT_CNN_WEIGHTS
        cache_params: dict[str, Any] = {
            "receptor_fingerprint": str(receptor_entry.fingerprint or ""),
            "ligandset_fingerprint": str(ligand_entry.fingerprint or ""),
            "box": {
                "center": [round(item, 3) for item in box.center],
                "size": [round(item, 3) for item in box.size],
            },
            "engine": engine_cache,
            "selected_ids": [record["id"] for record in selected],
            **effective_params.cache_dict(),
        }
        input_key = "sha256:" + fingerprint_parts(cache_params, length=64)
        stem = products.safe_stem(
            f"{Path(receptor_entry.path).name}-{Path(ligand_entry.path).name}-docking"
        )
        execution_index = 1
        if params.force:
            execution_index = await asyncio.to_thread(
                _next_execution_index, dockings_dir(), input_key
            )
            cache_params = {**cache_params, "run_index": execution_index}
        required = (MANIFEST_FILE, PARAMS_FILE)
        existing: Path | None = None
        if not params.force:
            try:
                existing = await asyncio.to_thread(
                    _reuse_existing_docking, dockings_dir(), input_key, required
                )
            except OSError:
                existing = None
        if existing is not None:
            target, content_reused = existing, True
        else:
            try:
                target, content_reused = await asyncio.to_thread(
                    products.content_dir,
                    dockings_dir(),
                    stem,
                    cache_params,
                    required,
                )
            except OSError as error:
                return ToolResult(
                    output=f"对接产物目录失败（{type(error).__name__}：{error}）", failed=True
                )

        if content_reused:
            try:
                manifest = await asyncio.to_thread(
                    products.read_json, target / MANIFEST_FILE
                )
            except (OSError, json.JSONDecodeError) as error:
                return ToolResult(
                    output=f"复用旧产物时读 {MANIFEST_FILE} 失败（{type(error).__name__}：{error}）",
                    failed=True,
                )
            fingerprint = await asyncio.to_thread(fingerprint_path, target)
            handle, ledger_reused = await asyncio.to_thread(
                _register_docking,
                ledger,
                target=target,
                fingerprint=fingerprint,
                summary=_docking_summary(manifest),
                manifest=manifest,
                receptor=receptor_entry.handle,
                ligands=ligand_entry.handle,
            )
            return ToolResult(
                output=_render_docked(
                    handle=handle, reused=ledger_reused, target=target, manifest=manifest
                ),
                meta=_docking_meta_result(manifest, handle, fingerprint, ledger_reused),
            )

        def _make_dirs() -> None:
            target.mkdir(parents=True, exist_ok=True)
            (target / POSE_DIR).mkdir(parents=True, exist_ok=True)
            (target / LOG_DIR).mkdir(parents=True, exist_ok=True)

        await asyncio.to_thread(_make_dirs)
        used_names: set[str] = set()
        plans: list[DockPlan] = []
        for index, record in enumerate(selected):
            safe_name = _safe_name(record["id"], used_names)
            out_pdbqt = target / POSE_DIR / f"{safe_name}_out.pdbqt"
            pose_pdb = target / POSE_DIR / f"{safe_name}.pdb"
            log_path = target / LOG_DIR / f"{safe_name}.log"
            if effective_params.backend == "gnina":
                argv = build_gnina_command(
                    binary.path,
                    receptor_pdbqt,
                    record["source"],
                    out_pdbqt,
                    box,
                    effective_params,
                )
            else:
                argv = build_command(
                    binary.path,
                    receptor_pdbqt,
                    record["source"],
                    out_pdbqt,
                    box,
                    effective_params,
                    maps=str(grid_prefix) if grid_prefix is not None else "",
                )
            plans.append(
                DockPlan(
                    index=index,
                    record=record,
                    out_pdbqt=out_pdbqt,
                    pose_pdb=pose_pdb,
                    log_path=log_path,
                    log_relative=_relative(target, log_path),
                    pose_pdbqt_relative=_relative(target, out_pdbqt),
                    pose_pdb_relative=_relative(target, pose_pdb),
                    argv=tuple(argv),
                    backend=effective_params.backend,
                )
            )

        outcomes: list[DockOutcome] = []
        progress = {"done": 0, "docked": 0, "failed": 0, "current": set()}
        progress_path = target / PROGRESS_FILE
        partial_path = target / "manifest.partial.json"
        selected_ids = [record["id"] for record in selected]
        breaker = {"consecutive": 0, "paused": False, "kind": ""}

        progress_wake = asyncio.Event()
        progress_stop = False

        def _progress_snapshot() -> tuple[
            dict[str, Any], dict[str, Any], str, dict[str, Any] | None
        ]:
            now = time.time()
            current = sorted(progress["current"])
            payload = {
                "total": len(plans),
                "done": progress["done"],
                "docked": progress["docked"],
                "failed": progress["failed"],
                "current": current,
                "updated_at": now,
            }
            finished_ids = {str(item.result["id"]) for item in outcomes if item.result}
            finished_ids.update(
                str(item.failure["id"]) for item in outcomes if item.failure
            )
            remaining_ids = [item for item in selected_ids if item not in finished_ids]
            partial = {
                "kind": "docking",
                "input_key": input_key,
                "selected_ids": selected_ids,
                "results": [item.result for item in outcomes if item.result],
                "failures": [item.failure for item in outcomes if item.failure],
                "updated_at": now,
            }
            job_id = jobs.current_job_id()
            job_progress = (
                {
                    "total": len(plans),
                    "done": progress["done"],
                    "docked": progress["docked"],
                    "failed": progress["failed"],
                    "current": current,
                    "selected_ids": selected_ids,
                    "completed_ids": sorted(finished_ids),
                    "remaining_ids": remaining_ids,
                    "failures": [
                        {
                            "id": item.failure.get("id"),
                            "reason": item.failure.get("reason"),
                            "detail": item.failure.get("detail"),
                            "log": item.failure.get("log"),
                            "log_excerpt": str(
                                item.failure.get("log_excerpt") or ""
                            )[:400],
                        }
                        for item in outcomes
                        if item.failure
                    ][:20],
                }
                if job_id
                else None
            )
            return payload, partial, job_id, job_progress

        def _flush_progress(
            payload: dict[str, Any],
            partial: dict[str, Any],
            job_id: str,
            job_progress: dict[str, Any] | None,
        ) -> None:
            try:
                products.write_json_atomic(progress_path, payload)
            except OSError:
                # 进度是旁路信息；写不下不该把已经跑完的对接整批丢掉。
                pass
            try:
                products.write_json_atomic(partial_path, partial)
            except OSError:
                pass
            if job_id and job_progress is not None:
                jobs.update_job(job_id, progress=job_progress)

        async def progress_loop() -> None:
            while True:
                await progress_wake.wait()
                while True:
                    progress_wake.clear()
                    payload, partial, job_id, job_progress = _progress_snapshot()
                    await asyncio.to_thread(
                        _flush_progress, payload, partial, job_id, job_progress
                    )
                    if not progress_wake.is_set():
                        break
                if progress_stop:
                    return

        progress_wake.set()
        queue: asyncio.Queue[DockPlan] = asyncio.Queue()
        for plan in sorted(
            plans,
            key=lambda item: (-int(item.record.get("heavy_atoms") or 0), item.index),
        ):
            queue.put_nowait(plan)

        gpu_env: Mapping[str, str] | None = None

        async def worker() -> None:
            while not breaker["paused"]:
                try:
                    plan = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                progress["current"].add(plan.record["id"])
                progress_wake.set()
                try:
                    outcome = await _dock_one(
                        plan,
                        target=target,
                        timeout=params.timeout,
                        gpu_env=gpu_env,
                        cnn_scoring=cnn_mode,
                    )
                finally:
                    progress["current"].discard(plan.record["id"])
                outcomes.append(outcome)
                progress["done"] += 1
                if outcome.result is not None:
                    progress["docked"] += 1
                    breaker["consecutive"] = 0
                if outcome.failure is not None:
                    progress["failed"] += 1
                    kind = _dock_failure_kind(str(outcome.failure.get("reason") or ""))
                    if kind in DOCK_BREAKER_KINDS:
                        breaker["consecutive"] += 1
                        breaker["kind"] = kind
                    else:
                        breaker["consecutive"] = 0
                    if breaker["consecutive"] >= DOCK_BREAKER_THRESHOLD:
                        breaker["paused"] = True
                progress_wake.set()

        gpu_lease: compute_lease.GpuLease | None = None
        if params.backend == "gnina" and resolved_device == "cuda":
            try:
                gpu_lease = await compute_lease.acquire(
                    params.gpu_id,
                    purpose="docking_gnina",
                    timeout=params.timeout,
                )
            except (compute_lease.LeaseError, compute_device.DeviceError) as error:
                return ToolResult(output=str(error), failed=True)
            gpu_env = gpu_lease.env
        reserved = _reserved_cores(scheduling)
        progress_task: asyncio.Task[None] | None = None
        outcome = "release"
        try:
            try:
                reservation_id = _reserve_cores(reserved, scheduling)
            except ToolError as error:
                return error.as_result()
            progress_wake.set()
            progress_task = asyncio.create_task(progress_loop())
            try:
                workers = [
                    asyncio.create_task(worker())
                    for _ in range(min(scheduling.effective_jobs, len(plans)))
                ]
                try:
                    await asyncio.gather(*workers)
                    outcome = "commit"
                except asyncio.CancelledError:
                    for task in workers:
                        task.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                    progress_task.cancel()
                    await asyncio.gather(progress_task, return_exceptions=True)
                    raise
                except Exception:
                    for task in workers:
                        task.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                    progress_task.cancel()
                    await asyncio.gather(progress_task, return_exceptions=True)
                    raise
            finally:
                _release_cores(reservation_id, outcome)
        finally:
            if gpu_lease is not None:
                gpu_lease.release()
        progress["current"].clear()
        progress_wake.set()
        progress_stop = True
        if progress_task is not None:
            await progress_task

        not_attempted: list[dict[str, Any]] = []
        while not queue.empty():
            plan = queue.get_nowait()
            not_attempted.append(
                {
                    "id": plan.record["id"],
                    "reason": "not_attempted",
                    "detail": "批次因连续工具或环境错误暂停，本配体没有提交",
                    "log": plan.log_relative,
                }
            )
        not_attempted.sort(key=lambda item: str(item["id"]))

        outcomes.sort(key=lambda item: item.index)
        results = [item.result for item in outcomes if item.result is not None]
        failures = [item.failure for item in outcomes if item.failure is not None]

        results.sort(key=lambda item: (item["score"], item["id"]))
        for index, item in enumerate(results, start=1):
            item["rank"] = index
        best_score = results[0]["score"] if results else None
        pdb_count = sum(1 for item in results if item["status"] == "ok")
        degraded = sum(
            1 for record in selected if record.get("quality_status") == "degraded"
        )
        scientific = score_health(
            [item["score"] for item in results], setup_warnings
        )
        counts: dict[str, Any] = {
            "input": available,
            "selected": len(selected),
            "docked": len(results),
            "pdb": pdb_count,
            "failed": len(failures),
            "degraded": degraded,
            "remaining": remaining,
            "best_score": best_score,
            "zero_scores": scientific["zero_score_count"],
            "pose_pdb_exportable_rate": (
                round(pdb_count / len(results), 4) if results else 0.0
            ),
        }
        if not_usable:
            counts["unusable"] = len(not_usable)
        if not_attempted:
            counts["not_attempted"] = len(not_attempted)
            counts["paused"] = True
            if breaker["kind"] == "environment_error":
                counts["environment_blocked"] = True

        if not results:
            return ToolResult(
                output=_render_no_docked(
                    target=target, counts=counts, failures=failures
                ),
                failed=True,
            )
        hard_failures = [
            item for item in failures
            if str(item.get("reason") or "") != "no_pdb"
        ]
        input_issues: list[str] = []
        if not str(receptor_entry.fingerprint or ""):
            input_issues.append("受体指纹未记录。")
        if not str(ligand_entry.fingerprint or ""):
            input_issues.append("配体集指纹未记录。")
        if degraded:
            input_issues.append(f"{degraded} 个配体在准备时有降级。")
        if not_usable:
            input_issues.append(f"{len(not_usable)} 个配体没有可用 PDBQT。")
        if not str(box.source or ""):
            input_issues.append("盒子来源未记录。")
        execution_issues: list[str] = []
        if hard_failures:
            execution_issues.append(f"{len(hard_failures)} 个配体执行失败。")
        if remaining:
            execution_issues.append(f"{remaining} 个配体未处理。")
        no_pdb = len(results) - pdb_count
        result_issues: list[str] = []
        if no_pdb:
            result_issues.append(f"{no_pdb} 个最佳位姿转不出 PDB。")
        quality_block = computation_quality.block(
            input_status="warn" if input_issues else "ok",
            input_issues=input_issues,
            execution_status="warn" if execution_issues else "ok",
            execution_issues=execution_issues,
            result_status="warn" if result_issues else "ok",
            result_issues=result_issues,
            scope=(
                (
                    "GNINA "
                    if params.backend == "gnina"
                    else ""
                )
                + f"{FORCEFIELD_LABELS.get(params.scoring, params.scoring)} 力场下的对接结果；"
                "同一受体与盒子内可比"
            ),
            limits=computation_quality.scope_limits(
                "docking", configuration=("rigid_receptor", "single_conformation")
            ),
        )
        diagnostics = {
            "score_min": scientific["score_min"],
            "score_median": scientific["score_median"],
            "score_max": scientific["score_max"],
            "zero_scores": scientific["zero_score_count"],
            "pose_pdb_exportable_rate": counts["pose_pdb_exportable_rate"],
        }
        protocol = computation_quality.protocol_signature(
            method="docking",
            engine=params.backend,
            engine_version=version,
            receptor_fingerprint=str(receptor_entry.fingerprint or ""),
            pocket_or_box={
                "center": list(box.center),
                "size": list(box.size),
                "source": box.source,
            },
            scoring_function=params.scoring,
            model_fingerprint=(
                GNINA_DEFAULT_CNN_WEIGHTS if params.backend == "gnina" else ""
            ),
            parameter_fingerprint=fingerprint_parts(cache_params, length=16),
        )
        provenance = computation_quality.provenance(
            parent_handles=[str(receptor_entry.handle), str(ligand_entry.handle)],
            input_fingerprints=[
                str(receptor_entry.fingerprint or ""),
                str(ligand_entry.fingerprint or ""),
            ],
            shared_receptor_refs=[str(receptor_entry.fingerprint or "")],
        )
        engine_meta: dict[str, Any] = {
            "name": params.backend,
            "binary": binary.path,
            "version": version,
            "scoring": params.scoring,
            **(
                {"cnn_scoring": cnn_mode, "cnn_weights": GNINA_DEFAULT_CNN_WEIGHTS}
                if params.backend == "gnina"
                else {}
            ),
            **(
                {"maps": str(grid_prefix.parent), "grid_reused": grid_reused}
                if grid_prefix is not None
                else {}
            ),
        }
        use_gpu = params.backend == "gnina" and resolved_device == "cuda"
        execution_meta: dict[str, Any] = {
            "backend": params.backend,
            "device": f"cuda:{params.gpu_id}" if use_gpu else resolved_device,
            "requested_device": params.device,
            "gpu_id": params.gpu_id if use_gpu else None,
            "cpu_threads": scheduling.cpu_per_job if scheduling.cpu_per_job > 0 else None,
            "jobs": scheduling.jobs,
        }
        scoring_meta: dict[str, Any] = {
            "engine": params.backend,
            "forcefield": params.scoring,
            "score_field": (
                "minimizedAffinity" if params.backend == "gnina" else "VINA RESULT"
            ),
            "score_direction": "lower_is_better",
            "cnn_scoring_mode": cnn_mode,
        }
        if params.backend == "gnina":
            scoring_meta["cnn_score_direction"] = "higher_is_better"

        manifest = {
            "schema_version": 1,
            "kind": "docking",
            "stage": "docking",
            "tool": "dock",
            "input_key": input_key,
            "execution_index": execution_index,
            "selected_ids": [record["id"] for record in selected],
            "unusable_ids": list(not_usable),
            "engine": engine_meta,
            "execution": execution_meta,
            "scoring": scoring_meta,
            "receptor": {
                "handle": str(receptor_entry.handle),
                "fingerprint": str(receptor_entry.fingerprint or ""),
                "box": {
                    "center": [round(item, 3) for item in box.center],
                    "size": [round(item, 3) for item in box.size],
                    "source": box.source,
                },
            },
            "ligands": {
                "handle": str(ligand_entry.handle),
                "fingerprint": str(ligand_entry.fingerprint or ""),
                "requested": available,
                "used": len(selected),
            },
            "params": params.as_dict(),
            "scheduling": scheduling.as_dict(),
            "params_fingerprint": fingerprint_parts(cache_params, length=16),
            "counts": counts,
            "scientific": scientific,
            "protocol": protocol,
            "provenance": provenance,
            "quality": quality_block,
            "diagnostics": diagnostics,
            "results": results,
            "failures": failures,
            "not_attempted": not_attempted,
        }
        def _write_manifest() -> None:
            try:
                products.write_json_atomic(target / MANIFEST_FILE, manifest)
                # 最后写：缺它说明上一次写在中间崩了，不能当完整产物复用。
                products.write_json_atomic(target / PARAMS_FILE, cache_params)
            except OSError as error:
                raise ToolError(
                    f"写对接产物失败（{type(error).__name__}：{error}）"
                ) from error

        try:
            await asyncio.to_thread(_write_manifest)
        except ToolError as error:
            return error.as_result()

        fingerprint = await asyncio.to_thread(fingerprint_path, target)
        handle, ledger_reused = await asyncio.to_thread(
            _register_docking,
            ledger,
            target=target,
            fingerprint=fingerprint,
            summary=_docking_summary(manifest),
            manifest=manifest,
            receptor=receptor_entry.handle,
            ligands=ligand_entry.handle,
        )
        return ToolResult(
            output=_render_docked(
                handle=handle, reused=ledger_reused, target=target, manifest=manifest
            ),
            meta=_docking_meta_result(manifest, handle, fingerprint, ledger_reused),
        )


def _docking_summary(manifest: dict[str, Any]) -> str:
    counts = manifest.get("counts") or {}
    engine = manifest.get("engine") or {}
    scoring = str(engine.get("scoring") or "vina")
    label = FORCEFIELD_LABELS.get(scoring, scoring)
    if str(engine.get("name") or "vina").lower() == "gnina":
        label = f"GNINA {label}"
    best = counts.get("best_score")
    if isinstance(best, (int, float)):
        return (
            f"对接产物（{label}）· {counts.get('docked', 0)} 个结果 · "
            f"最佳 {best:.2f} kcal/mol"
        )
    return f"对接产物（{label}）· {counts.get('docked', 0)} 个结果"


def _docking_meta_result(
    manifest: dict[str, Any], handle: str, fingerprint: str, reused: bool
) -> dict[str, Any]:
    counts = manifest.get("counts") or {}
    engine = manifest.get("engine") or {}
    execution = manifest.get("execution") or {}
    meta = {
        "handle": handle,
        "fingerprint": fingerprint,
        "input_key": manifest.get("input_key") or "",
        "execution_index": manifest.get("execution_index", 1),
        "backend": str(
            execution.get("backend") or engine.get("name") or "vina"
        ),
        "device": str(execution.get("device") or "cpu"),
        "cnn_scoring": str(
            (manifest.get("scoring") or {}).get("cnn_scoring_mode") or "none"
        ),
        "scoring": str(engine.get("scoring") or "vina"),
        "docked": counts.get("docked", 0),
        "pdb": counts.get("pdb", 0),
        "failed": counts.get("failed", 0),
        "degraded": counts.get("degraded", 0),
        "best_score": counts.get("best_score"),
        "remaining": counts.get("remaining", 0),
        "reused": reused,
    }
    if counts.get("paused"):
        meta["paused"] = True
    if counts.get("not_attempted"):
        meta["not_attempted"] = counts["not_attempted"]
    if counts.get("environment_blocked"):
        meta["environment_blocked"] = True
    if manifest.get("quality"):
        meta["quality"] = computation_quality.meta(manifest["quality"])
    return meta


def domain_tools() -> list[Tool]:
    """这组模块登记的全部工具。"""
    return [DockTool()]


if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
