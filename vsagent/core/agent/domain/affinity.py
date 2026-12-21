"""VCrossFormer 亲和力打分：读已准备的受体与配体，跑 models/DTA/virtual_screen.py，登记成 artifact。

这个模块是领域工具里**第二个调用外部进程**的（第一个是 docking 的 Vina），规矩照抄：

- 用 `create_subprocess_exec`，参数数组化，绝不拼 shell；
- 超时/取消都杀整棵进程树；
- 单条失败不中断整批，原因逐条写进 manifest 并回灌。

与 dock 的三处关键差异，改之前先看清楚：

1. **方向相反**：dock 是 kcal/mol，越低越好；这里是 pK，**越高越好**。跨工具比较没有意义。
2. **外部进程是一个 Python 解释器**，不是单个二进制。torch/dgl 装在主环境里，
   由子进程加载；主仓一行都不 import——否则应用起不来，exe 也会被 PyInstaller 拖进 2GB 依赖。
3. **口袋要现截**：模型训练用的是「配体 10 Å 内的残基」，不是整个受体。受体产物里的
   `box.txt` 给中心，`models/DTA/utils/pocket.py` 按半径截出残基再建图。
"""

from __future__ import annotations

import asyncio
import csv
import functools
import json
import math
import os
import statistics
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from vsagent.core.agent.state.ledger import (
    ArtifactHandle,
    LigandSetHandle,
    ReceptorHandle,
    SessionLedger,
    expect_handle,
    fingerprint_parts,
    fingerprint_path,
)
from ..compute import device as compute_device
from ..compute import lease as compute_lease
from ..compute import manager as compute_manager
from ..tools import (
    DependencyError,
    Tool,
    ToolError,
    ToolResult,
    ToolSpec,
)
from . import computation_quality, products
from .docking import read_box

PYTHON_ENV = "VSA_DTA_PYTHON"
ROOT_ENV = "VSA_DTA_ROOT"

INSTALL_HINT = (
    "亲和力打分要用 models/DTA 里的 VCrossFormer；torch、dgl 以及训练与推理依赖已作为"
    "核心依赖装进主环境，不需要单独的 Python 环境。\n"
    "  uv pip install --python .venv/bin/python --index-strategy unsafe-best-match "
    "-r requirements.txt\n"
    "把模型代码与权重放到仓根 models/DTA（结构与权重目录见 models/DTA/README.md）；"
    f"放在别处时用 {ROOT_ENV} 指向 DTA 目录。{PYTHON_ENV} 只作调试时指定解释器的覆盖项。\n"
    "torch 必须是 2.2.x：dgl 2.1.0 的 graphbolt 库按 torch 次版本号命名。\n"
    "GPU：Blackwell（sm_120）需要 torch 2.7 以上 + cu128，而 DGL 2.1 的 graphbolt "
    "与 torch 2.7 不兼容；换 GPU 前先用 tools/check_gpu.py 确认。"
)

AFF_UNITS = ("Kd", "Ki", "IC50")
DEFAULT_AFF_UNIT = "Ki"

DEFAULT_RADIUS = 10.0
MIN_RADIUS = 3.0
MAX_RADIUS = 20.0

DEFAULT_LIMIT = 50
MAX_LIMIT = 500

DEFAULT_TIMEOUT = 900.0
MIN_TIMEOUT = 60.0
MAX_TIMEOUT = 7200.0

MANIFEST_FILE = "manifest.json"
PARAMS_FILE = products.PARAMS_FILE
SCORES_FILE = "scores.csv"
TASKS_FILE = "tasks.json"
LOG_DIR = "logs"
RUN_LOG = "run.log"

MAX_RESULTS_INLINE = 10
MAX_FAILURES_INLINE = 5
LOG_EXCERPT_LINES = 20


# ---------------------------------------------------------------------------
# 外部环境与路径
# ---------------------------------------------------------------------------
def dta_root_candidates() -> list[Path]:
    """DTA 目录的候选位置，按优先级排列。

    源码运行时仓根与当前目录都可能；打包之后 `__file__` 指向 `/tmp/_MEI...`，
    所以先看 exe 所在目录。安装时把 `models/DTA` 放在 exe 旁边，模型代码与权重
    都不进包。
    """
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "models" / "DTA")
    else:
        candidates.append(Path(__file__).resolve().parents[4] / "models" / "DTA")
    candidates.append(Path.cwd() / "models" / "DTA")
    return candidates


def default_dta_root() -> Path:
    """第一个候选位置。真正的查找在 `dta_root()` 里做。"""
    return dta_root_candidates()[0]


def dta_root() -> Path:
    """DTA 子项目的根。顺序：`VSA_DTA_ROOT` → exe 旁 → 仓根 → 当前目录。"""
    raw = os.environ.get(ROOT_ENV, "").strip()
    if raw:
        candidates = [Path(raw).expanduser()]
    else:
        candidates = dta_root_candidates()
    for candidate in candidates:
        if (candidate / "virtual_screen.py").is_file():
            return candidate
    tried = "、".join(str(item) for item in candidates)
    raise DependencyError(f"找不到 DTA/virtual_screen.py。试过：{tried}。{INSTALL_HINT}")


