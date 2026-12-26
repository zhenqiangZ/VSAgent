"""会话登记表的浏览与切换工具。

这几个工具**与领域无关**——它们只操作登记表，手里拿的是受体还是配体集，
它们并不需要知道。放在这里而不是内核那批里的理由：它们是把「收 handle 不收路径」
这条纪律交到模型手上的那一处——从这些工具里拿到 handle，再交给领域工具，全程不碰路径。

**不给模型看登记表的工具，等于登记表白建。** 表建好了却不可见，模型只会退回
用猜的：猜 handle、猜路径，而它猜出来的东西看上去都很合理。

几个工具共用模块级函数，而不是各写一份：

- `render_entries` —— 把一批条目渲染成逐行摘要，超量只报条数
- `path_display` —— 把条目路径渲染成一行文字，目录补一个尾斜杠
- `render_entry_detail` —— 把一个条目展开成几行完整信息，单条详查与批量查询共用

因为**显示与截断的口径只能有一份**：列表工具、切换工具的影响范围、
以及单条详查与批量查询，都走同一套写法。各写一份的话，改了其中一处，
另一处会在长会话里把上下文吃干或给出对不上的路径，而且看上去完全正常。
"""

from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from vsagent.core.agent.state.ledger import (
    _FILE_STATE_NOTES,
    Entry,
    Kind,
    ReceptorHandle,
    SessionLedger,
)
from ..tools import Tool, ToolResult, ToolSpec

# 一次列出的条目上限。超出的只报条数——剩下的该用筛选参数去问，不是靠翻完整清单。
MAX_ENTRIES_INLINE = 50

# `registry` 展开 meta 的字符上限。
#
# meta 是自由形状的，一个配体集往里塞一万条 SMILES 也没人拦——但那属于产物文件
# 的职责，不是回注给模型的内容。
MAX_META_CHARS = 600

# 条目路径为空时显示的那句话。单条详查与列表共用同一个说法。
EMPTY_PATH_NOTE = "（纯内存对象，还没有写盘）"

# 一次批量查询最多展开几个条目的完整信息。留空查全部时按这个数收口，
# 免得一张大登记表把上下文吃光；剩下的编号仍逐条点名，改用单个编号再查。
MAX_LOOKUP_ENTRIES = 20

# 清单明细的分页默认值与上限。默认值要够看一屏状态分布，又不能一屏吃光上下文。
REGISTRY_PAGE = 20
REGISTRY_PAGE_MAX = 200
MANIFEST_FILE = "manifest.json"
DETAIL_MODES = ("summary", "members", "rows", "detail")

# 登记成条目时，产物目录里的自述文件。manifest 放最前：同一目录若同时有
# manifest.json，它就是这一份产物的主描述。
PRODUCT_FILES = (
    (MANIFEST_FILE, ""),
    ("survey.json", "survey"),
    ("pocket_intel.json", "pocket_intel"),
    ("pockets.json", "pockets"),
    ("pocket.json", "pocket"),
)
MEMBER_KINDS = frozenset({"ligandset", "survey", "pocket_intel", "pockets", "pocket"})


# ---------------------------------------------------------------------------
# 两个中间层
# ---------------------------------------------------------------------------
def render_entries(
    entries: Sequence[Entry],
    *,
    limit: int = MAX_ENTRIES_INLINE,
) -> str:
    """把一批条目渲染成逐行摘要，超量只报条数。

    公开出来是因为**截断口径只能有一份**：列表工具走这里，切换工具的影响范围
    也走这里。两边各写一份的话，改了其中一处，另一处就会在长会话里把上下文吃干
    ——而且看上去完全正常。

    不截断的话，一个「列出全部产物」的工具在长会话里会把上下文吃光，
    而模型从第 50 行往后读到的信息量是零。
    """
    cap = max(1, limit)
    lines = [f"- {entry.brief()}" for entry in entries[:cap]]
    if len(entries) > cap:
        lines.append(f"…（共 {len(entries)} 项，此处只列前 {cap} 项）")
    return "\n".join(lines)


def path_display(path: Path | None, *, empty: str = EMPTY_PATH_NOTE) -> str:
    """把条目路径渲染成一行文字，**目录补一个尾斜杠**。

    这一笔不是装饰。「文件还是目录」是模型要看到的一等信息：`receptor#1`
    是一个 `.pdb` 文件（原始结构，还不能对接）还是一个目录（准备后的受体，
    里面是结构 + 参数 + 体检报告），决定了它能不能交给下一个工具。
    两者在路径字符串上长得一样，所以差异只能由这里补出来。

    单条详查才调用（要 stat 一次）；列表里不调——一屏几十行不值得为它逐个 stat。
    """
    if path is None:
        return empty
    try:
        if path.is_dir():
            return path.as_posix().rstrip("/") + "/"
    except OSError:
        # 路径问不出类型（超长、非法字符）：原样给出，反正对账那一步会把它标出来
        return path.as_posix()
    return path.as_posix()


