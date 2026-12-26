"""统一工具结果投影（C3 v1.0.0）。

本模块只做纯函数式投影：给定原始文本、格式、预算与结果引用元数据，产出
模型可见文本、原始内容区间（``visible_ranges`` / ``omitted_ranges``）与省略
说明。它不读会话、不写磁盘，也不做权限判定；权限、版本与过期由
``result_store.py`` 与 ``read_cache.py`` 负责。

投影规则（契约 C3.2）：

- JSON 只按完整字段/记录生成合法子集，不截断字符串；放不下时给出定位。
- CSV 正确解析引号内换行，保留表头与完整记录。
- 表格保留列名与完整行，并标明省略行范围。
- 错误日志优先保留异常类型、消息与必要上下文。
- 普通文本按行分页，不制造“看起来完整”的假象。

所有 ``visible_ranges`` / ``omitted_ranges`` 都是原始文本上的半开区间
``[start, end)``（Unicode 码点口径），互不重叠并覆盖 ``[0, total_chars)``；
``visible_chars`` 等于 ``visible_ranges`` 长度之和。省略说明、定位文字与
JSON 投影元数据是投影层生成的附加文本，不计入原始内容区间。
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

RESULT_FORMATS = ("json", "csv", "table", "log", "text")
DEFAULT_READ_ENTRY = "read"
_WS = " \t\r\n"
_DECODER = json.JSONDecoder()


@dataclass(frozen=True)
class ResultMeta:
    """投影所需的结果引用元数据（只含已核实状态，不含正文）。"""

    result_id: str = ""
    version: str = ""
    source_complete: bool = True
    recoverable: bool = True
    expiry: str = ""
    read_entry: str = DEFAULT_READ_ENTRY
    read_interface_available: bool = True
    unavailable_reason: str = ""
    observed_chars: int | None = None
    status: str = "success"


@dataclass(frozen=True)
class Projection:
    """一次投影的结果。``text`` 是实际给模型/读取方看的文本。"""

    text: str
    format: str
    total_chars: int
    visible_ranges: list[list[int]]
    omitted_ranges: list[list[int]]
    visible_chars: int
    complete: bool
    closed: bool = True
    notice: str = ""
    omitted_records: list[list[int]] = field(default_factory=list)
    omitted_lines: list[list[int]] = field(default_factory=list)
    locator: str = ""
    next_offset: int | None = None
    next_line: int | None = None
    next_record: int | None = None
    selector: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class SelectorError(ValueError):
    """读取选择器不合法或越界。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def line_spans(text: str) -> list[tuple[int, int]]:
    """每行（含换行符）在原文中的半开区间。空文本没有行。"""
    if not text:
        return []
    spans: list[tuple[int, int]] = []
    pos = 0
    for line in text.splitlines(keepends=True):
        end = pos + len(line)
        spans.append((pos, end))
        pos = end
    if pos < len(text):
        spans.append((pos, len(text)))
    return spans


def _merge_overlapping(ranges: Iterable[Sequence[int]], total: int) -> list[list[int]]:
    cleaned: list[tuple[int, int]] = []
    for raw in ranges:
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            continue
        try:
            start = int(raw[0])
            end = int(raw[1])
        except (TypeError, ValueError):
            continue
        start = max(0, min(total, start))
        end = max(0, min(total, end))
        if end > start:
            cleaned.append((start, end))
    cleaned.sort()
    merged: list[list[int]] = []
    for start, end in cleaned:
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def complement_ranges(visible: Iterable[Sequence[int]], total: int) -> list[list[int]]:
    """``[0, total)`` 中未被可见区间覆盖的部分。"""
    merged = _merge_overlapping(visible, total)
    omitted: list[list[int]] = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            omitted.append([cursor, start])
        cursor = max(cursor, end)
    if cursor < total:
        omitted.append([cursor, total])
    return omitted


def _visible_chars(ranges: Iterable[Sequence[int]]) -> int:
    return sum(max(0, int(end) - int(start)) for start, end in ranges)


def _ranges_text(ranges: Iterable[Sequence[int]], limit: int = 4) -> str:
    items = [f"[{int(start)},{int(end)})" for start, end in ranges]
    if not items:
        return "无"
    if len(items) > limit:
        return "、".join(items[:limit]) + f" 等 {len(items)} 段"
    return "、".join(items)


def _collapse_indices(indices: Iterable[int]) -> list[list[int]]:
    """把 1-based 连续编号折叠成闭区间列表（如 5,6,7 -> [5,7]）。"""
    ordered = sorted(set(int(item) for item in indices))
    if not ordered:
        return []
    out: list[list[int]] = []
    start = end = ordered[0]
    for value in ordered[1:]:
        if value == end + 1:
            end = value
        else:
            out.append([start, end])
            start = end = value
    out.append([start, end])
    return out


def _read_command(meta: ResultMeta, selector_hint: str = "") -> str:
    entry = (meta.read_entry or DEFAULT_READ_ENTRY).strip()
    parts = [entry, f"result_id={meta.result_id}"]
    if selector_hint:
        parts.append(selector_hint)
    return " ".join(part for part in parts if part)


def build_recovery_notice(
    meta: ResultMeta,
    visible_ranges: Iterable[Sequence[int]],
    omitted_ranges: Iterable[Sequence[int]],
    *,
    selector_hint: str = "",
) -> str:
    """只在实际有省略时生成的恢复说明。

    说明只取当前已核实状态：可恢复才给出读取入口；采集端不完整时明确
    “无法恢复完整范围”；不可恢复时不提供虚假入口。
    """
    omitted = [list(item) for item in omitted_ranges]
    if not omitted and meta.source_complete:
        return ""
    visible = [list(item) for item in visible_ranges]
    omitted_text = _ranges_text(omitted) if omitted else "采集时已丢失部分"
    head = f"当前展示的是 {_ranges_text(visible)}，省略范围为 {omitted_text}。"
    display_note = (
        "本条工具输出按展示预算裁剪：这是单条结果的显示裁剪，"
        "不是任务上下文折叠；其他步骤是否折叠以上下文中的折叠提示为准。"
    )
    if not meta.source_complete:
        saved = ""
        if meta.read_interface_available and meta.result_id:
            saved = f"已保存部分可按 {_read_command(meta, selector_hint)} 读取可核实片段。"
        return (
            display_note
            + head
            + "原始内容在采集时已不完整，无法恢复完整范围。"
            + saved
            + "现有内容足以回答时直接使用；若原始内容已丢失，请明确说明可核实范围。"
            "不要仅因显示不全就重跑已成功的程序；只有结果不可恢复或缺少关键字段时才重跑，"
            "且不要重新生成整份分析。"
        )
    if meta.recoverable and meta.read_interface_available and meta.result_id:
        version = f"，version={meta.version}" if meta.version else ""
        return (
            display_note
            + head
            + f"原始结果已保存（result_id={meta.result_id}{version}），"
            + f"可用 {_read_command(meta, selector_hint)} 按行区间、记录或字段按需读取。"
            "现有内容足以回答时直接使用；缺少关键字段时只读取对应片段；"
            "不要仅因显示不全就重跑已成功的程序；只有结果不可恢复或缺少关键字段时才重跑，"
            "且不要重新生成整份分析。"
        )
    reason = meta.unavailable_reason
    if not reason:
        reason = "结果已过期" if meta.expiry else "当前不可恢复"
    return (
        display_note
        + head
        + f"原始结果当前不可恢复（{reason}），不提供读取入口。"
        + "请基于可见内容作答；若内容不足，请明确说明可核实范围。"
        "不要仅因显示不全就重跑已成功的程序；只有结果不可恢复或缺少关键字段时才重跑，"
        "且不要重新生成整份分析。"
    )