def dta_python() -> str:
    """跑模型用的解释器。默认就是当前主环境，不再单独建 DTA 虚拟环境。

    显式设了环境变量却不可用就直接失败，不静默回退。打包后 `sys.executable` 是
    exe 本身，不能当 Python 解释器，改找 exe 旁边的 `.venv/bin/python`。
    """
    raw = os.environ.get(PYTHON_ENV, "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise DependencyError(f"{PYTHON_ENV} 指向的文件不存在：{path}。{INSTALL_HINT}")
        return str(path)

    if not getattr(sys, "frozen", False):
        return sys.executable

    candidates = [
        Path(sys.executable).resolve().parent / ".venv" / "bin" / "python",
        Path.cwd() / ".venv" / "bin" / "python",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    tried = "、".join(str(item) for item in candidates)
    raise DependencyError(
        f"打包后的程序没有找到主环境的 Python 解释器（试过 {tried}）。"
        f"用 {PYTHON_ENV} 指向主环境解释器。{INSTALL_HINT}"
    )


def dta_readiness() -> tuple[bool, str]:
    """环境能不能用，给盘点报告的一行。

    只看路径，不导入 torch：调用它的角色可能每一步都要问一次。
    """
    try:
        root = dta_root()
        python = dta_python()
    except ToolError as error:
        return False, str(error)
    weights = Path(
        os.environ.get("VSA_DTA_WEIGHTS", "").strip() or (root / "weights")
    ).expanduser()
    for name in ("esm2_t33_650M_UR50D", "ChemBERTa-77M-MTR"):
        if not (weights / name).is_dir():
            return False, f"权重缺 {weights / name}"
    return True, f"{root}（{python}，权重 {weights}）"


@functools.lru_cache(maxsize=4)
def cuda_probe(python: str) -> tuple[bool, str]:
    """问 DTA 解释器自己的 torch 能不能用 CUDA。

    主仓不能加载 torch；这层子进程是唯一能知道 DTA 环境的办法。
    """
    code = (
        "import json, torch;"
        "print(json.dumps({'version': torch.__version__,"
        " 'cuda': torch.version.cuda,"
        " 'available': bool(torch.cuda.is_available()),"
        " 'count': torch.cuda.device_count() if torch.cuda.is_available() else 0}))"
    )
    try:
        completed = subprocess.run(
            [python, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=compute_manager.external_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"{type(error).__name__}: {error}"
    if completed.returncode != 0:
        tail = "\n".join((completed.stderr or completed.stdout).splitlines()[-5:])
        return False, tail
    try:
        payload = json.loads((completed.stdout or "").strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as error:
        return False, f"读不出 torch 探测结果：{error}"
    available = bool(payload.get("available"))
    detail = (
        f"torch {payload.get('version')} / CUDA {payload.get('cuda') or '—'}"
        f" / device_count {payload.get('count', 0)}"
    )
    return available, detail


def scorings_dir() -> Path:
    """打分产物的根。测试替换它，避免写用户家目录。"""
    return Path.home() / ".vsagent" / "affinity"


# ---------------------------------------------------------------------------
# 跑一次批量打分
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BatchRun:
    """一次子进程的结果。与 `docking.VinaRun` 同构。"""

    argv: tuple[str, ...]
    returncode: int
    output: str
    timed_out: bool
    log_path: Path


async def run_batch(argv: Sequence[str], *, cwd: Path, timeout: float,
                    log_path: Path, env: dict[str, str] | None = None) -> BatchRun:
    """跑一次 virtual_screen.py。超时/取消都终止整棵进程树。"""
    outcome = await compute_manager.run_command(
        argv, cwd=cwd, timeout=timeout, log_path=log_path, env=env
    )
    return BatchRun(
        argv=outcome.argv,
        returncode=outcome.returncode,
        output=outcome.output,
        timed_out=outcome.timed_out,
        log_path=outcome.log_path,
    )


def _log_excerpt(text: str, limit: int = LOG_EXCERPT_LINES) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return "\n".join(lines[-limit:])


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ScoreParams:
    """一次打分请求的参数。"""

    aff_unit: str = DEFAULT_AFF_UNIT
    pocket_radius: float = DEFAULT_RADIUS
    limit: int = DEFAULT_LIMIT
    timeout: float = DEFAULT_TIMEOUT
    device: str = "auto"
    gpu_id: int = 0
    offset: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "aff_unit": self.aff_unit,
            "pocket_radius": self.pocket_radius,
            "limit": self.limit,
            "offset": self.offset,
            "timeout": self.timeout,
            "device": self.device,
        }


def _number_argument(arguments: dict[str, Any], name: str, default: float,
                     minimum: float, maximum: float) -> float:
    raw = arguments.get(name)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ToolError(f"参数 {name} 应当是数字，收到 {raw!r}")
    value = float(raw)
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ToolError(f"参数 {name} 要在 {minimum:g} 到 {maximum:g} 之间（现在是 {raw}）")
    return value


def _int_argument(arguments: dict[str, Any], name: str, default: int,
                  minimum: int, maximum: int) -> int:
    raw = arguments.get(name)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ToolError(f"参数 {name} 应当是整数，收到 {raw!r}")
    if not minimum <= raw <= maximum:
        raise ToolError(f"参数 {name} 要在 {minimum} 到 {maximum} 之间（现在是 {raw}）")
    return raw


def _params(arguments: dict[str, Any]) -> ScoreParams:
    unit = str(arguments.get("aff_unit") or DEFAULT_AFF_UNIT).strip()
    if unit not in AFF_UNITS:
        raise ToolError(f"aff_unit 只能是 {'、'.join(AFF_UNITS)}，收到 {unit!r}")
    device = str(arguments.get("device") or "auto").strip().lower()
    if device not in ("auto", "cpu", "cuda"):
        raise ToolError(f"device 只能是 auto / cpu / cuda，收到 {device!r}")
    return ScoreParams(
        aff_unit=unit,
        pocket_radius=_number_argument(arguments, "pocket_radius", DEFAULT_RADIUS,
                                       MIN_RADIUS, MAX_RADIUS),
        offset=_int_argument(arguments, "offset", 0, 0, 2**63 - 1),
        limit=_int_argument(arguments, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT),
        timeout=_number_argument(arguments, "timeout", DEFAULT_TIMEOUT,
                                 MIN_TIMEOUT, MAX_TIMEOUT),
        device=device,
        gpu_id=_int_argument(arguments, "gpu_id", 0, 0, 15),
    )


# ---------------------------------------------------------------------------
# 输入：受体与配体
# ---------------------------------------------------------------------------
def _receptor_inputs(entry: Any) -> tuple[Path, tuple[float, float, float]]:
    """从 prepared 受体条目里取 (receptor.pdb, 口袋中心)。"""
    meta = dict(entry.meta or {})
    if str(meta.get("stage") or "") != "prepared":
        raise ToolError(
            "受体还不处于 prepared 状态。先用 prepare_receptor 的 confirm=true 写盘，"
            "再拿它来打分。")
    directory = Path(entry.path) if entry.path is not None else None
    if directory is None or not directory.is_dir():
        raise ToolError("prepared 受体的产物目录不在了；重新跑 prepare_receptor。")

    name = str(meta.get("pdb_file") or "receptor.pdb")
    if Path(name).name != name:                       # 防目录穿越
        raise ToolError(f"受体 meta 里的 pdb_file 不是文件名：{name}")
    pdb = directory / name
    if not pdb.is_file():
        raise ToolError(f"受体的 PDB 不在：{pdb}；重新跑 prepare_receptor。")

    box = read_box(directory, meta)
    return pdb, box.center


def _model_inputs(
    ledger: SessionLedger, raw: Any
) -> tuple[Any, Path | None, Path | None]:
    """解析可选参数 `model`：返回 (模型条目, 推理配置, 训练时的口袋)。

    微调出来的模型必须用它**自己**那两份文件：`config.infer.yaml` 指向微调出来的
    checkpoint（训练配置指向的是基座权重，拿错就是「微调前后完全一致」），
    `pocket.pdb` 是训练时截的那一份（换口袋模型见到的输入与训练不一致）。
    """
    text = str(raw or "").strip()
    if not text:
        return None, None, None
    entry = ledger.get(text)
    if str(entry.meta.get("kind") or "") != "model":
        raise ToolError(
            f"{entry.handle} 不是模型（kind={entry.meta.get('kind')!r}）。"
            "用 registry kind=artifact 找 fit_affinity 登记的那一条。"
        )
    config = Path(str(entry.meta.get("config") or ""))
    pocket = Path(str(entry.meta.get("pocket") or ""))
    if not config.is_file():
        raise ToolError(f"模型的推理配置不在了：{config}。重新跑 fit_affinity。")
    if not pocket.is_file():
        raise ToolError(f"模型训练时的口袋不在了：{pocket}。重新跑 fit_affinity。")
    return entry, config, pocket


def _ligand_records(entry: Any) -> tuple[str, list[dict[str, str]]]:
    """返回 (来源种类, [{id, path, smiles}])。

    两种来源都只取「成功」的条目，且路径必须落在产物目录内。
    """
    meta = dict(entry.meta or {})
    root = Path(entry.path) if entry.path is not None else None
    if root is None or not root.is_dir():
        raise ToolError(f"{entry.handle} 的产物目录不在了；重新跑上游工具。")

    if str(meta.get("kind") or "") == "docking":
        return "docking", _docking_records(root)

    if isinstance(entry.handle, LigandSetHandle):
        if str(meta.get("stage") or "") != "prepared":
            raise ToolError(
                "配体集还不处于 prepared 状态。先用 prepare_ligands 准备（打分要 3D 坐标，"
                "原始配体集只有 SMILES），或改成传 dock 的产物。")
        return "ligandset", _prepared_records(root)

    raise ToolError(
        f"{entry.handle} 不能用来打分：要 prepared 的配体集，或 dock 的产物。")


def _prepared_records(root: Path) -> list[dict[str, str]]:
    manifest = products.read_json(root / "manifest.json")
    records = []
    for record in manifest.get("records") or []:
        if str(record.get("status") or "") != "ok":
            continue
        relative = str(record.get("pdbqt") or "")
        source = (root / relative).resolve()
        if not relative or not source.is_relative_to(root) or not source.is_file():
            continue
        records.append({
            "id": str(record.get("id") or source.stem),
            "path": str(source),
            "smiles": str(record.get("smiles") or ""),
        })
    return records


def _docking_records(root: Path) -> list[dict[str, str]]:
    manifest = products.read_json(root / "manifest.json")
    records = []
    for result in manifest.get("results") or []:
        if str(result.get("status") or "") != "ok":
            continue
        relative = str(result.get("pose_pdbqt") or "")
        source = (root / relative).resolve()
        if not relative or not source.is_relative_to(root) or not source.is_file():
            continue
        records.append({
            "id": str(result.get("id") or source.stem),
            "path": str(source),
            "smiles": str(result.get("smiles") or ""),
        })
    return records


# ---------------------------------------------------------------------------
# 结果
# ---------------------------------------------------------------------------
def read_scores(path: Path) -> list[dict[str, Any]]:
    """读 scores.csv；pK 不是有限数的行跳过（模型给出了 NaN 就等于没算出来）。"""
    rows: list[dict[str, Any]] = []
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            try:
                pk = float(row.get("predicted_pK") or "nan")
            except ValueError:
                continue
            if not math.isfinite(pk):
                continue
            rows.append({
                "id": str(row.get("ligand_name") or ""),
                "smiles": str(row.get("smiles") or ""),
                "pk": pk,
                "nM": _float_or_none(row.get("predicted_value_nM")),
                "unit": str(row.get("predicted_unit") or ""),
            })
    rows.sort(key=lambda item: item["pk"], reverse=True)
    return rows


def _float_or_none(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def parse_summary(output: str) -> dict[str, int]:
    """从 stdout 的 `SUMMARY {...}` 行取计数；没有就返回空字典。"""
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("SUMMARY "):
            continue
        try:
            payload = json.loads(stripped[len("SUMMARY "):])
        except json.JSONDecodeError:
            return {}
        if not isinstance(payload, dict):
            return {}
        counts = {}
        for key in ("input", "scored", "failed"):
            value = payload.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                counts[key] = value
        return counts
    return {}


def parse_errors(output: str) -> list[dict[str, str]]:
    """`ERROR <id>: <原因>` 逐条收集，最多留 50 条。"""
    failures = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped.startswith("ERROR "):
            continue
        body = stripped[len("ERROR "):]
        identifier, _, detail = body.partition(":")
        failures.append({"id": identifier.strip(), "detail": detail.strip()[:300]})
        if len(failures) >= 50:
            break
    return failures


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------
def _render_scored(*, handle: str, reused: bool, target: Path, manifest: dict[str, Any]) -> str:
    counts = manifest.get("counts") or {}
    results = manifest.get("results") or []
    failures = manifest.get("failures") or []
    pocket = manifest.get("pocket") or {}
    params = manifest.get("params") or {}

    lines = []
    if results:
        best = results[0]
        nm = best.get("nM")
        nm_text = f"，约 {nm:.1f} nM" if isinstance(nm, (int, float)) else ""
        lines.append(
            f"结论：{counts.get('scored', 0)} 个配体已打分，最佳 pK {best['pk']:.2f}"
            f"（{best['id']}{nm_text}），登记为 {handle}。")
    else:
        lines.append(f"结论：没有配体打分成功（{counts.get('input', 0)} 个全部失败），"
                     f"产物仍留在 {target}。")

    lines.append(
        f"方向：pK 越高越好（结合越强），与 dock 的 kcal/mol 相反；"
        f"只能在同一受体、同一 aff_unit（{params.get('aff_unit')}）下比较。")
    lines.append(
        f"口袋：中心 {tuple(pocket.get('center') or ())}，半径 {pocket.get('radius')} Å，"
        f"{pocket.get('residues', 0)} 个残基。")
    model = manifest.get("model") or {}
    training = model.get("training") or {}
    if training:
        span = training.get("pchembl") or []
        span_text = (
            f"，pK {span[0]:.2f}–{span[1]:.2f}" if len(span) == 2 else ""
        )
        lines.append(
            f"模型：{model.get('handle')}，训练 {training.get('unique', 0)} 个化合物、"
            f"{training.get('scaffolds', 0)} 个骨架{span_text}，"
            f"单位 {params.get('aff_unit')}。"
        )
    else:
        lines.append(f"模型：{model.get('handle')}，未记录训练规模。")
    page = manifest.get("counts") or {}
    if "offset" in page:
        lines.append(
            f"可评分记录 {page['requested']} 条，本页起点 {page['offset']}，"
            f"后续 {page['remaining']} 条，next_offset={page['next_offset']}。"
        )
    for warning in (manifest.get("applicability") or {}).get("warnings") or []:
        lines.append(f"适用性：{warning}")
    quality_block = manifest.get("quality") or {}
    if quality_block and computation_quality.overall_status(quality_block) != "ok":
        lines.append(computation_quality.summary(quality_block))
    lines.append(
        f"计数：输入 {counts.get('input', 0)}、成功 {counts.get('scored', 0)}、"
        f"失败 {counts.get('failed', 0)}。")

    if results:
        lines.append(f"排行（前 {min(len(results), MAX_RESULTS_INLINE)} 名）：")
        for index, item in enumerate(results[:MAX_RESULTS_INLINE], start=1):
            nm = item.get("nM")
            nm_text = f"（{nm:.1f} nM）" if isinstance(nm, (int, float)) else ""
            lines.append(f"  {index}. {item['id']}  pK {item['pk']:.2f}{nm_text}")

    if failures:
        lines.append(f"失败（前 {min(len(failures), MAX_FAILURES_INLINE)} 条）：")
        for item in failures[:MAX_FAILURES_INLINE]:
            lines.append(f"  - {item.get('id')}: {item.get('detail')}")
        if len(failures) > MAX_FAILURES_INLINE:
            lines.append(f"  …（共 {len(failures)} 条，完整列表见 {target / MANIFEST_FILE}）")

    lines.append(f"产物：{target}（{'复用已有结果' if reused else '本次新算'}）")
    return "\n".join(lines)


def _summary_text(manifest: dict[str, Any], handle: str) -> str:
    counts = manifest.get("counts") or {}
    return (f"亲和力打分 {handle}：{counts.get('scored', 0)}/{counts.get('input', 0)} 成功")


def _affinity_meta(manifest: dict[str, Any]) -> dict[str, Any]:
    """artifact 的 meta 是导出层认它的唯一凭据。"""
    meta = {
        "kind": "affinity",
        "stage": "affinity",
        "tool": "score_affinity",
        "engine": manifest.get("engine") or {},
        "receptor": (manifest.get("receptor") or {}).get("handle") or "",
        "ligands": (manifest.get("ligands") or {}).get("handle") or "",
        "model": (manifest.get("model") or {}).get("handle") or "",
        "training": (manifest.get("model") or {}).get("training") or {},
        "counts": manifest.get("counts") or {},
        "manifest": MANIFEST_FILE,
        "scores": SCORES_FILE,
    }
    if manifest.get("quality"):
        meta["quality"] = computation_quality.meta(manifest["quality"])
    return meta


def _register_affinity(ledger, *, target, fingerprint, summary, manifest,
                       receptor, ligands):
    existing = ledger.find(kind="artifact", fingerprint=fingerprint, include_archived=True)
    for candidate in existing:
        if str(candidate.meta.get("kind") or "") == "affinity" and _entry_complete(candidate):
            return str(candidate.handle), True
    entry = ledger.add(
        "artifact",
        path=target,
        summary=summary,
        fingerprint=fingerprint,
        parents=[receptor, ligands],
        meta=_affinity_meta(manifest),
    )
    return str(entry.handle), False


def _entry_complete(entry: Any) -> bool:
    path = entry.path
    if path is None:
        return False
    return (Path(path) / MANIFEST_FILE).is_file() and (Path(path) / PARAMS_FILE).is_file()


def _meta_result(manifest, handle, fingerprint, ledger_reused) -> dict[str, Any]:
    counts = manifest.get("counts") or {}
    results = manifest.get("results") or []
    meta = {
        "handle": handle,
        "fingerprint": fingerprint,
        "reused": ledger_reused,
        "input": counts.get("input", 0),
        "scored": counts.get("scored", 0),
        "failed": counts.get("failed", 0),
        "next_offset": counts.get("next_offset"),
        "remaining": counts.get("remaining"),
        "best_pk": results[0]["pk"] if results else None,
        "best_id": results[0]["id"] if results else "",
        "aff_unit": (manifest.get("params") or {}).get("aff_unit"),
        "training": (manifest.get("model") or {}).get("training") or {},
        "kind": "affinity",
    }
    if manifest.get("quality"):
        meta["quality"] = computation_quality.meta(manifest["quality"])
    return meta


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class ScoreAffinityTool(Tool):
    """用 VCrossFormer 给已准备的受体-配体对打亲和力分。"""

    spec = ToolSpec(
        name="score_affinity",
        description=(
            "这批配体的结合亲和力大概是多少？\n"
            "输入：receptor 与 ligands 填准备产物；model 填 fit_affinity 的产物；aff_unit 默认 Ki。\n"
            "输出：预测表（pK），分数越高越好（pK 越大结合越强），登记成 artifact。\n"
            "边界：受体与 aff_unit 必须与训练一致，不一致直接拒绝；与 dock 的 kcal/mol 方向相反，不能跨受体、跨口袋、跨模型比较；pK 是预测值，不是实验值；外推弱，结论要报样本量与训练范围；亲和力运行使用主环境的 torch 与 dgl。"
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
                    "description": (
                        "已准备的配体集 handle（ligandset#3），或 dock 的产物 handle"
                        "（artifact#4，此时按对接姿势打分）"
                    ),
                },
                "aff_unit": {
                    "type": "string",
                    "enum": list(AFF_UNITS),
                    "description": f"条件单位，默认 {DEFAULT_AFF_UNIT}；它会影响预测值",
                },
                "pocket_radius": {
                    "type": "number",
                    "description": (
                        f"口袋半径（埃），默认 {DEFAULT_RADIUS:g}，范围 "
                        f"{MIN_RADIUS:g}–{MAX_RADIUS:g}；以受体盒子的中心为球心截残基"
                    ),
                },
                "offset": {
                    "type": "integer", "minimum": 0,
                    "description": "可评分记录的起点，从 0 开始，同一输入续用 next_offset",
                },
                "limit": {
                    "type": "integer",
                    "description": f"本次最多打多少个配体，默认 {DEFAULT_LIMIT}，上限 {MAX_LIMIT}",
                },
                "timeout": {
                    "type": "number",
                    "description": f"整批超时秒数，默认 {DEFAULT_TIMEOUT:g}，范围 {MIN_TIMEOUT:g}–{MAX_TIMEOUT:g}",
                },
                "device": {
                    "type": "string",
                    "enum": ["auto", "cpu", "cuda"],
                    "description": "推理设备，默认 auto（有 GPU 用 GPU，否则 CPU）",
                },
                "gpu_id": {
                    "type": "integer",
                    "description": "cuda 时用哪张卡，默认 0；同一张卡同一时刻只跑一个 GPU 任务",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "必填：fit_affinity 产出的模型 artifact（kind=model）。"
                        "用它自己的权重与口袋打分。先微调再推理，零样本不进入流程"
                    ),
                },
            },
            "required": ["receptor", "ligands", "model"],
            "additionalProperties": False,
        },
    )
    primary_argument = "receptor"
    # 打分是一次「受体 × 配体集」的调用：换配体集重跑要算另一条证据。
    evidence_key = ("ligands",)
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：score_affinity 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )

        # 缺参在这里再拦一次：`Tool.execute` 只管注入，必填校验在循环层的
        # `argument_error` 里；直接调 `execute` 的测试与脚本会绕过那一层。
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
        raw_model = str(arguments.get("model") or "").strip()
        if not raw_model:
            return ToolResult(
                output=(
                    "缺少参数 model。DTA 通道要先 fit_affinity 用该靶点的实测活性微调，"
                    "再把产出的 artifact 传给 score_affinity；零样本不进入流程。"
                ),
                failed=True,
            )

        try:
            params = _params(arguments)
            receptor_entry = ledger.get(raw_receptor)
            expect_handle(receptor_entry, ReceptorHandle, "receptor")
            ligand_entry = ledger.get(raw_ligands)
            if not isinstance(ligand_entry.handle, (LigandSetHandle, ArtifactHandle)):
                raise ToolError(
                    f"参数 ligands 要的是 prepared 的配体集或 dock 的产物，"
                    f"但收到 {ligand_entry.handle}（属于 {ligand_entry.handle.kind}）。")
            python = await asyncio.to_thread(dta_python)
            root = await asyncio.to_thread(dta_root)
            receptor_pdb, center = await asyncio.to_thread(_receptor_inputs, receptor_entry)
            source_kind, records = await asyncio.to_thread(_ligand_records, ligand_entry)
            model_entry, model_config, model_pocket = await asyncio.to_thread(
                _model_inputs, ledger, raw_model
            )
        except ToolError as error:
            return error.as_result()
        except Exception as error:          # LedgerError / OSError
            return ToolResult(output=str(error), failed=True)

        device_note = ""
        try:
            resolved_device = await asyncio.to_thread(
                compute_device.resolve_device, params.device, params.gpu_id
            )
        except compute_device.DeviceError as error:
            return ToolResult(output=str(error), failed=True)
        if resolved_device == "cuda":
            ready, detail = await asyncio.to_thread(cuda_probe, python)
            if not ready:
                if params.device == "cuda":
                    return ToolResult(
                        output=(
                            f"主环境 Python 的 torch 不能用 CUDA（{detail}）。"
                            "显式指定 cuda 时不退回 CPU；装带 CUDA 的 torch 后重试，"
                            "或把 device 改成 auto / cpu。"
                        ),
                        failed=True,
                    )
                resolved_device = "cpu"
                device_note = (
                    f"nvidia-smi 看得到 GPU，但主环境的 torch 不能用 CUDA（{detail}），"
                    "本次按 CPU 跑。\n"
                )

        model_meta = dict(model_entry.meta or {})
        train_receptor = str(
            (model_meta.get("receptor") or {}).get("fingerprint") or ""
        )
        given_receptor = str(receptor_entry.fingerprint or "")
        if train_receptor and given_receptor and train_receptor != given_receptor:
            return ToolResult(
                output=(
                    f"模型的训练受体是 {train_receptor[:8]}…，这次给的是 "
                    f"{given_receptor[:8]}…。权重与训练时的口袋只对训练受体成立；"
                    "换受体请先 fit_affinity 重训。"
                ),
                failed=True,
            )
        train_unit = str(model_meta.get("aff_unit") or "")
        if train_unit and params.aff_unit != train_unit:
            return ToolResult(
                output=(
                    f"模型训练时的单位是 {train_unit}，这次 aff_unit={params.aff_unit}。"
                    f"换单位等于换条件，先按 {train_unit} 打分。"
                ),
                failed=True,
            )
        training = dict(model_meta.get("training") or {})
        applicability_warnings: list[str] = []
        if not train_receptor:
            applicability_warnings.append(
                "模型没有记录训练受体，无法核对受体与口袋是否与训练一致。"
            )
        if not train_unit:
            applicability_warnings.append(
                "模型没有记录训练单位，无法核对预测单位是否与训练一致。"
            )
        if not training:
            applicability_warnings.append(
                "模型没有记录训练规模，无法判断预测值的适用范围。"
            )

        if not records:
            return ToolResult(
                output=f"{ligand_entry.handle} 里没有可打分的配体"
                       "（需要 prepared 且 status=ok 的条目）。",
                failed=True)

        from .affinity_checks import score_page

        try:
            selected, page = await asyncio.to_thread(
                score_page, records, params.offset, params.limit
            )
        except ValueError as error:
            return ToolResult(output=str(error), failed=True)

        cache_params: dict[str, Any] = {
            "receptor_fingerprint": str(receptor_entry.fingerprint or ""),
            "ligands_fingerprint": str(ligand_entry.fingerprint or ""),
            "ligands_kind": source_kind,
            "ligand_ids": [item["id"] for item in selected],
            "model": str(model_entry.handle) if model_entry is not None else "",
            "model_fingerprint": str(model_entry.fingerprint or "") if model_entry else "",
            "pocket": {"center": [round(value, 3) for value in center],
                       "radius": params.pocket_radius},
            "engine": {"name": "vcrossformer", "device": resolved_device},
            **{**params.as_dict(), "device": resolved_device},
        }
        stem = products.safe_stem(
            f"{Path(receptor_entry.path).name}-{Path(ligand_entry.path).name}-affinity")
        try:
            target, content_reused = await asyncio.to_thread(
                products.content_dir,
                scorings_dir(),
                stem,
                cache_params,
                (MANIFEST_FILE, PARAMS_FILE),
            )
        except OSError as error:
            return ToolResult(
                output=f"准备打分产物目录失败（{type(error).__name__}：{error}）", failed=True)

        if content_reused:
            try:
                manifest = await asyncio.to_thread(
                    products.read_json, target / MANIFEST_FILE
                )
            except (OSError, json.JSONDecodeError) as error:
                return ToolResult(
                    output=f"复用已有打分产物失败（{type(error).__name__}：{error}）",
                    failed=True)
            fingerprint = await asyncio.to_thread(fingerprint_path, target)
            handle, ledger_reused = await asyncio.to_thread(
                _register_affinity,
                ledger,
                target=target,
                fingerprint=fingerprint,
                summary=_summary_text(manifest, ""),
                manifest=manifest,
                receptor=receptor_entry.handle,
                ligands=ligand_entry.handle,
            )
            return ToolResult(
                output=_render_scored(handle=handle, reused=True, target=target,
                                      manifest=manifest),
                meta=_meta_result(manifest, handle, fingerprint, ledger_reused))

        try:
            def _write_tasks() -> None:
                target.mkdir(parents=True, exist_ok=True)
                products.write_json_atomic(
                    target / TASKS_FILE,
                    [
                        {"id": item["id"], "path": item["path"], "smiles": item["smiles"]}
                        for item in selected
                    ],
                )

            tasks_path = target / TASKS_FILE
            await asyncio.to_thread(_write_tasks)
        except OSError as error:
            return ToolResult(
                output=f"写任务清单失败（{type(error).__name__}：{error}）", failed=True)

        pocket_args = (
            ["--pocket", str(model_pocket)]
            if model_pocket is not None
            else [
                "--receptor", str(receptor_pdb),
                "--pocket-center", ",".join(f"{value:g}" for value in center),
                "--pocket-radius", f"{params.pocket_radius:g}",
            ]
        )
        argv = [
            python,
            str(root / "virtual_screen.py"),
            "--config", str(model_config or (root / "config" / "configall.yaml")),
            *pocket_args,
            "--tasks", str(tasks_path),
            "--output", str(target / SCORES_FILE),
            "--aff_unit", params.aff_unit,
            "--device", resolved_device,
        ]
        log_path = target / LOG_DIR / RUN_LOG
        gpu_lease: compute_lease.GpuLease | None = None
        try:
            if resolved_device == "cuda":
                try:
                    gpu_lease = await compute_lease.acquire(
                        params.gpu_id, purpose="affinity_score"
                    )
                except compute_lease.LeaseError as error:
                    return ToolResult(output=str(error), failed=True)
            run = await run_batch(
                argv,
                cwd=root,
                timeout=params.timeout,
                log_path=log_path,
                env=gpu_lease.env if gpu_lease is not None else None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return ToolResult(
                output=(f"起打分进程失败（{type(error).__name__}：{error}）。{INSTALL_HINT}"),
                failed=True)
        finally:
            if gpu_lease is not None:
                gpu_lease.release()

        if run.timed_out:
            return ToolResult(
                output=(f"打分超时（{params.timeout:g} 秒，{len(selected)} 个配体）。"
                        f"可以调小 limit 或调大 timeout。日志：{run.log_path}\n"
                        f"{_log_excerpt(run.output)}"),
                failed=True)
        if run.returncode != 0:
            return ToolResult(
                output=(f"打分进程退出码 {run.returncode}。日志：{run.log_path}\n"
                        f"{_log_excerpt(run.output)}"),
                failed=True)

        scores_path = target / SCORES_FILE
        if not await asyncio.to_thread(scores_path.is_file):
            return ToolResult(
                output=(f"打分进程没有产出 {SCORES_FILE}。日志：{run.log_path}\n"
                        f"{_log_excerpt(run.output)}"),
                failed=True)
        try:
            results = await asyncio.to_thread(read_scores, scores_path)
        except OSError as error:
            return ToolResult(
                output=f"读 {SCORES_FILE} 失败（{type(error).__name__}：{error}）", failed=True)

        summary = parse_summary(run.output)
        failures = parse_errors(run.output)
        if summary.get("input") is not None and summary["input"] != len(selected):
            # 计数对不上说明脚本没按我们给的清单跑，宁可报出来。
            failures.append({
                "id": "-",
                "detail": f"脚本报的输入数 {summary['input']} 与请求的 {len(selected)} 不一致",
            })

        counts = {
            "input": len(selected),
            "scored": len(results),
            "failed": max(len(selected) - len(results), 0),
            **page,
        }
        input_issues = list(applicability_warnings)
        if not str(receptor_entry.fingerprint or ""):
            input_issues.append("受体指纹未记录。")
        if not str(ligand_entry.fingerprint or ""):
            input_issues.append("配体集指纹未记录。")
        execution_issues: list[str] = []
        result_issues: list[str] = []
        if not results:
            execution_status = "fail"
            result_status = "fail"
            execution_issues.append("没有配体打分成功。")
            result_issues.append("没有可用的 pK 结果。")
        else:
            missing = max(len(selected) - len(results), 0)
            if failures:
                execution_issues.append(f"{len(failures)} 个配体打分失败。")
            if missing:
                execution_issues.append(f"{missing} 个配体没有返回结果。")
            execution_status = "warn" if execution_issues else "ok"
            if failures or missing:
                result_issues.append(f"{len(selected) - len(results)} 个配体缺少预测。")
            result_status = "warn" if result_issues else "ok"
        limits = computation_quality.scope_limits("affinity")
        span = training.get("pchembl") or []
        if len(span) == 2:
            limits.append(f"训练 pK 范围 {span[0]:.2f}–{span[1]:.2f}。")
        limits.append("pK 越高结合越强，与对接分数方向相反。")
        quality_block = computation_quality.block(
            input_status="warn" if input_issues else "ok",
            input_issues=input_issues,
            execution_status=execution_status,
            execution_issues=execution_issues,
            result_status=result_status,
            result_issues=result_issues,
            scope=f"训练受体与口袋内的 pK 预测（{params.aff_unit}）",
            limits=limits,
        )
        pks = sorted(float(item["pk"]) for item in results)
        diagnostics = {
            "pK_min": round(pks[0], 3) if pks else None,
            "pK_median": round(statistics.median(pks), 3) if pks else None,
            "pK_max": round(pks[-1], 3) if pks else None,
            "missing": max(len(selected) - len(results), 0),
        }
        protocol = computation_quality.protocol_signature(
            method="affinity",
            engine="vcrossformer",
            receptor_fingerprint=str(receptor_entry.fingerprint or ""),
            pocket_or_box={
                "center": [round(value, 3) for value in center],
                "radius": params.pocket_radius,
            },
            model_fingerprint=(
                str(model_entry.fingerprint or "") if model_entry is not None else ""
            ),
            parameter_fingerprint=fingerprint_parts(cache_params, length=16),
        )
        provenance = computation_quality.provenance(
            parent_handles=[
                str(receptor_entry.handle),
                str(ligand_entry.handle),
                *([str(model_entry.handle)] if model_entry is not None else []),
            ],
            input_fingerprints=[
                str(receptor_entry.fingerprint or ""),
                str(ligand_entry.fingerprint or ""),
                *(
                    [str(model_entry.fingerprint or "")]
                    if model_entry is not None
                    else []
                ),
            ],
            shared_pose_refs=(
                [str(ligand_entry.handle)] if source_kind == "docking" else []
            ),
            shared_receptor_refs=[
                str(receptor_entry.fingerprint or ""),
                *([train_receptor] if train_receptor else []),
            ],
            derived_from=(
                [str(ligand_entry.handle)] if source_kind == "docking" else []
            ),
        )
        manifest = {
            "kind": "affinity",
            "stage": "affinity",
            "tool": "score_affinity",
            "engine": {
                "name": "vcrossformer",
                "device": resolved_device,
                "requested_device": params.device,
                "gpu_id": params.gpu_id if resolved_device == "cuda" else None,
                "python": python,
                "root": str(root),
            },
            "receptor": {
                "handle": str(receptor_entry.handle),
                "fingerprint": str(receptor_entry.fingerprint or ""),
                "pdb": str(receptor_pdb),
            },
            "ligands": {
                "handle": str(ligand_entry.handle),
                "fingerprint": str(ligand_entry.fingerprint or ""),
                "source": source_kind,
                "requested": page["requested"],
                "selected_ids": [item["id"] for item in selected],
                "used": len(selected),
            },
            "pocket": {
                "center": [round(value, 3) for value in center],
                "radius": params.pocket_radius,
                "residues": _pocket_residues(run.output),
            },
            "params": {
                **params.as_dict(),
                "device": resolved_device,
                "requested_device": params.device,
                "gpu_id": params.gpu_id if resolved_device == "cuda" else None,
            },
            "params_fingerprint": fingerprint_parts(cache_params, length=16),
            "model": (
                {"handle": str(model_entry.handle),
                 "fingerprint": str(model_entry.fingerprint or ""),
                 "aff_unit": train_unit,
                 "training": training,
                 "receptor_fingerprint": train_receptor}
                if model_entry is not None else None
            ),
            "applicability": {
                "receptor_checked": bool(train_receptor and given_receptor),
                "receptor_match": (
                    train_receptor == given_receptor
                    if train_receptor and given_receptor
                    else None
                ),
                "warnings": applicability_warnings,
            },
            "protocol": protocol,
            "provenance": provenance,
            "quality": quality_block,
            "diagnostics": diagnostics,
            "counts": counts,
            "results": results,
            "failures": failures,
            "log": f"{LOG_DIR}/{RUN_LOG}",
        }
        try:
            await asyncio.to_thread(
                products.write_json_atomic, target / MANIFEST_FILE, manifest
            )
            # 最后写：缺它说明上一次写在中间崩了，不能当完整产物复用。
            await asyncio.to_thread(
                products.write_json_atomic, target / PARAMS_FILE, cache_params
            )
        except OSError as error:
            return ToolResult(
                output=f"写打分产物失败（{type(error).__name__}：{error}）", failed=True)

        fingerprint = await asyncio.to_thread(fingerprint_path, target)
        handle, ledger_reused = await asyncio.to_thread(
            _register_affinity,
            ledger,
            target=target,
            fingerprint=fingerprint,
            summary=_summary_text(manifest, ""),
            manifest=manifest,
            receptor=receptor_entry.handle,
            ligands=ligand_entry.handle,
        )

        rendered = _render_scored(handle=handle, reused=False, target=target,
                                  manifest=manifest)
        if device_note:
            head, _, tail = rendered.partition("\n")
            rendered = f"{head}\n{device_note}{tail}"
        if not results:
            return ToolResult(
                output=rendered + f"\n日志：{run.log_path}", failed=True,
                meta=_meta_result(manifest, handle, fingerprint, ledger_reused))
        return ToolResult(
            output=rendered,
            meta=_meta_result(manifest, handle, fingerprint, ledger_reused))


def _pocket_residues(output: str) -> int:
    """从脚本的口袋行取残基数；取不到就是 0。"""
    for line in output.splitlines():
        if "口袋：" not in line or "残基" not in line:
            continue
        parts = line.replace("（", " ").replace("）", " ").split()
        for index, part in enumerate(parts):
            if part == "个残基" and index > 0:
                try:
                    return int(parts[index - 1])
                except ValueError:
                    return 0
    return 0


def domain_tools() -> list[Tool]:
    """这组模块登记的全部工具。"""
    return [ScoreAffinityTool()]


if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