def _read_product(entry: Any) -> tuple[Path, dict[str, Any], str] | None:
    """条目对应的产物；读不到返回 None（缺文件、半成品、坏 JSON 都算）。

    产物有两种布局：目录里带 manifest.json / survey.json / pocket_intel.json /
    pockets.json / pocket.json，或直接是一张扁平 CSV 配体表。只认 manifest.json
    会把后两类条目在明细里判成「没有产物」，模型于是退回猜路径。

    亲和力模型目录没有 manifest.json，自述信息全部在条目的 meta 里；
    这类条目按 meta 合成 manifest，summary 才能读到模型与训练信息。
    """
    path = getattr(entry, "path", None)
    if path is None:
        return None
    target = Path(path)
    if target.is_file():
        if target.suffix.lower() != ".csv":
            return None
        return target, {"kind": "ligandset", "format": "flat_csv"}, "ligandset"
    if not target.is_dir():
        return None
    meta = getattr(entry, "meta", None) or {}
    if str(meta.get("kind") or "") == "model":
        manifest = dict(meta)
        manifest.setdefault("kind", "model")
        return target, manifest, "model"
    for filename, default_kind in PRODUCT_FILES:
        product = target / filename
        if not product.is_file():
            continue
        try:
            data = json.loads(product.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        kind = str(data.get("kind") or default_kind or "").strip()
        if not kind:
            kind = str(getattr(getattr(entry, "handle", None), "kind", "") or "")
        return target, data, kind
    return None


def _row_id(record: dict[str, Any]) -> str:
    """配体表里的编号列。导入配体集与 ChEMBL 产物用两套列名。"""
    for key in ("id", "molecule_chembl_id", "name", "molecule_pref_name"):
        value = str(record.get(key) or "").strip()
        if value:
            return value
    return ""


def _flat_csv_rows(path: Path) -> list[dict[str, Any]]:
    """扁平配体表逐条：只有编号，质量状态要等准备之后才知道。"""
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for index, record in enumerate(csv.DictReader(handle), start=1):
            identifier = _row_id(record) or f"#{index}"
            rows.append(
                {
                    "id": identifier,
                    "status": "unverified",
                    "route": "",
                    "usable": False,
                    "error_kind": "",
                    "error": "",
                }
            )
    return rows


def _member_rows(directory: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """配体集逐条：id、转换路线、质量状态、PDBQT 可用、错误类别。

    旧清单没有 `quality_status` 时按 `status` 推：成功即 ok，其余 failed。
    原始配体集没有逐条 records，退回读 `ligands.csv`，标为 unverified。
    扁平 CSV 配体表（ChEMBL 产物）直接读文件，编号列见 `_row_id`。
    """
    if str(manifest.get("format") or "") == "flat_csv" and directory.is_file():
        return _flat_csv_rows(directory)
    rows: list[dict[str, Any]] = []
    records = manifest.get("records")
    if isinstance(records, list) and records:
        for index, record in enumerate(records, start=1):
            if not isinstance(record, dict):
                continue
            identifier = str(record.get("id") or record.get("name") or f"#{index}")
            ok = str(record.get("status") or "") == "ok"
            quality = str(record.get("quality_status") or "")
            if not quality:
                quality = "ok" if ok else "failed"
            rows.append(
                {
                    "id": identifier,
                    "status": quality,
                    "route": str(record.get("route") or ""),
                    "usable": bool(record.get("pdbqt_usable", ok)),
                    "error_kind": str(record.get("error_kind") or ""),
                    "error": str(record.get("error") or ""),
                }
            )
        return rows
    csv_path = directory / "ligands.csv"
    if csv_path.is_file():
        with csv_path.open(encoding="utf-8-sig", newline="") as handle:
            for record in csv.DictReader(handle):
                identifier = _row_id(record)
                if not identifier:
                    continue
                rows.append(
                    {
                        "id": identifier,
                        "status": "unverified",
                        "route": "",
                        "usable": False,
                        "error_kind": "",
                        "error": "",
                    }
                )
    return rows


def _result_rows(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """对接逐条：结果与失败合成一张表，状态过滤对两类都生效。"""
    batch = manifest.get("execution_index") or 1
    rows: list[dict[str, Any]] = []
    for record in manifest.get("results") or []:
        if not isinstance(record, dict):
            continue
        rows.append(
            {
                "id": str(record.get("id") or ""),
                "status": str(record.get("status") or "ok"),
                "score": record.get("score"),
                "rank": record.get("rank"),
                "batch": batch,
                "error_kind": "",
                "error": "",
            }
        )
    for record in manifest.get("failures") or []:
        if not isinstance(record, dict):
            continue
        rows.append(
            {
                "id": str(record.get("id") or ""),
                "status": "failed",
                "score": None,
                "rank": None,
                "batch": batch,
                "error_kind": str(record.get("kind") or ""),
                "error": str(record.get("reason") or record.get("detail") or ""),
            }
        )
    return rows


def _distribution(rows: Sequence[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        key = str(row.get("status") or "")
        out[key] = out.get(key, 0) + 1
    return out


def _format_member(row: dict[str, Any]) -> str:
    route = row.get("route") or "—"
    usable = "是" if row.get("usable") else "否"
    line = f"- {row['id']} · route={route} · quality={row['status']} · pdbqt_usable={usable}"
    kind = row.get("error_kind") or ""
    error = row.get("error") or ""
    if kind or error:
        line += f" · {kind}{'：' if kind and error else ''}{error}"
    return line


def _format_result(row: dict[str, Any]) -> str:
    score = row.get("score")
    text = f"{score:.2f}" if isinstance(score, (int, float)) else "—"
    rank = row.get("rank")
    rank_text = str(rank) if rank is not None else "—"
    line = (
        f"- {row['id']} · status={row['status']} · 分数={text} · "
        f"批内秩={rank_text} · 批次={row.get('batch', 1)}"
    )
    if row.get("error"):
        line += f" · {row['error']}"
    return line


def _text(value: Any, limit: int) -> str:
    """把自由文本压成一行；超长截断，附剩余字数。"""
    cleaned = " ".join(str(value or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[:limit]}…（另有 {len(cleaned) - limit} 字）"


def _survey_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """结构全景逐条：取到明细的结构，加上没取到明细的编号。

    两类分开标：`missing` 不代表这套结构没有配体，只代表这次没取回明细。
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload.get("entries") or []:
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("pdb_id") or "").strip()
        if not identifier:
            continue
        seen.add(identifier)
        ligands = [str(code) for code in (item.get("ligands") or []) if str(code).strip()]
        rows.append(
            {
                "id": identifier,
                "status": "ok",
                "resolution": item.get("resolution"),
                "method": str(item.get("method") or ""),
                "ligands": ligands,
            }
        )
    for value in payload.get("missing") or []:
        identifier = str(value).strip()
        if not identifier or identifier in seen:
            continue
        rows.append(
            {
                "id": identifier,
                "status": "missing",
                "resolution": None,
                "method": "",
                "ligands": [],
            }
        )
    return rows


def _pocket_intel_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """口袋先验逐条：名称、置信度、关键残基数、结构依据。"""
    prior = payload.get("prior")
    prior = prior if isinstance(prior, dict) else {}
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(prior.get("pockets") or [], start=1):
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "id": f"{index:03d}",
                "index": index,
                "name": str(item.get("name") or "").strip(),
                "status": str(item.get("confidence") or ""),
                "residues": len(item.get("key_residues") or []),
                "basis": str(item.get("structural_basis") or ""),
                "center": None,
            }
        )
    return rows


def _pocket_rows(payload: dict[str, Any], *, single: bool = False) -> list[dict[str, Any]]:
    """口袋集或单个口袋逐条：来源层、中心、残基数。"""
    items = [payload] if single else payload.get("pockets") or []
    rows: list[dict[str, Any]] = []
    for fallback, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            index = fallback
        rows.append(
            {
                "id": f"{index:03d}",
                "index": index,
                "name": str(item.get("name") or "").strip(),
                "status": str(item.get("layer") or item.get("source") or ""),
                "residues": len(item.get("residues") or []),
                "basis": "",
                "center": item.get("center"),
            }
        )
    return rows


def _summary_counts(
    kind: str, manifest: dict[str, Any], rows: Sequence[dict[str, Any]]
) -> dict[str, int]:
    """summary 该给哪些计数。每种产物的「总量」口径不同，不共用一份。"""
    if kind == "model":
        counts = manifest.get("counts")
        counts = counts if isinstance(counts, dict) else {}
        training = manifest.get("training")
        training = training if isinstance(training, dict) else {}
        out: dict[str, int] = {}
        for key in ("train", "val", "unique", "scaffolds", "skipped"):
            value = counts.get(key, training.get(key))
            if isinstance(value, int) and not isinstance(value, bool):
                out[key] = value
        return out
    if kind == "survey":
        missing = sum(1 for row in rows if row.get("status") == "missing")
        counts = {
            "结构总数": int(manifest.get("total") or len(rows)),
            "明细已取": int(manifest.get("fetched") or len(rows) - missing),
            "明细缺失": missing,
            "配体组": len(manifest.get("groups") or []),
            "无配体": len(manifest.get("apo") or []),
        }
        return counts
    if kind == "pocket_intel":
        prior = manifest.get("prior")
        prior = prior if isinstance(prior, dict) else {}
        return {
            "先验口袋": len(prior.get("pockets") or []),
            "带关键残基": sum(1 for row in rows if row.get("residues")),
        }
    if kind in ("pockets", "pocket"):
        return {
            "口袋数": len(rows),
            "带残基": sum(1 for row in rows if row.get("residues")),
        }
    counts = manifest.get("counts")
    return counts if isinstance(counts, dict) else {}


def _model_lines(manifest: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    engine = manifest.get("engine")
    engine = engine if isinstance(engine, dict) else {}
    parts: list[str] = []
    for key in ("name", "mode", "epochs", "lr", "seed", "device"):
        value = engine.get(key)
        if value is not None and str(value).strip() != "":
            parts.append(f"{key}={value}")
    if parts:
        lines.append("模型：" + "、".join(parts))
    checkpoint = str(manifest.get("checkpoint") or "").strip()
    if checkpoint:
        lines.append(f"检查点：{checkpoint}")
    config = str(manifest.get("config") or "").strip()
    if config:
        lines.append(f"配置：{config}")
    metrics = manifest.get("metrics")
    if isinstance(metrics, dict) and metrics:
        lines.append(
            "指标：" + "、".join(f"{key}={value}" for key, value in metrics.items())
        )
    return lines


def _format_structure(row: dict[str, Any]) -> str:
    resolution = row.get("resolution")
    text = f"{resolution:.2f} Å" if isinstance(resolution, (int, float)) else "分辨率未知"
    line = f"- {row['id']} · {text} · {row.get('method') or '方法未知'}"
    ligands = row.get("ligands") or []
    if ligands:
        shown = "、".join(ligands[:8])
        if len(ligands) > 8:
            shown += f" 等 {len(ligands)} 个"
        line += f" · 配体={shown}"
    if row.get("status") == "missing":
        line += " · 明细没取到，不能当成无配体"
    return line


def _format_pocket(row: dict[str, Any], *, confidence: bool) -> str:
    line = f"- 口袋{row['index']}"
    if row.get("name"):
        line += f" · {row['name']}"
    if confidence:
        line += f" · 置信度={row.get('status') or '未标'}"
        line += f" · 关键残基={row.get('residues', 0)}"
        basis = row.get("basis") or ""
        if basis:
            line += f" · 依据={_text(basis, 60)}"
        return line
    line += f" · 层={row.get('status') or '未知'}"
    center = row.get("center")
    if isinstance(center, (list, tuple)) and len(center) >= 3:
        values = "、".join(
            f"{float(value):.2f}"
            if isinstance(value, (int, float)) and not isinstance(value, bool)
            else str(value)
            for value in center[:3]
        )
        line += f" · 中心=({values})"
    if row.get("residues"):
        line += f" · 残基={row['residues']}"
    return line


def _file_state_note(state: str) -> str:
    """把状态码翻成一句话，认不出来的码原样带出去。"""
    return _FILE_STATE_NOTES.get(state, state)


def _entry_path_display(entry: Entry, session: Any = None) -> str:
    """登记路径在任务环境里是否可直接读取。

    任务会话的沙箱只挂载本次工作空间；登记表里的宿主路径多数读不到。
    已在任务输入清单里的引用改显示输入副本的位置，其余路径明确标成
    「仅登记信息」，避免模型拿着宿主路径反复尝试。
    """
    path = entry.path
    if path is None or session is None:
        return path_display(path)
    try:
        from vsagent.core.agent.execution import reports as reports_module
        from vsagent.core.agent.execution.workspace import (
            is_task_workspace,
            read_manifest,
            workspace_path_for,
        )
    except Exception:
        return path_display(path)
    if not is_task_workspace(session):
        return path_display(path)
    root = workspace_path_for(session)
    if root is None:
        return path_display(path)
    try:
        resolved = path.resolve()
        roots = [
            (root / name).resolve() for name in ("inputs", "work", "outputs", "tmp")
        ]
        family = str(getattr(session, "family_id", "") or "").strip()
        if family and not getattr(session, "is_subagent", False):
            roots.append((reports_module.report_root() / family).resolve())
        if any(resolved.is_relative_to(base) for base in roots):
            return path_display(path)
        try:
            manifest = read_manifest(root) or {}
        except Exception:
            manifest = {}
        for row in manifest.get("inputs") or ():
            if not isinstance(row, dict):
                continue
            if (
                str(row.get("ref") or "") == str(entry.handle)
                and str(row.get("path") or "").strip()
            ):
                return f"{str(row['path']).strip()}（本次输入副本，只读）"
        return f"{path_display(path)}（登记信息，当前任务环境不可直接读取；可读文件以本次输入清单和任务目录为准）"
    except OSError:
        return path_display(path)


def render_entry_detail(
    entry: Entry,
    ledger: SessionLedger,
    *,
    include_lineage: bool = True,
    session: Any = None,
) -> str:
    """把一个条目展开成几行完整信息：编号、摘要、路径、状态、指纹、血缘、附带字段。

    单条详查（`registry(handles=…)`）都走这里——
    「同一个编号长什么样」只能有一份写法，两处各写一遍迟早会给出对不上的路径
    或文件状态，而那种差异在长会话里看上去完全正常。
    """
    lines = [
        f"{entry.handle}",
        f"  摘要：{entry.summary or '（无）'}",
        f"  路径：{_entry_path_display(entry, session)}",
        # 正常也明说：单条详查就是要「一眼确认能不能用」，
        # 而缺字段与状态正常在输出里长得一样
        f"  逻辑状态：{entry.status}",
        f"  文件状态：{_file_state_note(entry.file_state)}",
        f"  指纹：{entry.fingerprint or '（未计算）'}",
    ]
    if entry.site:
        lines.append(f"  位点：{entry.site}")
    if entry.frame:
        lines.append(f"  坐标参照：{entry.frame}")
    if entry.evidence_class:
        lines.append(f"  证据等级：{entry.evidence_class}")
    if entry.supersedes:
        lines.append(f"  替代：{entry.supersedes}")
    if entry.invalid_reason:
        lines.append(f"  状态说明：{entry.invalid_reason}")
    if entry.parents:
        lines.append("  直接来源：" + "、".join(str(item) for item in entry.parents))
    if include_lineage:
        ancestors = ledger.lineage(entry.handle)
        if ancestors:
            chain = " ← ".join(str(item.handle) for item in [entry, *ancestors])
            lines.append(f"  完整血缘：{chain}")
    if entry.meta:
        payload = json.dumps(entry.meta, ensure_ascii=False, sort_keys=True, default=str)
        if len(payload) > MAX_META_CHARS:
            payload = f"{payload[:MAX_META_CHARS]}…（已截断）"
        lines.append(f"  附带字段：{payload}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class RegistryTool(Tool):
    """登记表的唯一入口：不给编号就列清单，给编号就逐个展开。纯查询。"""

    spec = ToolSpec(
        name="registry",
        description=(
            "登记表里有哪些产物，某个编号指的是哪一份？\n"
            "输入：handles 编号清单，留空列清单；kind、meta 过滤。\n"
            "输出：每行开头是可用 handle；detail 读明细，分页给 total、next_cursor。\n"
            "边界：传参用 handle；明细一次一个。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "handles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要展开的编号，如 receptor#1；留空列清单",
                },
                "detail": {
                    "type": "string",
                    "enum": list(DETAIL_MODES),
                    "description": "detail 逐个（默认）/ summary 计数 / members 配体 / rows 对接",
                },
                "status": {
                    "type": "string",
                    "description": "按状态过滤：ok/degraded/failed/skipped/unverified/no_pdb",
                },
                "limit": {
                    "type": "integer",
                    "description": f"members/rows 每页条数，默认 {REGISTRY_PAGE}，上限 {REGISTRY_PAGE_MAX}",
                },
                "cursor": {
                    "type": "string",
                    "description": "上一页的 next_cursor",
                },
                "kind": {
                    "type": "string",
                    "enum": ["receptor", "ligandset", "artifact"],
                    "description": "只列一类；留空全部",
                },
                "meta": {
                    "type": "object",
                    "additionalProperties": True,
                    "description": "按 meta 键值过滤",
                },
                "include_archived": {
                    "type": "boolean",
                    "description": "含搁置的旧条目",
                },
                "include_inactive": {
                    "type": "boolean",
                    "description": "含失效、被替代、待重验条目",
                },
                "include_lineage": {
                    "type": "boolean",
                    "description": "展开时回溯完整血缘，默认 true",
                },
            },
        },
    )
    context_argument = "ledger"
    session_argument = "session"
    session_optional = True

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：registry 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw = arguments.get("handles")
        if raw is not None and not isinstance(raw, list):
            return ToolResult(output="参数 handles 要写成编号清单（数组）。", failed=True)
        wanted = [str(item).strip() for item in (raw or []) if str(item).strip()]
        if wanted:
            detail = str(arguments.get("detail") or "detail").strip().lower()
            if detail in ("summary", "members", "rows"):
                return await asyncio.to_thread(
                    self._manifest_view, ledger, wanted, arguments, detail
                )
            if detail != "detail":
                return ToolResult(
                    output=f"参数 detail 只认 {' / '.join(DETAIL_MODES)}，收到 {detail!r}。",
                    failed=True,
                )
            return await asyncio.to_thread(
                self._detail, ledger, wanted, arguments, arguments.get("session")
            )
        return await asyncio.to_thread(self._list, ledger, arguments)

    def _detail(
        self,
        ledger: SessionLedger,
        wanted: list[str],
        arguments: dict[str, Any],
        session: Any = None,
    ) -> ToolResult:
        include_lineage = arguments.get("include_lineage")
        include_lineage = True if include_lineage is None else bool(include_lineage)

        # 与清单模式走同一次核对：两处显示的条目必须来自同一个口径，
        # 否则会出现「清单说还在、展开说没了」这种解释不清的差异。
        ledger.reconcile(wanted)

        chunks: list[str] = []
        resolved = 0
        missing: list[str] = []
        overflow: list[str] = []
        broken: list[str] = []
        for value in wanted:
            try:
                entry = ledger.get(value)
            except Exception as error:  # LedgerError：这个编号没查到，逐条记下
                missing.append(f"  {value}：{error}")
                continue
            resolved += 1
            if len(chunks) >= MAX_LOOKUP_ENTRIES:
                overflow.append(value)
                continue
            chunk = render_entry_detail(
                entry, ledger, include_lineage=include_lineage, session=session
            )
            if entry.file_state != "ok":
                reason = (
                    "登记后文件内容被改写"
                    if entry.file_state == "stale"
                    else "登记后产物文件不在了"
                )
                chunk += f"\n  产物完整性错误：{reason}，不能作为有效输入；重新产出一份或先查清磁盘变化。"
                broken.append(str(entry.handle))
            chunks.append(chunk)

        lines: list[str] = []
        if chunks:
            lines.append(f"查到 {resolved} 个编号，逐个说明如下：")
            lines.append("\n\n".join(chunks))
        else:
            lines.append("一个编号也没查到。先用 registry 列出登记表，确认编号再展开。")
        if missing:
            lines.append(f"以下 {len(missing)} 个编号没有查到：")
            lines.extend(missing)
        if overflow:
            lines.append(
                f"另有 {len(overflow)} 个编号在本次展开上限之外：{'、'.join(overflow)}；"
                "分批再查即可。"
            )
        if broken:
            lines.append(
                f"产物完整性错误：{('、'.join(broken))} 与登记时不一致，不能直接拿去用。"
            )
        return ToolResult(
            output="\n".join(lines),
            failed=bool(broken),
            meta={
                "requested": len(wanted),
                "found": resolved,
                "missing": len(missing),
                "broken": len(broken),
            },
        )

    def _manifest_view(
        self,
        ledger: SessionLedger,
        wanted: list[str],
        arguments: dict[str, Any],
        detail: str,
    ) -> ToolResult:
        if len(wanted) > 1:
            ledger.reconcile(wanted)
            statuses: list[str] = []
            readable: list[tuple[str, Any, tuple[Path, dict[str, Any], str]]] = []
            failed = 0
            for value in wanted:
                try:
                    entry = ledger.get(value)
                except Exception as error:  # LedgerError：编号没查到
                    statuses.append(f"- {value}：没有查到：{error}")
                    failed += 1
                    continue
                if entry.file_state != "ok":
                    reason = (
                        "产物完整性错误：登记后文件内容被改写"
                        if entry.file_state == "stale"
                        else "产物完整性错误：登记后产物文件不在了"
                    )
                    statuses.append(f"- {value}：{reason}")
                    failed += 1
                    continue
                found = _read_product(entry)
                if found is None:
                    statuses.append(f"- {value}：产物读不出来")
                    failed += 1
                    continue
                _, _, found_kind = found
                statuses.append(f"- {value}：{found_kind or '未知类型'} · 文件状态一致")
                readable.append((value, entry, found))
            status_block = "批量状态：\n" + "\n".join(statuses) + "\n"
            if not readable:
                return ToolResult(
                    output=status_block + "所有编号都不可用，无法展开明细。",
                    failed=True,
                    meta={"requested": len(wanted), "found": 0, "failed": failed},
                )
            handle, entry, found = readable[0]
            note = (
                f"明细一次只看一个 handle，这里只展开 {handle}；"
                f"其余 {len(wanted) - 1} 个状态见上。\n"
            )
            prefix = status_block
        else:
            handle = wanted[0]
            try:
                entry = ledger.get(handle)
            except Exception as error:  # LedgerError：编号没查到
                return ToolResult(output=f"{handle}：{error}", failed=True)
            ledger.reconcile([handle])
            entry = ledger.get(handle)
            if entry.file_state != "ok":
                reason = (
                    "登记后文件内容被改写"
                    if entry.file_state == "stale"
                    else "登记后产物文件不在了"
                )
                return ToolResult(
                    output=(
                        f"产物完整性错误：{handle} {reason}，不能作为有效输入；"
                        "重新产出一份，或先查清磁盘变化。"
                    ),
                    failed=True,
                )
            found = _read_product(entry)
            if found is None:
                return ToolResult(
                    output=(
                        f"{handle} 的产物读不出来：既没有 "
                        "manifest.json / survey.json / pocket_intel.json / "
                        "pockets.json / pocket.json，也不是 CSV 配体表。"
                        "可能还没写完或已被移走；用 registry 重新确认条目，再产出一份。"
                    ),
                    failed=True,
                )
            note = ""
            prefix = ""
        directory, manifest, kind = found
        try:
            schema = int(manifest.get("schema_version") or manifest.get("format") or 1)
        except (TypeError, ValueError):
            schema = 1
        has_schema = bool(manifest.get("schema_version") or manifest.get("format"))

        if detail == "members" and kind not in MEMBER_KINDS:
            return ToolResult(
                output=prefix + note + (
                    f"{handle} 是 {kind or '未知类型'}，members 只用于配体集、"
                    "结构全景、口袋先验或口袋。"
                ),
                failed=True,
            )
        if detail == "rows" and kind != "docking":
            return ToolResult(
                output=(
                    prefix
                    + note
                    + f"{handle} 是 {kind or '未知类型'}，rows 只用于对接产物；"
                    "查看这条请改用 detail=summary 或 detail=detail。"
                ),
                failed=True,
            )

        if kind == "ligandset":
            rows = _member_rows(directory, manifest)
        elif kind == "docking":
            rows = _result_rows(manifest)
        elif kind == "survey":
            rows = _survey_rows(manifest)
        elif kind == "pocket_intel":
            rows = _pocket_intel_rows(manifest)
        elif kind in ("pockets", "pocket"):
            rows = _pocket_rows(manifest, single=kind == "pocket")
        else:
            rows = []
        distribution = _distribution(rows)
        header = f"{handle} · {kind or '未知'}"
        if has_schema:
            header += f" · 产物格式 v{schema}"
        if kind == "model":
            head = [header]
        else:
            head = [
                header,
                f"共 {len(rows)} 条；状态分布："
                + ("、".join(f"{key}={value}" for key, value in sorted(distribution.items())) or "（空）"),
            ]

        if detail == "summary":
            counts = _summary_counts(kind, manifest, rows)
            if counts:
                head.append(
                    "计数：" + "、".join(f"{key}={value}" for key, value in counts.items())
                )
            if kind == "model":
                head.extend(_model_lines(manifest))
            output = prefix + note + "\n".join(head)
            if kind != "model":
                output += (
                    "\n看逐条用 detail=members（配体集、结构全景、口袋）或 detail=rows（对接）。"
                )
            return ToolResult(
                output=output,
                meta={
                    "handle": handle,
                    "kind": kind,
                    "total": len(rows),
                    "distribution": distribution,
                },
            )

        status = str(arguments.get("status") or "").strip()
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        rows.sort(key=lambda row: row["id"])
        cursor = str(arguments.get("cursor") or "").strip()
        if cursor:
            rows = [row for row in rows if row["id"] > cursor]

        limit = arguments.get("limit")
        if limit is None:
            page_size = REGISTRY_PAGE
        elif isinstance(limit, bool) or not isinstance(limit, int):
            return ToolResult(output="参数 limit 应当是整数。", failed=True)
        else:
            page_size = max(1, min(limit, REGISTRY_PAGE_MAX))
        page = rows[:page_size]
        next_cursor = page[-1]["id"] if len(rows) > len(page) else ""

        lines = list(head)
        if status:
            lines.append(f"按 status={status} 过滤后 {total} 条。")
        if not page:
            lines.append("这一页没有条目。留空 cursor 从第一页开始，或换一个 status。")
        else:
            if kind == "ligandset":
                formatter = _format_member
            elif kind == "docking":
                formatter = _format_result
            elif kind == "survey":
                formatter = _format_structure
            elif kind == "pocket_intel":
                formatter = lambda row: _format_pocket(row, confidence=True)
            else:
                formatter = lambda row: _format_pocket(row, confidence=False)
            lines.extend(formatter(row) for row in page)
        if next_cursor:
            lines.append(
                f"还有 {len(rows) - len(page)} 条；下一批用 cursor=\"{next_cursor}\"。"
            )
        else:
            lines.append("已到最后一页。")
        return ToolResult(
            output=prefix + note + "\n".join(lines),
            meta={
                "handle": handle,
                "kind": kind,
                "total": total,
                "returned": len(page),
                "next_cursor": next_cursor,
                "distribution": distribution,
            },
        )

    def _list(self, ledger: SessionLedger, arguments: dict[str, Any]) -> ToolResult:
        kind = _read_kind(arguments.get("kind"))
        if kind is _BAD_KIND:
            return ToolResult(
                output=(
                    "参数 kind 只认 receptor / ligandset / artifact 之一，"
                    f"收到 {arguments.get('kind')!r}。留空则列出全部。"
                ),
                failed=True,
            )
        include_archived = bool(arguments.get("include_archived"))
        include_inactive = bool(arguments.get("include_inactive"))
        meta_filter = arguments.get("meta")
        if meta_filter is not None and not isinstance(meta_filter, Mapping):
            return ToolResult(
                output="参数 meta 要写成对象，如 {\"report_type\": \"reference_binding_mode\"}。",
                failed=True,
            )

        current = ledger.current_receptor()
        # 先对账再列：条目里的 path 是**登记当时**的事实，磁盘上早就可能变了，
        # 而两者在没核对之前长得一模一样。这一步是只读的，不会改存档。
        ledger.reconcile()
        entries = ledger.find(
            kind=kind,
            include_archived=include_archived,
            include_inactive=include_inactive,
            meta_match=dict(meta_filter) if meta_filter else None,
        )

        lines = [f"当前受体：{current if current else '（尚未设定）'}"]
        if not entries:
            scope = f"类型为 {kind} 的条目" if kind else "任何条目"
            lines.append(f"登记表里还没有{scope}。先用工具产出一个，再回来引用它。")
            lines.append("引用产物一律用 handle，不要手写路径。")
            return ToolResult(
                output="\n".join(lines),
                meta={"total": 0, "current_receptor": str(current) if current else ""},
            )

        lines.append(f"共 {len(entries)} 项：")
        lines.append(render_entries(entries))

        # 单独再点一遍名：`render_entries` 有条数上限，被截断时恰好可能把出问题的
        # 那几条截掉，而「哪些不能用」是这份清单里最不能漏的信息。
        broken = [entry for entry in entries if entry.file_state != "ok"]
        if broken:
            lines.append(
                f"其中 {len(broken)} 项的产物文件与登记时对不上，**不要**直接拿去用"
                "（重新产出一份，或先确认磁盘上发生了什么）："
            )
            lines.extend(
                f"  {entry.handle}：{_file_state_note(entry.file_state)}" for entry in broken
            )

        if include_archived:
            lines.append("（含被搁置的条目：它们属于已切换掉的旧受体）")
        return ToolResult(
            output="\n".join(lines),
            meta={
                "total": len(entries),
                "broken": len(broken),
                "current_receptor": str(current) if current else "",
            },
        )


class SwitchReceptorTool(Tool):
    """切换当前受体，两阶段：不带 confirm 只预演，带 confirm 才真做。"""

    spec = ToolSpec(
        name="switch_receptor",
        description=(
            "这个会话现在用的是哪一份受体，换一份会作废哪些结果？\n"
            "输入：receptor 填受体 handle；confirm 默认 false，只预演影响范围。\n"
            "输出：预演列出会移出默认视图的条目；confirm=true 才真正切换，文件保留在磁盘上。\n"
            "边界：只改默认作用对象，不删除任何产物；旧产物用 registry(include_archived=true) 仍可查到。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "receptor": {
                    "type": "string",
                    "description": "目标受体 handle，如受体 receptor#2；勿传路径",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "true 才执行；默认仅预演",
                },
            },
            "required": ["receptor"],
        },
    )
    primary_argument = "receptor"
    context_argument = "ledger"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments.get("ledger")
        if not isinstance(ledger, SessionLedger):
            return ToolResult(
                output="内核装配问题：switch_receptor 需要一个会话登记表，但这次调用没有拿到。",
                failed=True,
            )
        raw = arguments.get("receptor")
        if not isinstance(raw, str) or not raw.strip():
            return ToolResult(output="缺少参数 receptor（形如 receptor#2）", failed=True)
        confirm = bool(arguments.get("confirm"))

        try:
            target = ledger.get(raw)
            if not isinstance(target.handle, ReceptorHandle):
                return ToolResult(
                    output=(
                        f"参数 receptor 要的是受体，但 {target.handle} 属于 "
                        f"{target.handle.kind}。请检查 handle 是否拿错了。"
                    ),
                    failed=True,
                )
        except Exception as error:  # LedgerError：交回去让模型改参数
            return ToolResult(output=str(error), failed=True)

        current = ledger.current_receptor()
        if current is not None and str(current) == str(target.handle):
            return ToolResult(
                output=f"当前受体已经是 {target.handle}（{target.summary or '无摘要'}），无需切换。",
                meta={"changed": False, "affected": 0},
            )

        # 影响范围**由登记表自己算**（`stale_after`），不在这里重写一遍。
        #
        # 理由不是「少写几行」，而是**预演的数字必须等于真做的数字**——两阶段确认
        # 的全部价值就在这一点上。曾经这里只看直接父项，于是隔层的产物
        # （父项是 ligandset、再往上才是受体）会被搁置却从不出现在预演里：
        # 预演说 3 项，真做说 4 项，多出来的那个**从没被宣布过**。
        #
        # 判「会失效」的依据是血缘，不是名字：产物登记时默认挂当前受体为父项，
        # 所以血缘能追溯到旧受体的就是属于它的。没有血缘的产物无法被识别出来，
        # 这也是登记时自动挂父项那条默认值的意义。
        affected = ledger.stale_after(current) if current is not None else []

        if not confirm:
            lines = [
                f"预演：把当前受体 {current or '（未设定）'} 换成 {target.handle}"
                f"（{target.summary or '无摘要'}）。",
                f"以下 {len(affected)} 项会随切换移出默认视图（不删除，磁盘上的文件保留；"
                "含旧受体自身）：",
                render_entries(affected) if affected else "-（没有）",
                "确认无误后，带 confirm=true 重新调用本工具即可完成切换。",
            ]
            return ToolResult(
                output="\n".join(lines),
                meta={"changed": False, "affected": len(affected), "preview": True},
            )

        archived = ledger.switch_receptor(target.handle)
        lines = [f"已切换到 {target.handle}（{target.summary or '无摘要'}）。"]
        if archived:
            lines.append(f"以下 {len(archived)} 项已搁置（文件仍在磁盘上）：")
            lines.append(render_entries(archived))
        else:
            lines.append("之前没有别的受体，因此没有条目被搁置。")
        lines.append(
            "后续工具默认作用在新受体上。如需引用被搁置的旧产物，"
            "用 registry(include_archived=true) 查看。"
        )
        return ToolResult(
            output="\n".join(lines),
            meta={"changed": True, "affected": len(archived)},
        )


class _BadKind:
    """`kind` 参数写错时的哨兵值（可以是 None 之外的任何非字符串标记）。"""

    def __repr__(self) -> str:  # pragma: no cover - 只用于防御性报错
        return "<bad kind>"


_BAD_KIND = _BadKind()


def _read_kind(raw: Any) -> Kind | None | _BadKind:
    """读 `kind` 参数：留空返回 None，认不出来的返回哨兵。

    **不在这里抛异常**：它是模型可能写错的参数，报错要能回灌给它自纠。
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        candidate = raw.strip().lower()
        if candidate in ("receptor", "ligandset", "artifact"):
            return candidate  # type: ignore[return-value]
    return _BAD_KIND


def domain_tools() -> list[Tool]:
    """这组模块登记的全部工具，按装配顺序。"""
    return [RegistryTool(), SwitchReceptorTool()]

if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))