def _locator_text(
    meta: ResultMeta,
    total_chars: int,
    budget: int,
    *,
    detail: str = "",
    selector_hint: str = "",
) -> str:
    rid = meta.result_id or "未绑定"
    parts = [
        f"[结果定位] result_id={rid}，原始内容共 {total_chars} 字符；"
        f"预算 {budget} 不足以容纳完整记录。",
        "这是单条工具输出的展示裁剪，不是任务上下文折叠。",
    ]
    if detail:
        parts.append(detail)
    if not meta.source_complete:
        parts.append("原始内容在采集时已不完整，无法恢复完整范围。")
    elif meta.recoverable and meta.read_interface_available and meta.result_id:
        parts.append(f"请用 {_read_command(meta, selector_hint)} 按需读取；"
                     "不要仅因展示不全重跑已成功的程序。")
    else:
        reason = meta.unavailable_reason or "当前不可恢复"
        parts.append(f"原始结果当前不可恢复（{reason}）。")
    return " ".join(parts)


@dataclass(frozen=True)
class CsvRecord:
    start: int
    end: int
    raw: str
    fields: list[str]


@dataclass(frozen=True)
class CsvData:
    header: CsvRecord
    rows: list[CsvRecord]
    delimiter: str = ","


@dataclass(frozen=True)
class TableRow:
    start: int
    end: int
    raw: str
    cells: list[str]


@dataclass(frozen=True)
class TableData:
    header: TableRow
    separator: TableRow | None
    rows: list[TableRow]
    malformed: list[TableRow]


@dataclass(frozen=True)
class JsonEntry:
    key: str
    key_start: int
    value_start: int
    value_end: int
    span: tuple[int, int]
    value: Any


@dataclass(frozen=True)
class JsonStructure:
    kind: str  # object | array | scalar
    start: int
    end: int
    entries: list[JsonEntry] = field(default_factory=list)
    elements: list[tuple[int, int, Any]] = field(default_factory=list)
    list_key: str = ""
    list_elements: list[tuple[int, int, Any]] = field(default_factory=list)


def scan_csv_records(text: str) -> list[tuple[int, int]]:
    """按 CSV 引号规则切记录，正确跨过引号内换行与转义引号。"""
    records: list[tuple[int, int]] = []
    start = 0
    index = 0
    in_quotes = False
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            if in_quotes and index + 1 < length and text[index + 1] == '"':
                index += 2
                continue
            in_quotes = not in_quotes
            index += 1
            continue
        if char == "\n" and not in_quotes:
            end = index + 1
            records.append((start, end))
            start = end
        index += 1
    if start < length:
        records.append((start, length))
    return records


def _csv_delimiter(header: str) -> str:
    counts = {delimiter: header.count(delimiter) for delimiter in (",", "\t", ";")}
    best = max(counts, key=lambda key: counts[key])
    return best if counts[best] > 0 else ","


def parse_csv(text: str) -> CsvData | None:
    records: list[CsvRecord] = []
    for start, end in scan_csv_records(text):
        raw = text[start:end]
        if not raw.strip():
            continue
        try:
            rows = list(csv.reader(io.StringIO(raw)))
        except csv.Error:
            return None
        if not rows:
            continue
        fields = rows[0]
        records.append(CsvRecord(start, end, raw, fields))
    if len(records) < 2:
        return None
    header = records[0]
    if len(header.fields) < 2:
        return None
    delimiter = _csv_delimiter(header.raw.splitlines()[0] if header.raw else header.raw)
    rows = records[1:]
    consistent = sum(1 for row in rows if len(row.fields) == len(header.fields))
    if consistent < max(1, int(len(rows) * 0.8)):
        return None
    return CsvData(header=header, rows=rows, delimiter=delimiter)


def _split_table_row(raw: str) -> list[str]:
    text = raw.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    cells: list[str] = []
    current: list[str] = []
    escaped = False
    for char in text:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\":
            escaped = True
            current.append(char)
            continue
        if char == "|":
            cells.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    cells.append("".join(current).strip())
    return cells


_TABLE_SEPARATOR = re.compile(r"^:?-{2,}:?$")


def parse_table(text: str) -> TableData | None:
    spans = line_spans(text)
    non_empty: list[tuple[int, int, str]] = []
    for start, end in spans:
        raw = text[start:end]
        if raw.strip():
            non_empty.append((start, end, raw))
    if len(non_empty) < 2:
        return None
    header_raw = non_empty[0][2]
    if "|" not in header_raw:
        return None
    header_cells = _split_table_row(header_raw)
    if len(header_cells) < 2:
        return None
    second = non_empty[1][2]
    second_cells = _split_table_row(second)
    is_separator = (
        len(second_cells) == len(header_cells)
        and all(_TABLE_SEPARATOR.match(cell.strip()) for cell in second_cells)
    )
    if not is_separator:
        return None
    header = TableRow(non_empty[0][0], non_empty[0][1], header_raw, header_cells)
    separator = TableRow(non_empty[1][0], non_empty[1][1], second, second_cells)
    rows: list[TableRow] = []
    malformed: list[TableRow] = []
    for start, end, raw in non_empty[2:]:
        if "|" not in raw:
            malformed.append(TableRow(start, end, raw, []))
            continue
        cells = _split_table_row(raw)
        row = TableRow(start, end, raw, cells)
        if len(cells) != len(header_cells):
            malformed.append(row)
        else:
            rows.append(row)
    return TableData(header=header, separator=separator, rows=rows, malformed=malformed)


def _looks_like_log(text: str) -> bool:
    if "Traceback (most recent call last)" in text:
        return True
    pattern = re.compile(
        r"^\s*(?:\d{4}-\d{2}-\d{2}[T ][^ ]+\s+)?"
        r"(?:INFO|WARNING|WARN|ERROR|FATAL|CRITICAL|DEBUG)\b",
        re.MULTILINE,
    )
    return len(pattern.findall(text)) >= 2


def detect_format(text: str, *, hint: str = "", tool_name: str = "") -> str:
    """识别原始内容格式；``hint`` 为工具显式声明的格式时优先。"""
    if hint in RESULT_FORMATS:
        return hint
    if not isinstance(text, str) or not text.strip():
        return "text"
    stripped = text.strip()
    if stripped[0] in "{[":
        try:
            json.loads(stripped)
            return "json"
        except (ValueError, TypeError):
            pass
    if parse_table(text) is not None:
        return "table"
    if parse_csv(text) is not None:
        return "csv"
    if _looks_like_log(text):
        return "log"
    return "text"


def _skip_ws(text: str, index: int, end: int | None = None) -> int:
    limit = len(text) if end is None else end
    while index < limit and text[index] in _WS:
        index += 1
    return index


def _parse_json_object_entries(
    text: str, start: int, end: int | None = None
) -> tuple[list[JsonEntry], int]:
    limit = len(text) if end is None else end
    index = _skip_ws(text, start, limit)
    if index >= limit or text[index] != "{":
        raise ValueError("not a JSON object")
    index += 1
    entries: list[JsonEntry] = []
    while True:
        index = _skip_ws(text, index, limit)
        if index >= limit:
            raise ValueError("unterminated JSON object")
        if text[index] == "}":
            return entries, index + 1
        key_start = index
        key, after_key = _DECODER.raw_decode(text, index)
        if not isinstance(key, str):
            raise ValueError("object key must be string")
        index = _skip_ws(text, after_key, limit)
        if index >= limit or text[index] != ":":
            raise ValueError("missing colon")
        index = _skip_ws(text, index + 1, limit)
        value_start = index
        value, value_end = _DECODER.raw_decode(text, index)
        entries.append(
            JsonEntry(
                key=key,
                key_start=key_start,
                value_start=value_start,
                value_end=value_end,
                span=(key_start, value_end),
                value=value,
            )
        )
        index = _skip_ws(text, value_end, limit)
        if index >= limit:
            raise ValueError("unterminated JSON object")
        if text[index] == ",":
            index += 1
            continue
        if text[index] == "}":
            return entries, index + 1
        raise ValueError("unexpected token in JSON object")


def _parse_json_list_elements(
    text: str, start: int, end: int | None = None
) -> tuple[list[tuple[int, int, Any]], int]:
    limit = len(text) if end is None else end
    index = _skip_ws(text, start, limit)
    if index >= limit or text[index] != "[":
        raise ValueError("not a JSON array")
    index += 1
    elements: list[tuple[int, int, Any]] = []
    while True:
        index = _skip_ws(text, index, limit)
        if index >= limit:
            raise ValueError("unterminated JSON array")
        if text[index] == "]":
            return elements, index + 1
        value_start = index
        value, value_end = _DECODER.raw_decode(text, index)
        elements.append((value_start, value_end, value))
        index = _skip_ws(text, value_end, limit)
        if index >= limit:
            raise ValueError("unterminated JSON array")
        if text[index] == ",":
            index += 1
            continue
        if text[index] == "]":
            return elements, index + 1
        raise ValueError("unexpected token in JSON array")


_LIST_KEYS = ("records", "items", "rows", "results", "data")


def parse_json_structure(text: str) -> JsonStructure | None:
    index = _skip_ws(text, 0)
    if index >= len(text):
        return None
    try:
        if text[index] == "{":
            entries, end = _parse_json_object_entries(text, index)
            list_key = ""
            list_elements: list[tuple[int, int, Any]] = []
            chosen: JsonEntry | None = None
            for preferred in _LIST_KEYS:
                for entry in entries:
                    if entry.key == preferred and isinstance(entry.value, list):
                        chosen = entry
                        break
                if chosen is not None:
                    break
            if chosen is None:
                for entry in entries:
                    if isinstance(entry.value, list):
                        chosen = entry
                        break
            if chosen is not None:
                list_key = chosen.key
                list_elements, _ = _parse_json_list_elements(
                    text, chosen.value_start, chosen.value_end
                )
            return JsonStructure(
                kind="object",
                start=index,
                end=end,
                entries=entries,
                list_key=list_key,
                list_elements=list_elements,
            )
        if text[index] == "[":
            elements, end = _parse_json_list_elements(text, index)
            return JsonStructure(
                kind="array", start=index, end=end, elements=elements
            )
        value, end = _DECODER.raw_decode(text, index)
        return JsonStructure(kind="scalar", start=index, end=end, elements=[(index, end, value)])
    except (ValueError, TypeError):
        return None


def _json_path_tokens(path: str) -> list[str | int]:
    tokens: list[str | int] = []
    for part in str(path).split("."):
        part = part.strip()
        if not part:
            continue
        match = re.match(r"^([^\[\]]*)((?:\[\d+\])*)$", part)
        if not match:
            raise SelectorError(f"invalid_field_path:{path}")
        name, indexes = match.groups()
        if name:
            tokens.append(name)
        for item in re.findall(r"\[(\d+)\]", indexes):
            tokens.append(int(item))
    if not tokens:
        raise SelectorError("empty_field_path")
    return tokens


def _find_json_path_span(
    text: str, structure: JsonStructure, path: str
) -> tuple[int, int, Any] | None:
    tokens = _json_path_tokens(path)
    current_start = structure.start
    current_end = structure.end
    current_kind = structure.kind
    current_value: Any = None
    if current_kind == "object":
        entries, _ = _parse_json_object_entries(text, current_start, current_end)
        current_value = {entry.key: entry.value for entry in entries}
    elif current_kind == "array":
        elements, _ = _parse_json_list_elements(text, current_start, current_end)
        current_value = [item[2] for item in elements]
    else:
        current_value = structure.elements[0][2] if structure.elements else None
    for token in tokens:
        if current_kind == "object":
            entries, _ = _parse_json_object_entries(text, current_start, current_end)
            found = next((entry for entry in entries if entry.key == str(token)), None)
            if found is None:
                return None
            current_start, current_end = found.value_start, found.value_end
            current_value = found.value
        elif current_kind == "array":
            elements, _ = _parse_json_list_elements(text, current_start, current_end)
            if not isinstance(token, int) or token < 0 or token >= len(elements):
                return None
            start, end, value = elements[token]
            current_start, current_end = start, end
            current_value = value
        else:
            return None
        index = _skip_ws(text, current_start, current_end)
        if index < current_end and text[index] == "{":
            current_kind = "object"
        elif index < current_end and text[index] == "[":
            current_kind = "array"
        else:
            current_kind = "scalar"
    return current_start, current_end, current_value


def _full_projection(
    text: str, fmt: str, budget: int, meta: ResultMeta | None = None
) -> Projection | None:
    total = len(text)
    if total > budget:
        return None
    projection = Projection(
        text=text,
        format=fmt,
        total_chars=total,
        visible_ranges=[[0, total]] if total else [],
        omitted_ranges=[],
        visible_chars=total,
        complete=True,
        closed=True,
    )
    if meta is not None and not meta.source_complete:
        notice = build_recovery_notice(meta, projection.visible_ranges, [])
        if notice:
            candidate = text + ("\n" + notice if text else notice)
            if len(candidate) > budget:
                return None
            return Projection(
                text=candidate,
                format=fmt,
                total_chars=total,
                visible_ranges=projection.visible_ranges,
                omitted_ranges=[],
                visible_chars=total,
                complete=True,
                closed=True,
                notice=notice,
            )
    return projection


def _json_projection_meta(
    meta: ResultMeta,
    total: int,
    visible: list[list[int]],
    omitted: list[list[int]],
    omitted_records: list[list[int]],
    notice: str,
    omitted_fields: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "result_id": meta.result_id,
        "version": meta.version,
        "total_chars": total,
        "visible_ranges": visible,
        "omitted_ranges": omitted,
        "omitted_records": omitted_records,
        "source_complete": meta.source_complete,
        "recoverable": meta.recoverable,
    }
    if omitted_fields:
        payload["omitted_fields"] = omitted_fields
    if notice:
        payload["recovery"] = notice
    return payload


def _project_json(text: str, budget: int, meta: ResultMeta) -> Projection:
    total = len(text)
    full = _full_projection(text, "json", budget, meta)
    if full is not None:
        return full
    structure = parse_json_structure(text)
    if structure is None:
        locator = _locator_text(meta, total, budget, detail="原始 JSON 无法解析，不伪造闭合结构。")
        return Projection(
            text=locator,
            format="json",
            total_chars=total,
            visible_ranges=[],
            omitted_ranges=[[0, total]] if total else [],
            visible_chars=0,
            complete=False,
            closed=False,
            locator=locator,
        )
    if structure.kind == "scalar":
        locator = _locator_text(meta, total, budget, detail="JSON 标量无法生成完整记录子集。")
        return Projection(
            text=locator,
            format="json",
            total_chars=total,
            visible_ranges=[],
            omitted_ranges=[[0, total]] if total else [],
            visible_chars=0,
            complete=False,
            closed=False,
            locator=locator,
        )

    if structure.kind == "object":
        entries = structure.entries
        list_entry = next(
            (entry for entry in entries if entry.key == structure.list_key), None
        )
        field_candidates = [entry for entry in entries if entry is not list_entry]
        record_candidates = list(structure.list_elements)
        selected_fields: list[JsonEntry] = []
        selected_records: list[tuple[int, int, Any]] = []
        reserve = min(700, max(120, budget // 4))
        used = 0
        limit = max(0, budget - reserve)
        small_fields = []
        large_fields = []
        for entry in field_candidates:
            serialized = json.dumps(entry.value, ensure_ascii=False, separators=(",", ":"))
            cost = len(entry.key) + len(serialized) + 6
            if cost <= max(256, budget // 16):
                small_fields.append((entry, cost))
            else:
                large_fields.append((entry, cost))
        for entry, cost in small_fields:
            if used + cost <= limit:
                selected_fields.append(entry)
                used += cost
        for element in record_candidates:
            start, end, value = element
            serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            if used + len(serialized) + 2 <= limit:
                selected_records.append(element)
                used += len(serialized) + 2
        for entry, cost in large_fields:
            if used + cost <= limit:
                selected_fields.append(entry)
                used += cost

        def build_output() -> tuple[str, list[list[int]], list[list[int]], list[list[int]], str, list[str]]:
            out: dict[str, Any] = {}
            selected_field_keys = {entry.key for entry in selected_fields}
            selected_record_spans = {(start, end) for start, end, _ in selected_records}
            omitted_spans: list[list[int]] = []
            for entry in entries:
                if entry is list_entry:
                    out[entry.key] = [value for _, _, value in selected_records]
                    for start, end, _ in record_candidates:
                        if (start, end) not in selected_record_spans:
                            omitted_spans.append([start, end])
                elif entry.key in selected_field_keys:
                    out[entry.key] = entry.value
                else:
                    omitted_spans.append([entry.key_start, entry.value_end])
            omitted = _merge_overlapping(omitted_spans, total)
            visible = complement_ranges(omitted, total)
            omitted_records = _collapse_indices(
                index + 1
                for index, (start, end, _) in enumerate(record_candidates)
                if (start, end) not in selected_record_spans
            )
            omitted_fields = [
                entry.key for entry in field_candidates if entry.key not in selected_field_keys
            ]
            notice = build_recovery_notice(meta, visible, omitted)
            out["_projection"] = _json_projection_meta(
                meta, total, visible, omitted, omitted_records, notice, omitted_fields
            )
            rendered = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
            return rendered, visible, omitted, omitted_records, notice, omitted_fields

        rendered, visible, omitted, omitted_records, notice, omitted_fields = build_output()
        while len(rendered) > budget and selected_records:
            selected_records.pop()
            rendered, visible, omitted, omitted_records, notice, omitted_fields = build_output()
        while len(rendered) > budget and selected_fields:
            selected_fields.pop()
            rendered, visible, omitted, omitted_records, notice, omitted_fields = build_output()
        if len(rendered) > budget:
            locator = _locator_text(
                meta,
                total,
                budget,
                detail=f"省略字段：{','.join(omitted_fields) or '无'}；省略记录：{omitted_records}。",
                selector_hint="record=1",
            )
            return Projection(
                text=locator,
                format="json",
                total_chars=total,
                visible_ranges=[],
                omitted_ranges=[[0, total]] if total else [],
                visible_chars=0,
                complete=False,
                closed=False,
                notice=notice,
                omitted_records=omitted_records,
                locator=locator,
            )
        return Projection(
            text=rendered,
            format="json",
            total_chars=total,
            visible_ranges=visible,
            omitted_ranges=omitted,
            visible_chars=_visible_chars(visible),
            complete=not omitted,
            closed=True,
            notice=notice,
            omitted_records=omitted_records,
            extra={"omitted_fields": omitted_fields},
        )

    elements = structure.elements
    selected: list[tuple[int, int, Any]] = []
    reserve = min(700, max(120, budget // 4))
    used = 0
    for element in elements:
        start, end, value = element
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if used + len(serialized) + 2 <= max(0, budget - reserve):
            selected.append(element)
            used += len(serialized) + 2

    def build_array() -> tuple[str, list[list[int]], list[list[int]], list[list[int]], str]:
        selected_spans = {(start, end) for start, end, _ in selected}
        omitted = _merge_overlapping(
            [[start, end] for start, end, _ in elements if (start, end) not in selected_spans],
            total,
        )
        visible = complement_ranges(omitted, total)
        omitted_records = _collapse_indices(
            index + 1
            for index, (start, end, _) in enumerate(elements)
            if (start, end) not in selected_spans
        )
        notice = build_recovery_notice(meta, visible, omitted)
        payload = {
            "_projection": _json_projection_meta(
                meta, total, visible, omitted, omitted_records, notice
            ),
            "items": [value for _, _, value in selected],
        }
        return (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            visible,
            omitted,
            omitted_records,
            notice,
        )

    rendered, visible, omitted, omitted_records, notice = build_array()
    while len(rendered) > budget and selected:
        selected.pop()
        rendered, visible, omitted, omitted_records, notice = build_array()
    if len(rendered) > budget:
        locator = _locator_text(meta, total, budget, selector_hint="record=1")
        return Projection(
            text=locator,
            format="json",
            total_chars=total,
            visible_ranges=[],
            omitted_ranges=[[0, total]] if total else [],
            visible_chars=0,
            complete=False,
            closed=False,
            notice=notice,
            omitted_records=omitted_records,
            locator=locator,
        )
    return Projection(
        text=rendered,
        format="json",
        total_chars=total,
        visible_ranges=visible,
        omitted_ranges=omitted,
        visible_chars=_visible_chars(visible),
        complete=not omitted,
        closed=True,
        notice=notice,
        omitted_records=omitted_records,
    )


def _build_line_projection(
    text: str,
    fmt: str,
    budget: int,
    meta: ResultMeta,
    selected_indices: list[int],
    spans: list[tuple[int, int]],
    *,
    header_spans: list[tuple[int, int]] | None = None,
    separator_spans: list[tuple[int, int]] | None = None,
    marker: bool = True,
    note_suffix: str = "",
    priority: set[int] | None = None,
    append_notice: bool = True,
) -> Projection:
    """通用行选择投影（日志/普通文本/表格共用）。"""
    total = len(text)
    ordered = sorted(set(selected_indices))

    def build() -> tuple[str, list[list[int]], list[list[int]], list[list[int]], str]:
        visible: list[list[int]] = []
        for start, end in header_spans or []:
            visible.append([start, end])
        for start, end in separator_spans or []:
            visible.append([start, end])
        chunks: list[str] = []
        if header_spans:
            chunks.extend(text[start:end] for start, end in header_spans)
        if separator_spans:
            chunks.extend(text[start:end] for start, end in separator_spans)
        previous_end: int | None = None
        for index in ordered:
            start, end = spans[index]
            if marker and previous_end is not None and start > previous_end:
                gap = [previous_end, start]
                chunks.append(f"\n[省略 {_ranges_text([gap])}]\n")
            chunks.append(text[start:end])
            visible.append([start, end])
            previous_end = end
        visible = _merge_overlapping(visible, total)
        omitted = complement_ranges(visible, total)
        ordered_set = set(ordered)
        omitted_lines = _collapse_indices(
            index + 1 for index in range(len(spans)) if index not in ordered_set
        )
        hint = ""
        if omitted_lines:
            hint = f"lines={omitted_lines[0][0]}"
        notice = build_recovery_notice(meta, visible, omitted, selector_hint=hint)
        body = "".join(chunks)
        if body and not body.endswith("\n"):
            body += "\n"
        if notice and append_notice:
            body += f"{note_suffix}{notice}" if note_suffix else notice
        return body, visible, omitted, omitted_lines, notice

    body, visible, omitted, omitted_lines, notice = build()
    keep = set(priority or ())
    while len(body) > budget and ordered:
        oversized = [
            index for index in ordered
            if spans[index][1] - spans[index][0] > budget // 2
        ]
        if oversized:
            candidates = oversized
        else:
            candidates = [index for index in ordered if index not in keep] or list(ordered)
        largest = max(candidates, key=lambda index: (spans[index][1] - spans[index][0], index))
        ordered.remove(largest)
        body, visible, omitted, omitted_lines, notice = build()
    if len(body) > budget or (total > 0 and not visible):
        locator = _locator_text(meta, total, budget, selector_hint="lines=1")
        return Projection(
            text=locator,
            format=fmt,
            total_chars=total,
            visible_ranges=[],
            omitted_ranges=[[0, total]] if total else [],
            visible_chars=0,
            complete=False,
            closed=False,
            notice=notice,
            omitted_lines=omitted_lines,
            locator=locator,
        )
    return Projection(
        text=body,
        format=fmt,
        total_chars=total,
        visible_ranges=visible,
        omitted_ranges=omitted,
        visible_chars=_visible_chars(visible),
        complete=not omitted,
        closed=True,
        notice=notice,
        omitted_lines=omitted_lines,
    )


def _project_csv(text: str, budget: int, meta: ResultMeta) -> Projection:
    total = len(text)
    full = _full_projection(text, "csv", budget, meta)
    if full is not None:
        return full
    data = parse_csv(text)
    if data is None:
        locator = _locator_text(meta, total, budget, detail="CSV 无法按引号规则解析，不伪造记录。")
        return Projection(
            text=locator,
            format="csv",
            total_chars=total,
            visible_ranges=[],
            omitted_ranges=[[0, total]] if total else [],
            visible_chars=0,
            complete=False,
            closed=False,
            locator=locator,
        )
    selected: list[int] = list(range(len(data.rows)))

    def build() -> tuple[str, list[list[int]], list[list[int]], list[list[int]], str]:
        visible = [[data.header.start, data.header.end]]
        chunks = [data.header.raw]
        if chunks[-1] and not chunks[-1].endswith(("\n", "\r")):
            chunks[-1] += "\n"
        for position, index in enumerate(selected):
            row = data.rows[index]
            raw = row.raw
            if raw and not raw.endswith(("\n", "\r")) and position != len(selected) - 1:
                raw += "\n"
            chunks.append(raw)
            visible.append([row.start, row.end])
        visible = _merge_overlapping(visible, total)
        omitted = complement_ranges(visible, total)
        ordered_set = set(selected)
        omitted_records = _collapse_indices(
            index + 1 for index in range(len(data.rows)) if index not in ordered_set
        )
        hint = f"record={omitted_records[0][0]}" if omitted_records else ""
        notice = build_recovery_notice(meta, visible, omitted, selector_hint=hint)
        body = "".join(chunks)
        if body and not body.endswith("\n"):
            body += "\n"
        if notice:
            body += f"# {notice}\n"
        return body, visible, omitted, omitted_records, notice

    body, visible, omitted, omitted_records, notice = build()
    while len(body) > budget and selected:
        largest = max(selected, key=lambda index: (data.rows[index].end - data.rows[index].start, index))
        selected.remove(largest)
        body, visible, omitted, omitted_records, notice = build()
    if len(body) > budget:
        locator = _locator_text(meta, total, budget, selector_hint="record=1")
        return Projection(
            text=locator,
            format="csv",
            total_chars=total,
            visible_ranges=[],
            omitted_ranges=[[0, total]] if total else [],
            visible_chars=0,
            complete=False,
            closed=False,
            notice=notice,
            omitted_records=omitted_records,
            locator=locator,
        )
    return Projection(
        text=body,
        format="csv",
        total_chars=total,
        visible_ranges=visible,
        omitted_ranges=omitted,
        visible_chars=_visible_chars(visible),
        complete=not omitted,
        closed=True,
        notice=notice,
        omitted_records=omitted_records,
    )


def _project_table(text: str, budget: int, meta: ResultMeta) -> Projection:
    total = len(text)
    full = _full_projection(text, "table", budget, meta)
    if full is not None:
        return full
    data = parse_table(text)
    if data is None:
        locator = _locator_text(meta, total, budget, detail="表格无法解析，不伪造行。")
        return Projection(
            text=locator,
            format="table",
            total_chars=total,
            visible_ranges=[],
            omitted_ranges=[[0, total]] if total else [],
            visible_chars=0,
            complete=False,
            closed=False,
            locator=locator,
        )
    spans = [(row.start, row.end) for row in data.rows]
    header_spans = [(data.header.start, data.header.end)]
    separator_spans = [(data.separator.start, data.separator.end)] if data.separator else []
    selected = list(range(len(data.rows)))
    projection = _build_line_projection(
        text,
        "table",
        budget,
        meta,
        selected,
        spans,
        header_spans=header_spans,
        separator_spans=separator_spans,
        marker=False,
        note_suffix="\n\n",
    )
    if data.malformed:
        extra = dict(projection.extra)
        extra["malformed_rows"] = len(data.malformed)
        return Projection(
            text=projection.text,
            format=projection.format,
            total_chars=projection.total_chars,
            visible_ranges=projection.visible_ranges,
            omitted_ranges=projection.omitted_ranges,
            visible_chars=projection.visible_chars,
            complete=projection.complete,
            closed=projection.closed,
            notice=projection.notice,
            omitted_lines=projection.omitted_lines,
            locator=projection.locator,
            extra=extra,
        )
    return projection


def _project_log_or_text(text: str, fmt: str, budget: int, meta: ResultMeta) -> Projection:
    total = len(text)
    full = _full_projection(text, fmt, budget, meta)
    if full is not None:
        return full
    spans = line_spans(text)
    if not spans:
        return Projection(
            text="",
            format=fmt,
            total_chars=0,
            visible_ranges=[],
            omitted_ranges=[],
            visible_chars=0,
            complete=True,
        )
    lines = [text[start:end] for start, end in spans]
    if fmt == "log":
        error_markers = (
            "error", "exception", "traceback", "failed", "failure", "fatal",
            "critical", "denied", "refused", "not found", "cannot", "unable",
            "错误", "失败", "异常", "报错", "拒绝", "找不到", "无法",
        )
        key_indices: set[int] = set()
        for index, line in enumerate(lines):
            lowered = line.lower()
            if any(marker in lowered for marker in error_markers) or line.lstrip().startswith(
                ("Traceback", 'File "', "Caused by", "ValueError:", "TypeError:")
            ):
                key_indices.add(index)
        context: set[int] = set()
        for index in key_indices:
            for neighbor in (index - 1, index + 1):
                if 0 <= neighbor < len(lines):
                    context.add(neighbor)
        priority = set(key_indices | context)
        for index in (0, len(lines) - 1):
            if 0 <= index < len(lines):
                priority.add(index)
        selected = list(range(len(lines)))
        if not priority:
            priority = set(range(len(lines)))
    else:
        selected = list(range(len(lines)))
        priority = None
    return _build_line_projection(
        text,
        fmt,
        budget,
        meta,
        selected,
        spans,
        marker=True,
        note_suffix="\n",
        priority=priority,
    )


def project_text(
    text: str,
    *,
    format: str | None = None,
    budget: int = 4000,
    meta: ResultMeta | None = None,
    tool_name: str = "",
) -> Projection:
    """把工具输出投影到 ``budget`` 以内；返回文本与原始区间。"""
    meta = meta or ResultMeta()
    budget = max(1, int(budget))
    fmt = detect_format(text, hint=format or "", tool_name=tool_name)
    if fmt == "json":
        return _project_json(text, budget, meta)
    if fmt == "csv":
        return _project_csv(text, budget, meta)
    if fmt == "table":
        return _project_table(text, budget, meta)
    if fmt == "log":
        return _project_log_or_text(text, "log", budget, meta)
    return _project_log_or_text(text, "text", budget, meta)


def _validate_selector(selector: dict[str, Any]) -> str:
    if not isinstance(selector, dict):
        raise SelectorError("selector_must_be_object")
    kind = str(selector.get("kind") or selector.get("mode") or "").strip()
    if kind not in ("chars", "lines", "records", "record", "field", "full"):
        raise SelectorError(f"unknown_selector_kind:{kind or 'empty'}")
    return kind


def _record_selector_range(selector: dict[str, Any], count: int) -> tuple[int, int]:
    if "index" in selector or "record" in selector:
        raw = selector.get("index", selector.get("record"))
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise SelectorError("record_index_must_be_positive_integer")
        if raw > count:
            raise SelectorError(f"record_out_of_bounds:{raw}>{count}")
        return raw, raw
    start = selector.get("start", 1)
    end = selector.get("end", count)
    if (
        isinstance(start, bool)
        or isinstance(end, bool)
        or not isinstance(start, int)
        or not isinstance(end, int)
        or start < 1
        or end < start
        or end > count
    ):
        raise SelectorError(f"record_range_out_of_bounds:{start}-{end}/{count}")
    return start, end


def _csv_field_spans(raw: str, offset: int, delimiter: str = ",") -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    index = 0
    in_quotes = False
    length = len(raw)
    while index < length:
        char = raw[index]
        if char == '"':
            if in_quotes and index + 1 < length and raw[index + 1] == '"':
                index += 2
                continue
            in_quotes = not in_quotes
            index += 1
            continue
        if char == delimiter and not in_quotes:
            spans.append((offset + start, offset + index))
            start = index + 1
        index += 1
    last_start, last_end = offset + start, offset + length
    while last_end > last_start and raw[last_end - offset - 1] in "\r\n":
        last_end -= 1
    spans.append((last_start, last_end))
    return spans


def _table_cell_spans(raw: str, offset: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    for index, char in enumerate(raw):
        if char == "|":
            spans.append((offset + start, offset + index))
            start = index + 1
    spans.append((offset + start, offset + len(raw)))
    return spans


def _select_from_lines(
    text: str,
    fmt: str,
    selector: dict[str, Any],
    meta: ResultMeta,
    budget: int,
) -> Projection:
    spans = line_spans(text)
    total = len(text)
    start = selector.get("start", selector.get("start_line", 1))
    end = selector.get("end", selector.get("end_line", len(spans)))
    if (
        isinstance(start, bool)
        or isinstance(end, bool)
        or not isinstance(start, int)
        or not isinstance(end, int)
        or start < 1
        or end < start
        or end > len(spans)
    ):
        raise SelectorError(f"line_range_out_of_bounds:{start}-{end}/{len(spans)}")
    selected = list(range(start - 1, end))
    projection = _build_line_projection(
        text,
        fmt,
        budget,
        meta,
        selected,
        spans,
        marker=True,
        note_suffix="\n",
        append_notice=False,
    )
    extra = dict(projection.extra)
    extra["selected_lines"] = [start, end]
    if projection.omitted_lines and end < len(spans):
        extra["next_line"] = end + 1
    return Projection(
        text=projection.text,
        format=projection.format,
        total_chars=projection.total_chars,
        visible_ranges=projection.visible_ranges,
        omitted_ranges=projection.omitted_ranges,
        visible_chars=projection.visible_chars,
        complete=projection.complete,
        closed=projection.closed,
        notice=projection.notice,
        omitted_lines=projection.omitted_lines,
        locator=projection.locator,
        selector=selector,
        extra=extra,
    )


def _select_chars(
    text: str, fmt: str, selector: dict[str, Any], meta: ResultMeta, budget: int
) -> Projection:
    total = len(text)
    start = selector.get("start", 0)
    end = selector.get("end", total)
    if (
        isinstance(start, bool)
        or isinstance(end, bool)
        or not isinstance(start, int)
        or not isinstance(end, int)
        or start < 0
        or end < start
        or end > total
    ):
        raise SelectorError(f"char_range_out_of_bounds:{start}-{end}/{total}")
    selected = text[start:end]
    if len(selected) <= budget:
        visible = [[start, end]] if end > start else []
        omitted = complement_ranges(visible, total)
        return Projection(
            text=selected,
            format=fmt,
            total_chars=total,
            visible_ranges=visible,
            omitted_ranges=omitted,
            visible_chars=_visible_chars(visible),
            complete=not omitted,
            closed=True,
            selector=selector,
            next_offset=end if end < total else None,
            extra={"selected_chars": [start, end]},
        )
    reserve = 240
    take = max(1, min(len(selected), budget - reserve))
    visible = [[start, start + take]]
    omitted = complement_ranges(visible, total)
    notice = build_recovery_notice(
        meta, visible, omitted, selector_hint=f"chars={start + take}-{end}"
    )
    body = selected[:take]
    if len(body) + len(notice) > budget:
        room = max(0, budget - len(notice))
        take = max(1, room)
        visible = [[start, start + take]]
        omitted = complement_ranges(visible, total)
        body = selected[:take]
    body = body + ("\n" + notice if notice else "")
    return Projection(
        text=body,
        format=fmt,
        total_chars=total,
        visible_ranges=visible,
        omitted_ranges=omitted,
        visible_chars=_visible_chars(visible),
        complete=not omitted,
        closed=True,
        notice=notice,
        selector=selector,
        next_offset=start + take if start + take < end else None,
        extra={"selected_chars": [start, start + take]},
    )


def _select_records(
    text: str,
    fmt: str,
    selector: dict[str, Any],
    meta: ResultMeta,
    budget: int,
) -> Projection:
    total = len(text)
    if fmt == "csv":
        data = parse_csv(text)
        if data is None:
            raise SelectorError("csv_parse_failed")
        start, end = _record_selector_range(selector, len(data.rows))
        selected = list(range(start - 1, end))
        chunks = [data.header.raw]
        if chunks[-1] and not chunks[-1].endswith(("\n", "\r")):
            chunks[-1] += "\n"
        visible = [[data.header.start, data.header.end]]
        chosen: list[int] = []
        for index in selected:
            row = data.rows[index]
            candidate = row.raw
            if candidate and not candidate.endswith(("\n", "\r")):
                candidate += "\n"
            if sum(len(item) for item in chunks) + len(candidate) + 260 > budget:
                if chosen:
                    break
                locator = _locator_text(
                    meta, total, budget,
                    detail=f"第 {index + 1} 条记录共 {len(row.raw)} 字符，单条超过预算。",
                    selector_hint=f"record={index + 1} chars=0-",
                )
                return Projection(
                    text=locator, format="csv", total_chars=total,
                    visible_ranges=[], omitted_ranges=[[0, total]] if total else [],
                    visible_chars=0, complete=False, closed=False,
                    locator=locator, selector=selector,
                    extra={"selected_records": [start, end]},
                )
            chunks.append(candidate)
            chosen.append(index)
            visible.append([row.start, row.end])
        visible = _merge_overlapping(visible, total)
        omitted = complement_ranges(visible, total)
        next_record = chosen[-1] + 2 if chosen and chosen[-1] + 2 <= end else (start if not chosen else None)
        notice = build_recovery_notice(
            meta, visible, omitted, selector_hint=f"record={next_record or start}"
        )
        body = "".join(chunks)
        if body and not body.endswith("\n"):
            body += "\n"
        if notice and len(chosen) < len(selected):
            body += f"# {notice}\n"
        return Projection(
            text=body,
            format="csv",
            total_chars=total,
            visible_ranges=visible,
            omitted_ranges=omitted,
            visible_chars=_visible_chars(visible),
            complete=not omitted,
            closed=True,
            notice=notice,
            selector=selector,
            next_record=next_record,
            extra={"selected_records": [start, end]},
        )
    if fmt == "table":
        data = parse_table(text)
        if data is None:
            raise SelectorError("table_parse_failed")
        start, end = _record_selector_range(selector, len(data.rows))
        selected = list(range(start - 1, end))
        spans = [(row.start, row.end) for row in data.rows]
        projection = _build_line_projection(
            text,
            "table",
            budget,
            meta,
            selected,
            spans,
            header_spans=[(data.header.start, data.header.end)],
            separator_spans=[(data.separator.start, data.separator.end)] if data.separator else [],
            marker=False,
            note_suffix="\n\n",
            append_notice=False,
        )
        extra = dict(projection.extra)
        extra["selected_records"] = [start, end]
        next_record = end + 1 if end < len(data.rows) else None
        return Projection(
            text=projection.text,
            format="table",
            total_chars=projection.total_chars,
            visible_ranges=projection.visible_ranges,
            omitted_ranges=projection.omitted_ranges,
            visible_chars=projection.visible_chars,
            complete=projection.complete,
            closed=projection.closed,
            notice=projection.notice,
            omitted_lines=projection.omitted_lines,
            locator=projection.locator,
            selector=selector,
            next_record=next_record,
            extra=extra,
        )
    if fmt == "json":
        return _select_json_records(text, selector, meta, budget)
    raise SelectorError(f"format_has_no_records:{fmt}")


def _select_json_records(
    text: str,
    selector: dict[str, Any],
    meta: ResultMeta,
    budget: int,
) -> Projection:
    total = len(text)
    structure = parse_json_structure(text)
    if structure is None:
        raise SelectorError("json_parse_failed")
    if structure.kind == "object" and structure.list_key:
        items = structure.list_elements
        record_kind = "list"
    elif structure.kind == "object":
        items = [(entry.key_start, entry.value_end, entry.value) for entry in structure.entries]
        record_kind = "object"
    elif structure.kind == "array":
        items = structure.elements
        record_kind = "array"
    else:
        raise SelectorError("json_has_no_records")
    start, end = _record_selector_range(selector, len(items))
    selected = items[start - 1 : end]
    visible = _merge_overlapping([[item[0], item[1]] for item in selected], total)
    omitted = complement_ranges(visible, total)
    notice = build_recovery_notice(meta, visible, omitted, selector_hint=f"record={start}")
    raw = ",".join(text[item[0] : item[1]] for item in selected)
    if record_kind == "object":
        body = "{" + raw + "}"
    else:
        body = "[" + raw + "]"
    if len(body) + (len(notice) + 1 if notice else 0) > budget:
        locator = _locator_text(meta, total, budget, selector_hint=f"record={start}")
        return Projection(
            text=locator,
            format="json",
            total_chars=total,
            visible_ranges=[],
            omitted_ranges=[[0, total]] if total else [],
            visible_chars=0,
            complete=False,
            closed=False,
            notice=notice,
            locator=locator,
            selector=selector,
            extra={"selected_records": [start, end]},
        )
    return Projection(
        text=body,
        format="json",
        total_chars=total,
        visible_ranges=visible,
        omitted_ranges=omitted,
        visible_chars=_visible_chars(visible),
        complete=not omitted,
        closed=True,
        notice=notice,
        selector=selector,
        extra={"selected_records": [start, end]},
    )


def _select_field(
    text: str,
    fmt: str,
    selector: dict[str, Any],
    meta: ResultMeta,
    budget: int,
) -> Projection:
    total = len(text)
    path = selector.get("path", selector.get("field"))
    column = selector.get("column")
    record_raw = selector.get("record", selector.get("index"))
    if fmt == "json":
        if not isinstance(path, str) or not path.strip():
            raise SelectorError("field_path_required")
        structure = parse_json_structure(text)
        if structure is None:
            raise SelectorError("json_parse_failed")
        found = _find_json_path_span(text, structure, path)
        if found is None:
            raise SelectorError(f"field_not_found:{path}")
        start, end, value = found
        raw = text[start:end]
        if len(raw) > budget:
            locator = _locator_text(
                meta, total, budget, detail=f"字段 {path} 共 {len(raw)} 字符，超过单次预算。",
                selector_hint=f"field={path}",
            )
            return Projection(
                text=locator, format="json", total_chars=total,
                visible_ranges=[], omitted_ranges=[[0, total]] if total else [],
                visible_chars=0, complete=False, closed=False, locator=locator,
                selector=selector, extra={"field": path},
            )
        visible = [[start, end]]
        omitted = complement_ranges(visible, total)
        notice = build_recovery_notice(meta, visible, omitted, selector_hint=f"field={path}")
        return Projection(
            text=raw, format="json", total_chars=total,
            visible_ranges=visible, omitted_ranges=omitted,
            visible_chars=_visible_chars(visible), complete=not omitted,
            closed=True, notice=notice, selector=selector,
            extra={"field": path, "value": value},
        )
    if fmt == "csv":
        data = parse_csv(text)
        if data is None:
            raise SelectorError("csv_parse_failed")
        if not isinstance(record_raw, int) or isinstance(record_raw, bool) or record_raw < 1:
            raise SelectorError("field_requires_record_index")
        if record_raw > len(data.rows):
            raise SelectorError(f"record_out_of_bounds:{record_raw}>{len(data.rows)}")
        if not isinstance(column, (str, int)) or isinstance(column, bool):
            raise SelectorError("field_requires_column")
        row = data.rows[record_raw - 1]
        if isinstance(column, str):
            if column in data.header.fields:
                column_index = data.header.fields.index(column)
            elif column.isdigit():
                column_index = int(column) - 1
            else:
                raise SelectorError(f"column_not_found:{column}")
        else:
            column_index = column - 1
        if column_index < 0 or column_index >= len(data.header.fields):
            raise SelectorError("column_out_of_bounds")
        spans = _csv_field_spans(row.raw, row.start, data.delimiter)
        if column_index >= len(spans):
            raise SelectorError("column_out_of_bounds")
        start, end = spans[column_index]
        raw = text[start:end]
        value = row.fields[column_index] if column_index < len(row.fields) else ""
        if len(raw) > budget:
            locator = _locator_text(
                meta, total, budget, detail=f"字段 {column} 共 {len(raw)} 字符，超过单次预算。",
                selector_hint=f"record={record_raw} column={column}",
            )
            return Projection(
                text=locator, format="csv", total_chars=total,
                visible_ranges=[], omitted_ranges=[[0, total]] if total else [],
                visible_chars=0, complete=False, closed=False, locator=locator,
                selector=selector, extra={"record": record_raw, "column": str(column)},
            )
        visible = [[start, end]]
        omitted = complement_ranges(visible, total)
        notice = build_recovery_notice(
            meta, visible, omitted, selector_hint=f"record={record_raw} column={column}"
        )
        return Projection(
            text=raw, format="csv", total_chars=total,
            visible_ranges=visible, omitted_ranges=omitted,
            visible_chars=_visible_chars(visible), complete=not omitted,
            closed=True, notice=notice, selector=selector,
            extra={"record": record_raw, "column": str(column), "value": value},
        )
    if fmt == "table":
        data = parse_table(text)
        if data is None:
            raise SelectorError("table_parse_failed")
        if not isinstance(record_raw, int) or isinstance(record_raw, bool) or record_raw < 1:
            raise SelectorError("field_requires_record_index")
        if record_raw > len(data.rows):
            raise SelectorError(f"record_out_of_bounds:{record_raw}>{len(data.rows)}")
        if not isinstance(column, (str, int)) or isinstance(column, bool):
            raise SelectorError("field_requires_column")
        row = data.rows[record_raw - 1]
        if isinstance(column, str):
            if column in data.header.cells:
                column_index = data.header.cells.index(column)
            elif column.isdigit():
                column_index = int(column) - 1
            else:
                raise SelectorError(f"column_not_found:{column}")
        else:
            column_index = column - 1
        if column_index < 0 or column_index >= len(data.header.cells):
            raise SelectorError("column_out_of_bounds")
        spans = _table_cell_spans(row.raw, row.start)
        cells_spans = spans[1:-1] if len(spans) >= len(data.header.cells) + 1 else spans
        if column_index >= len(cells_spans):
            raise SelectorError("column_out_of_bounds")
        start, end = cells_spans[column_index]
        raw_full = text[start:end]
        raw = raw_full.strip()
        lead = len(raw_full) - len(raw_full.lstrip())
        start = start + lead
        end = start + len(raw)
        value = row.cells[column_index] if column_index < len(row.cells) else ""
        visible = [[start, end]] if end > start else []
        omitted = complement_ranges(visible, total)
        notice = build_recovery_notice(
            meta, visible, omitted, selector_hint=f"record={record_raw} column={column}"
        )
        return Projection(
            text=raw, format="table", total_chars=total,
            visible_ranges=visible, omitted_ranges=omitted,
            visible_chars=_visible_chars(visible), complete=not omitted,
            closed=True, notice=notice, selector=selector,
            extra={"record": record_raw, "column": str(column), "value": value},
        )
    raise SelectorError(f"format_has_no_fields:{fmt}")


def select_text(
    text: str,
    *,
    format: str | None = None,
    selector: dict[str, Any],
    budget: int = 4000,
    meta: ResultMeta | None = None,
    tool_name: str = "",
) -> Projection:
    """按选择器取回内容片段，返回原文区间与省略范围。

    选择器 ``kind``：``chars``（0-based 半开区间）、``lines``（1-based 闭区间）、
    ``records``/``record``（1-based 记录，``record`` 等价单条）、``field``
    （JSON 路径或 CSV/表格的 record+column）、``full``（完整内容）。
    """
    meta = meta or ResultMeta()
    budget = max(1, int(budget))
    fmt = detect_format(text, hint=format or "", tool_name=tool_name)
    kind = _validate_selector(selector)
    if kind == "full":
        full = _full_projection(text, fmt, budget, meta)
        if full is not None:
            return full
        locator = _locator_text(
            meta, len(text), budget,
            detail="全文超过单次预算，请按页完整遍历（chars/lines/records）。",
            selector_hint="chars=0-",
        )
        return Projection(
            text=locator,
            format=fmt,
            total_chars=len(text),
            visible_ranges=[],
            omitted_ranges=[[0, len(text)]] if text else [],
            visible_chars=0,
            complete=False,
            closed=False,
            locator=locator,
            selector=selector,
        )
    if kind == "chars":
        return _select_chars(text, fmt, selector, meta, budget)
    if kind == "lines":
        return _select_from_lines(text, fmt, selector, meta, budget)
    if kind in ("records", "record"):
        return _select_records(text, fmt, selector, meta, budget)
    if kind == "field":
        return _select_field(text, fmt, selector, meta, budget)
    raise SelectorError(f"unknown_selector_kind:{kind}")


__all__ = [
    "DEFAULT_READ_ENTRY",
    "Projection",
    "RESULT_FORMATS",
    "ResultMeta",
    "SelectorError",
    "build_recovery_notice",
    "complement_ranges",
    "detect_format",
    "line_spans",
    "parse_csv",
    "parse_json_structure",
    "parse_table",
    "project_text",
    "scan_csv_records",
    "select_text",
]
