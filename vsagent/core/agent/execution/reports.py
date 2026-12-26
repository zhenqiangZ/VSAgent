"""从跑完的子会话生成 `AgentReport`。

**不调用模型。** 报告的内容来自可以机械读到的东西：

- 本轮确认的正式回答（`answer`，只读最后一条助手消息里标成 `final_answer` 的段）；
- 工具调用留下的句柄：本次产出的（`produced_refs`）与只用到/提到的（`used_refs`）；
- 子任务自己登记的完成程度（`finish_task` 写入 `Session.finish_declaration`）；
- 退出原因、未恢复的失败工具与交付物可读性。

抽不出证据时**不编**：字段有就带上，没有不补。报告是否合格只看有没有
可判断的正文或缺口，不强制普通回答套固定模板。

正式回答只有一个读取入口 `answer`：它限定本会话的 invocation / attempt 与
最后一条助手消息。没有标记就返回空——**不**回退到上一轮，也不取最后一段 TEXT。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

from vsagent.core.agent.execution.campaign_state import Outcome, classify_outcome
from vsagent.core.agent.roles.contracts import AgentReport
from vsagent.core.agent.state.ledger import LedgerError
from vsagent.core.agent.tools import FailureKind
from vsagent.core.models import Part, PartRole, PartType, Session, ToolStatus
from vsagent.core.agent.roles.profiles import AgentProfile
from vsagent.core.agent.roles.prompt import estimate_tokens
from vsagent.core.paths import project_root

HANDLE_RE = re.compile(r"\b(receptor|ligandset|artifact)#(\d+)\b")
URL_RE = re.compile(r"https?://[^\s，。；、）)]+")
MAX_REFS = 12
MAX_EVIDENCE = 30
DIGEST_LIMIT = 6000
# 派发结果还要放头部与返回提示；单份摘要按 token 再收一次，避免外层截断
# 把省略标识与全文位置一起丢掉。这里只做本地估算，不发起模型请求。
DIGEST_TOKENS = 1800
REPORT_DIRECTORY = "reports"


def report_root() -> Path:
    """完整报告的根目录。判据把它换到 `.probe/`，不往真的 runs/ 里写。"""
    return project_root() / "runs" / REPORT_DIRECTORY


def report_path(parent: Session, child: Session) -> Path:
    return report_root() / parent.id / f"{child.id}.md"


def _index_name(key: str) -> str:
    """一场战役一个索引文件：`index-<计划号>.md`，没有计划号时用 `index.md`。"""
    safe = re.sub(r"[^0-9A-Za-z_.-]", "_", key.strip())[:48]
    return f"index-{safe}.md" if safe else "index.md"


def index_path(parent: Session, key: str = "") -> Path:
    return report_root() / parent.id / _index_name(key)


def index_abspath(parent: Session, key: str = "") -> str:
    """索引的绝对路径。返回给模型之前都走这里，别在调用方各拼一遍。"""
    return str(index_path(parent, key))


def prepare_report_dir(parent: Session) -> Path:
    """开跑之前先把目录建好：写不进去要在派发之前暴露，不能等跑完才报错。"""
    directory = report_root() / parent.id
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _saved_author(path: Path) -> str:
    if not path.exists():
        return ""
    try:
        for line in path.read_text(encoding="utf-8").splitlines()[:24]:
            if line.startswith("会话："):
                return line[len("会话：") :].strip()
    except OSError:
        return ""
    return ""


def _free_report_path(parent: Session, child: Session) -> Path:
    path = report_path(parent, child)
    if not path.exists():
        return path
    author = _saved_author(path)
    if author == child.id:
        return path
    for index in range(2, 1000):
        candidate = path.parent / f"{child.id}-{index}.md"
        if not candidate.exists() or _saved_author(candidate) == child.id:
            return candidate
    raise RuntimeError(f"报告路径后缀用尽：{path}")


@dataclass(frozen=True)
class Answer:
    """一次交付的正式回答。`text` 为空表示这一轮没有可交付正文。"""

    text: str = ""
    message_id: str = ""
    parts: tuple[str, ...] = ()

    @property
    def present(self) -> bool:
        return bool(self.text.strip())


def _answer_of(message: Any) -> Answer:
    texts = [
        part.text.strip()
        for part in message.parts
        if part.type is PartType.TEXT
        and part.role is PartRole.FINAL_ANSWER
        and part.text.strip()
    ]
    return Answer("\n\n".join(texts), message.id, tuple(texts))


def answer(session: Session, *, invocation_id: str = "", attempt: int = 0) -> Answer:
    """唯一正式回答读取入口。

    - 只读**最后一条助手消息**：这一轮没给出正文时返回空，绝不回退到上一轮；
    - 只认标成 `final_answer` 的段，按出现顺序拼接；过程草稿、文件通知与统计不进来；
    - 传了 `invocation_id` / `attempt` 时要求与会话一致，避免重试或恢复时串到别的运行。
    """
    if invocation_id and str(getattr(session, "invocation_id", "") or "") != invocation_id:
        return Answer()
    if attempt and int(getattr(session, "task_attempt", 0) or 0) != int(attempt):
        return Answer()
    for message in reversed(session.messages):
        if message.role != "assistant":
            continue
        return _answer_of(message)
    return Answer()


def previous_answer(
    session: Session,
    before: Any = None,
    *,
    invocation_id: str = "",
    attempt: int = 0,
) -> Answer:
    """目标消息之前那一轮的正式回答。

    只看**紧邻的上一条助手消息**：它没有 `final_answer`（上一轮中断、只有过程
    或还在写）就返回空，不继续往前借更早的答案。`before` 给当前轮的消息；
    不给时跳过最后一条助手消息，取再往前那一条。
    """
    if invocation_id and str(getattr(session, "invocation_id", "") or "") != invocation_id:
        return Answer()
    if attempt and int(getattr(session, "task_attempt", 0) or 0) != int(attempt):
        return Answer()
    messages = list(session.messages)
    if before is not None:
        index = next((i for i, item in enumerate(messages) if item is before), len(messages))
    else:
        index = len(messages)
    skipped_last = before is not None
    for message in reversed(messages[:index]):
        if message.role != "assistant":
            continue
        if not skipped_last:
            skipped_last = True
            continue
        return _answer_of(message)
    return Answer()


def declaration(session: Session) -> dict:
    """子任务登记的完成程度；不属于本次 invocation / attempt 的声明不认。"""
    raw = getattr(session, "finish_declaration", None)
    if not isinstance(raw, dict) or not raw:
        return {}
    declared_invocation = str(raw.get("invocation_id") or "")
    if declared_invocation and declared_invocation != str(session.invocation_id or ""):
        return {}
    declared_attempt = int(raw.get("attempt") or 0)
    if declared_attempt and declared_attempt != int(session.task_attempt or 0):
        return {}
    return raw


def _declared_texts(session: Session, key: str) -> tuple[str, ...]:
    out: list[str] = []
    for item in declaration(session).get(key) or ():
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


# 这些工具只读不产出，输出里的句柄是「提到」而不是「交出」。与循环层
# `READ_ONLY_TOOLS` 同一口径：那边判空转，这边判冒领。两处都改才生效。
MENTION_ONLY_TOOLS = frozenset(
    {
        "read",
        "grep",
        "registry",
        "read_turn",
        "search_history",
        "recall_event",
        "bash",
    }
)


def _meta_handle(part: Part) -> str:
    """只认工具登记的规范 handle；不再接受 ref / artifact 旧字段别名。"""
    value = str((part.tool_meta or {}).get("handle") or "").strip()
    return value if HANDLE_RE.fullmatch(value) else ""


def _tool_reused(part: Part) -> bool:
    return (part.tool_meta or {}).get("reused") is True


def _reused_handles(session: Session) -> list[str]:
    """本次明确复用（不是新发布）的句柄；归入 used_refs。"""
    out: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is not PartType.TOOL or part.tool_status is not ToolStatus.COMPLETED:
                continue
            if part.tool_name in MENTION_ONLY_TOOLS or not _tool_reused(part):
                continue
            found: list[str] = []
            meta_handle = _meta_handle(part)
            if meta_handle:
                found.append(meta_handle)
            for match in HANDLE_RE.finditer(part.tool_output or ""):
                handle = f"{match.group(1)}#{match.group(2)}"
                if handle not in found:
                    found.append(handle)
            for handle in found:
                if handle not in out:
                    out.append(handle)
    return out


def _handles(session: Session) -> tuple[list[str], list[str]]:
    """本次产出的（引用, 发现）。同一个句柄只记一次。

    只认成功调用、且不是只读工具；句柄优先取工具登记的 `meta.handle`，
    没有再按输出文本识别。正文（TEXT）不参与：正文里提到不等于交出。
    """
    refs: list[str] = []
    findings: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is not PartType.TOOL or part.tool_status is not ToolStatus.COMPLETED:
                continue
            if part.tool_name in MENTION_ONLY_TOOLS or _tool_reused(part):
                continue
            found: list[str] = []
            meta_handle = _meta_handle(part)
            if meta_handle:
                found.append(meta_handle)
            for match in HANDLE_RE.finditer(part.tool_output or ""):
                handle = f"{match.group(1)}#{match.group(2)}"
                if handle not in found:
                    found.append(handle)
            for handle in found:
                if handle in refs:
                    continue
                refs.append(handle)
                findings.append(f"{part.tool_name} 产出 {handle}")
                if len(refs) >= MAX_REFS:
                    return refs, findings
    return refs, findings


def _input_handles(session: Session) -> list[str]:
    from vsagent.core.agent.validators import inputs as input_checks

    values = (getattr(session, "input_refs", {}) or {}).values()
    return list(input_checks.strict_handles(values))


def _mentioned(session: Session) -> list[str]:
    """只读调用里提到过的句柄：它们是「用过」，不是「产出」。"""
    out: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is not PartType.TOOL or part.tool_status is not ToolStatus.COMPLETED:
                continue
            if part.tool_name not in MENTION_ONLY_TOOLS:
                continue
            for match in HANDLE_RE.finditer(part.tool_output or ""):
                token = f"{match.group(1)}#{match.group(2)}"
                if token not in out:
                    out.append(token)
    return out


def produced_refs_for(session: Session) -> list[str]:
    """本次真正产出的引用：扣掉作为输入给出的那些。"""
    inputs = set(_input_handles(session))
    return [ref for ref in _handles(session)[0] if ref not in inputs]


def used_refs_for(session: Session) -> list[str]:
    """本次用到的引用：输入与只读查询里提到的；与产出不重叠。"""
    produced = set(produced_refs_for(session))
    out: list[str] = []
    for ref in (*_input_handles(session), *_mentioned(session), *_reused_handles(session)):
        if ref not in produced and ref not in out:
            out.append(ref)
    return out


def _published_elsewhere(child: Session, tokens: list[str], ledger: object) -> set[str]:
    """挑出由别的任务登记的文件：引用可以复用，冒领成交付不行。"""
    own = {
        str(getattr(child, "id", "") or ""),
        str(getattr(child, "task_id", "") or ""),
        str(getattr(child, "logical_task_id", "") or ""),
    }
    own.discard("")
    out: set[str] = set()
    for token in tokens:
        try:
            entry = ledger.get(token)  # type: ignore[attr-defined]
        except LedgerError:
            continue
        owner = str(getattr(entry, "published_by", "") or "")
        if owner and owner not in own:
            out.add(token)
    return out


def _readable(path: str) -> bool:
    """文件能打开、目录能列出。登记对象可以是一条目录（口袋集合等）。"""
    if not path:
        return False
    try:
        if os.path.isdir(path):
            if not os.access(path, os.R_OK | os.X_OK):
                return False
            os.listdir(path)
            return True
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            return False
        if os.path.getsize(path) == 0:
            return False
        with open(path, "rb") as handle:
            handle.read(1)
        return True
    except OSError:
        return False


def _unreadable(tokens: list[str], ledger: object) -> set[str]:
    """登记条目有路径但读不出来：不能当作已交付。"""
    out: set[str] = set()
    for token in tokens:
        try:
            entry = ledger.get(token)  # type: ignore[attr-defined]
        except LedgerError:
            continue
        path = str(getattr(entry, "path", "") or "")
        if path and not _readable(path):
            out.add(token)
    return out


def _usable_refs(child: Session, tokens: list[str], ledger: object) -> list[str]:
    if ledger is None:
        return list(tokens)
    from vsagent.core.agent.validators import inputs as input_checks

    normalized: list[str] = []
    for value in tokens:
        for token in input_checks.strict_handles((value,)):
            if token not in normalized:
                normalized.append(token)
    bad = {handle for handle, _ in input_checks.unusable(normalized, ledger)}
    bad |= _unreadable(normalized, ledger)
    bad |= _published_elsewhere(child, normalized, ledger)
    return [token for token in normalized if token not in bad]


def returned_refs_for(child: Session, built: object = None, ledger: object = None) -> list[str]:
    """本次真正交出、且可用可读、归属本任务的引用。纯文字答复允许为空。"""
    if ledger is None:
        return []
    # 只按本次会话里真实发布过的句柄算产出。报告字段可以被人改写，
    # 不能凭它把输入、同级产物或重试前的旧产物认领成这次交出的东西。
    return _usable_refs(child, produced_refs_for(child), ledger)


MAX_FAILURE_ITEMS = 10
FAILURE_REASON_LIMIT = 160


def failed_calls(
    session: Session, *, limit: int = MAX_FAILURE_ITEMS
) -> list[dict[str, str]]:
    """按出现顺序列出失败的工具调用，并标明后来是否已经恢复。"""
    parts = [
        part
        for message in session.messages
        for part in message.parts
        if part.type is PartType.TOOL
    ]
    out: list[dict[str, str]] = []
    for index, part in enumerate(parts):
        if part.tool_status is not ToolStatus.FAILED:
            continue
        if part.tool_failure == FailureKind.PERMISSION.value:
            continue
        recovered = any(
            later.tool_name == part.tool_name
            and later.tool_status is ToolStatus.COMPLETED
            for later in parts[index + 1 :]
        )
        reason = (part.tool_output or "").strip().splitlines()
        out.append(
            {
                "tool": part.tool_name or "?",
                "failure_kind": part.tool_failure or FailureKind.TOOL.value,
                "reason": (reason[0] if reason else "")[:FAILURE_REASON_LIMIT],
                "resolved": "yes" if recovered else "",
            }
        )
        if len(out) >= limit:
            break
    return out


def unresolved_failures(session: Session) -> list[str]:
    """仍未恢复的失败工具名。已恢复的只进审计，不影响交付判断。"""
    names: list[str] = []
    for item in failed_calls(session, limit=MAX_REFS):
        if item.get("resolved"):
            continue
        if item["tool"] not in names:
            names.append(item["tool"])
    return names


def _evidence(session: Session) -> list[dict]:
    """把子会话里查回来的结果转成证据对象；适配层不认识时保留来源链接。"""
    from vsagent.core.agent.search_reasoning.adapters import adapter_for

    out: list[dict] = []
    seen: set[str] = set()
    urls: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is PartType.TOOL and part.tool_status is ToolStatus.COMPLETED:
                adapter = adapter_for(part.tool_name or "")
                if adapter is not None:
                    for item in adapter.convert(part):
                        if item.id in seen:
                            continue
                        seen.add(item.id)
                        out.append(item.to_dict())
                        if len(out) >= MAX_EVIDENCE:
                            return out
            # 正文里给的来源链接也是证据；这里只读取链接，不把正文当产出。
            text = part.tool_output if part.type is PartType.TOOL else part.text
            for match in URL_RE.finditer(text or ""):
                url = match.group(0).rstrip(".,;")
                if url not in urls:
                    urls.append(url)
    for url in urls:
        if len(out) >= MAX_EVIDENCE:
            break
        item_id = f"url:{url}"
        if item_id in seen:
            continue
        seen.add(item_id)
        out.append(
            {
                "id": item_id,
                "content": url,
                "source": url,
                "source_type": "web",
                "title": "",
                "url": url,
            }
        )
    return out


def _dossier(session: Session) -> tuple[list[str], list[str]]:
    """调研档案里的局限与未决问题（由 `submit_dossier` 的元数据带入）。"""
    limitations: list[str] = []
    unresolved: list[str] = []
    for message in session.messages:
        for part in message.parts:
            if part.type is not PartType.TOOL or part.tool_status is not ToolStatus.COMPLETED:
                continue
            if part.tool_name != "submit_dossier":
                continue
            meta = part.tool_meta or {}
            for item in meta.get("limitations") or ():
                text = str(item or "").strip()
                if text and text not in limitations:
                    limitations.append(text)
            for item in meta.get("unresolved_questions") or ():
                text = str(item or "").strip()
                if text and text not in unresolved:
                    unresolved.append(text)
    return limitations, unresolved


def _deliverables(session: Session, refs: list[str], ledger: object) -> list[dict]:
    """交付物清单：引用对应的登记路径与正文里出现的文件，逐项核对可读。"""
    out: list[dict] = []
    seen_paths: set[str] = set()
    for ref in refs:
        entry = None
        if ledger is not None:
            try:
                entry = ledger.get(ref)  # type: ignore[attr-defined]
            except LedgerError:
                entry = None
        path = str(getattr(entry, "path", "") or "") if entry is not None else ""
        handle = getattr(entry, "handle", None) if entry is not None else None
        kind = str(getattr(handle, "kind", "") or "")
        out.append({"ref": ref, "path": path, "kind": kind, "readable": _readable(path)})
        if path:
            seen_paths.add(path)
    for message in session.messages:
        for part in message.parts:
            path = ""
            if part.type is PartType.FILE and part.file_path:
                path = part.file_path
            elif part.type is PartType.PATCH and part.text:
                path = part.text
            if not path or path in seen_paths:
                continue
            seen_paths.add(path)
            out.append({"ref": "", "path": path, "kind": "file", "readable": _readable(path)})
    return out


@dataclass(frozen=True)
class Built:
    """报告与它的判据结果。判据不通过时调用方应当退回重做，而不是照样收下。

    `fact_store` / `validation` 是 RT5-S05 事实绑定结果：调用方传入已确认事实时，
    报告、正式回答与主控摘要共用同一来源；校验失败会进入 problems 并降级状态。
    """

    report: AgentReport
    problems: tuple[str, ...] = ()
    fact_store: object = None
    validation: dict | None = None

    @property
    def facts(self) -> tuple:
        store = self.fact_store
        return tuple(getattr(store, "facts", ()) or ())

    @property
    def acceptable(self) -> bool:
        return not self.problems


def _missing_required(session: Session, produced: list[str]) -> list[str]:
    """任务点名要回的句柄里，这次没有交出的。"""
    from vsagent.core.agent.validators import inputs as input_checks

    out: list[str] = []
    produced_set = set(produced)
    for value in getattr(session, "required_outputs", []) or []:
        for token in input_checks.strict_handles((value,)):
            if token not in produced_set and token not in out:
                out.append(token)
    return out


def _task_input_rows(session: Session) -> list[dict]:
    try:
        from vsagent.core.agent.execution.workspace import read_manifest, workspace_path_for

        root = workspace_path_for(session)
        if root is None:
            return []
        manifest = read_manifest(root)
        if not manifest:
            return []
        return [dict(row) for row in manifest.get("inputs") or () if isinstance(row, dict)]
    except Exception:
        return []


def _session_fact_check(
    session: Session, answer_text: str, deliverables: list[dict], facts: object
):
    """把会话的正式回答/交付物与已确认事实对照；失败时给出可发布的阻断结论。"""
    from vsagent.core.agent.execution import fact_binding

    try:
        store = fact_binding.coerce_store(facts)
    except fact_binding.FactError as error:
        result = fact_binding.ConsistencyResult(scope="report")
        result.add_issue(
            fact_binding.Issue(
                code="schema_error",
                message=str(error),
                location="facts",
            )
        )
        result.schema_state = "failed"
        result.consistency_state = "failed"
        check = fact_binding.DeliveryCheck(
            result=result,
            status="blocked",
            has_result=bool(answer_text.strip() or deliverables),
        )
        return None, check
    check = fact_binding.validate_delivery(
        store,
        text=answer_text,
        files=deliverables,
        required_outputs=tuple(getattr(session, "required_outputs", ()) or ()),
        current_task_id=str(getattr(session, "task_id", "") or ""),
        current_attempt=int(getattr(session, "task_attempt", 0) or 0) or None,
    )
    return store, check


def build(
    session: Session,
    profile: AgentProfile,
    *,
    task_id: str = "",
    campaign_id: str = "",
    ledger: object = None,
    facts: object = None,
) -> Built:
    """把一份跑完的子会话转成报告，并按角色说明书判一遍。

    传入 ``facts``（FactStore 或 FactRecord 序列）时，还会把正式回答与交付物
    对照已确认事实；对象/数值/单位失配会阻断完成状态并写入 problems。
    """
    ans = answer(session)
    produced, findings = _handles(session)
    inputs = set(_input_handles(session))
    produced = [ref for ref in produced if ref not in inputs]
    if ledger is not None:
        produced = _usable_refs(session, produced, ledger)
    deliverables = _deliverables(session, produced, ledger)
    missing = _missing_required(session, produced)
    decl = declaration(session)
    unresolved = unresolved_failures(session)

    outcome: Outcome = classify_outcome(
        exit_reason=session.last_exit_reason or "",
        cancelled=str(getattr(session, "status", "")) == "cancelled",
        has_answer=ans.present,
        produced_refs=tuple(produced),
        deliverables=tuple(deliverables),
        missing_required=tuple(missing),
        declared_status=str(decl.get("status") or ""),
        declared_gaps=tuple(decl.get("gaps") or ()),
        unresolved_failures=tuple(unresolved),
    )

    from vsagent.core.agent.validators import inputs as input_checks

    input_rows = _task_input_rows(session)
    missing_rows = [
        row for row in input_rows
        if bool(row.get("required", True))
        and str(row.get("state") or "") not in (
            input_checks.READY, input_checks.METADATA_ONLY,
        )
    ]
    optional_missing_rows = [
        row for row in input_rows
        if not bool(row.get("required", True))
        and str(row.get("state") or "") not in (
            input_checks.READY, input_checks.METADATA_ONLY,
        )
    ]
    missing_issues = tuple(
        input_checks.InputIssue(
            str(row.get("slot") or ""),
            str(row.get("ref") or ""),
            str(row.get("state") or input_checks.MISSING_ASSET),
            str(row.get("reason") or ""),
            True,
            asset=str(row.get("asset") or ""),
        )
        for row in missing_rows
    )
    has_result = bool(ans.present or produced or any(
        item.get("readable") for item in deliverables if isinstance(item, dict)
    ))
    if missing_rows and str(outcome.task_status) != "cancelled":
        if outcome.task_status == "completed":
            outcome = replace(
                outcome,
                task_status="partial" if has_result else "blocked",
            )
        elif outcome.task_status == "partial" and not has_result:
            outcome = replace(outcome, task_status="blocked")

    limitations: list[str] = []
    for row in missing_rows:
        slot = str(row.get("slot") or "")
        ref = str(row.get("ref") or "")
        state = str(row.get("state") or "")
        line = f"缺少输入 {slot}（{ref}）：{state}，影响依赖该输入的工作"
        if line not in limitations:
            limitations.append(line)
    for row in optional_missing_rows:
        slot = str(row.get("slot") or "")
        state = str(row.get("state") or "")
        line = f"可选输入 {slot} 未提供（{state}），仅影响相关步骤"
        if line not in limitations:
            limitations.append(line)
    if unresolved:
        limitations.append(f"这些工具调用失败后没有恢复：{'、'.join(unresolved)}")
    dossier_limitations, dossier_unresolved = _dossier(session)
    for item in dossier_limitations:
        if item not in limitations:
            limitations.append(item)
    unresolved_questions: list[str] = list(_declared_texts(session, "gaps"))
    for row in missing_rows:
        item = f"{row.get('slot') or ''}：{row.get('state') or ''}"
        if item not in unresolved_questions:
            unresolved_questions.append(item)
    for item in dossier_unresolved:
        if item not in unresolved_questions:
            unresolved_questions.append(item)

    key_findings = [
        item for item in findings
        if any(ref in item for ref in produced)
    ]
    for item in _declared_texts(session, "completed"):
        if item not in key_findings:
            key_findings.append(item)

    blocked_reason = str(decl.get("blocked_reason") or "").strip()
    next_action = str(decl.get("next_action") or "").strip()
    if missing_rows:
        change = input_checks.required_change(missing_issues)
        if not next_action or outcome.task_status == "blocked":
            next_action = change
        if outcome.task_status == "blocked":
            goal = str(getattr(session.task_state, "goal", "") or session.title or "").strip()
            completed_scope = list(_declared_texts(session, "completed"))
            if not completed_scope:
                completed_scope = list(produced)
            blocked_reason = input_checks.blocked_message(
                affected_goal=goal,
                issues=missing_issues,
                completed_scope=completed_scope,
                required_change_text=change,
            )
            if decl.get("blocked_reason"):
                extra = f"子任务自述：{str(decl.get('blocked_reason')).strip()}"
                if extra not in limitations:
                    limitations.append(extra)
    if not blocked_reason and outcome.task_status == "blocked":
        blocked_reason = "；".join(outcome.reasons) or "没有正式回答，也没有可核对的交付"
    if (
        int(getattr(session, "depth", 0) or 0) > 0
        and not decl
        and str(outcome.task_status) == "completed"
    ):
        line = "未声明完成情况：子任务没有调用 finish_task，完成程度依据正文与交付物核对。"
        if line not in limitations:
            limitations.append(line)

    fact_store = None
    validation = None
    fact_check = None
    if facts is not None:
        fact_store, fact_check = _session_fact_check(
            session, ans.text, deliverables, facts
        )
        validation = fact_check.to_dict()
        if (
            fact_check.status in ("blocked", "partial")
            and str(outcome.task_status) != "cancelled"
        ):
            if fact_check.status == "blocked":
                outcome = replace(outcome, task_status="blocked")
            elif outcome.task_status == "completed":
                outcome = replace(outcome, task_status="partial")
            for issue in fact_check.result.errors[:5]:
                line = f"事实一致性校验失败：{issue.message}"
                if line not in limitations:
                    limitations.append(line)
            for item in fact_check.result.review_required[:3]:
                detail = str(item.get("detail") or item.get("kind") or "")
                line = f"交付事实待复核：{detail}"
                if line not in limitations:
                    limitations.append(line)
            for missing_item in fact_check.missing_required[:5]:
                line = f"缺少必交项：{missing_item}"
                if line not in limitations:
                    limitations.append(line)
            if fact_check.status == "blocked":
                first = (
                    fact_check.result.errors[0].message
                    if fact_check.result.errors
                    else "事实一致性未通过"
                )
                blocked_reason = f"交付未通过事实一致性校验：{first}"

    report = AgentReport(
        task_id=task_id or session.task_id or session.id,
        campaign_id=campaign_id or session.campaign_id,
        agent_role=profile.role,
        session_id=session.id,
        report_ref=str(getattr(session, "report_ref", "") or ""),
        execution_status=outcome.execution_status,
        task_status=outcome.task_status,
        answer=ans.text,
        summary=str(decl.get("summary") or ""),
        key_findings=key_findings,
        evidence=_evidence(session),
        used_refs=tuple(used_refs_for(session)),
        produced_refs=tuple(produced),
        deliverables=deliverables,
        limitations=tuple(limitations),
        unresolved_questions=tuple(unresolved_questions),
        blocked_reason=blocked_reason,
        next_action=next_action,
    )
    problems = list(profile.check_report(report))
    if fact_check is not None and fact_check.status != "available":
        for issue in fact_check.result.errors[:3]:
            message = f"交付校验失败：{issue.message}"
            if message not in problems:
                problems.append(message)
        if fact_check.status == "partial":
            for item in fact_check.result.review_required[:2]:
                detail = str(item.get("detail") or item.get("kind") or "")
                message = f"交付待复核：{detail}"
                if message not in problems:
                    problems.append(message)
    return Built(
        report=report,
        problems=tuple(problems),
        fact_store=fact_store,
        validation=validation,
    )


def _trim_answer(text: str, budget: int, report: AgentReport) -> str:
    """按整行裁剪；切到表格中间就整段回落，并写明省略范围。"""
    if budget <= 0:
        return ""
    lines = text.splitlines()
    kept: list[str] = []
    used = 0
    for index, line in enumerate(lines):
        cost = len(line) + 1
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    stop = len(kept)
    # 切在表格中间：整张表都不留半截，回落到最后一张完整表之前。
    if stop and stop < len(lines) and lines[stop].strip().startswith("|"):
        first_table = next(
            (i for i, line in enumerate(kept) if line.strip().startswith("|")), stop
        )
        kept = kept[:first_table]
        stop = first_table
    if not kept:
        ref = f"（全文见报告：{report.report_ref}）" if report.report_ref else "（全文见子任务报告）"
        return f"…（正文已省略，原回答 {len(text)} 字；{ref}）"
    ref = f"（全文见报告：{report.report_ref}）" if report.report_ref else "（全文见子任务报告）"
    note = (
        f"\n…（第 {stop + 1}–{len(lines)} 行省略，原回答 {len(text)} 字；{ref}）"
    )
    if len("\n".join(kept)) + len(note) > budget:
        note = "…（已省略）"
    return "\n".join(kept).rstrip() + note


def _fact_digest_context(
    report: AgentReport, facts: object
) -> tuple[str, list[str], bool]:
    """主控摘要的事实来源：同一 FactStore 生成清单，并复核回答与概要。"""
    from vsagent.core.agent.execution import fact_binding

    try:
        store = fact_binding.coerce_store(facts)
    except fact_binding.FactError as error:
        return "", [str(error)], False
    if store is None:
        return "", [], False
    problems: list[str] = []
    if report.answer.strip():
        check = fact_binding.validate_text_bindings(
            report.answer, store, scope="digest_answer"
        )
        problems.extend(issue.message for issue in check.errors)
    summary_allowed = True
    if report.summary.strip():
        summary_check = fact_binding.validate_text_bindings(
            report.summary, store, scope="digest_summary"
        )
        if summary_check.errors:
            summary_allowed = False
            problems.extend(issue.message for issue in summary_check.errors)
    header = (
        f"已确认事实（来源：{store.source or '未记录'}；"
        f"版本：{store.version or '未记录'}）："
    )
    snippets = "\n".join(
        f"- {line}" for line in fact_binding.fact_snippets(store)
    )
    return f"{header}\n{snippets}", problems, summary_allowed


def digest(
    report: AgentReport, *, limit: int = DIGEST_LIMIT, facts: object = None
) -> str:
    """父会话读的那一段：正式回答完整优先，其次子任务给的概要。

    不固定取前五行；只按实际剩余预算裁剪正文，产物、证据、缺口与全文位置
    先留出位置。裁剪按整行，表格不切半。正文超预算时先换概要，再按行省略。

    传入 ``facts`` 时，主控摘要从同一份确认后的事实生成“已确认事实”段，并再次
    复核报告正文/概要中的关键数值；失配时直接给出阻断结论与来源事实，不把
    错误转写交给主控继续传播。
    """
    facts_block = ""
    summary_allowed = True
    if facts is not None:
        facts_block, fact_problems, summary_allowed = _fact_digest_context(
            report, facts
        )
        if fact_problems:
            head = (
                f"角色：{report.agent_role}　任务：blocked（事实一致性未通过）"
                f"　运行：{report.execution_status}"
            )
            lines = [head, "事实一致性校验失败，受影响版本不得作为完整交付："]
            lines.extend(f"- {message}" for message in fact_problems[:3])
            if facts_block:
                lines.append(facts_block)
            if report.limitations:
                lines.append(f"局限：{'；'.join(report.limitations[:3])}")
            if report.report_ref:
                lines.append(f"报告：{report.report_ref}")
            blocked_digest = "\n".join(lines)
            if len(blocked_digest) > limit:
                blocked_digest = blocked_digest[: max(0, limit - 1)].rstrip() + "…"
            return blocked_digest
    text = _compose_digest(
        report, limit, facts_block=facts_block, summary_allowed=summary_allowed
    )
    if estimate_tokens(text) <= DIGEST_TOKENS:
        return text
    # 按字符预算二分，找到能放进 token 上限的最大正文；尾部信息始终保留。
    low, high = 0, limit
    best = _compose_digest(
        report, 0, facts_block=facts_block, summary_allowed=summary_allowed
    )
    for _ in range(10):
        mid = (low + high) // 2
        candidate = _compose_digest(
            report,
            mid,
            facts_block=facts_block,
            summary_allowed=summary_allowed,
        )
        if estimate_tokens(candidate) <= DIGEST_TOKENS:
            best = candidate
            low = mid + 1
        else:
            high = mid - 1
    return best


def _compose_digest(
    report: AgentReport,
    limit: int,
    *,
    facts_block: str = "",
    summary_allowed: bool = True,
) -> str:
    head = f"角色：{report.agent_role}　任务：{report.task_status}　运行：{report.execution_status}"
    tail: list[str] = []
    if report.produced_refs:
        tail.append(f"产物：{'、'.join(report.produced_refs[:6])}")
    readable = [
        item.get("path") or item.get("ref") or ""
        for item in report.deliverables
        if item.get("readable")
    ]
    readable = [item for item in readable if item]
    if readable:
        tail.append(f"交付物：{'、'.join(readable[:4])}")
    urls = [
        str(item.get("url") or "").strip()
        for item in report.evidence
        if str(item.get("url") or "").strip()
    ]
    if urls:
        tail.append(f"证据：{'、'.join(urls[:3])}")
    elif report.evidence:
        tail.append(f"证据对象：{len(report.evidence)} 条")
    if report.limitations:
        tail.append(f"局限：{'；'.join(report.limitations[:3])}")
    if report.unresolved_questions:
        tail.append(f"未完成：{'；'.join(report.unresolved_questions[:4])}")
    if report.blocked_reason:
        tail.append(f"阻塞：{report.blocked_reason}")
    if report.next_action:
        tail.append(f"下一步：{report.next_action}")
    if report.report_ref:
        tail.append(f"报告：{report.report_ref}")
    if facts_block:
        tail.append(facts_block)

    if limit < 800:
        # 预算很紧时先保住正文的省略说明与全文位置，别把额度花在逐项清单上。
        tail = [f"报告：{report.report_ref}"] if report.report_ref else []
    tail_text = "\n".join(tail)
    body_budget = limit - len(head) - len(tail_text) - 2
    body = report.answer.strip()
    if len(body) > max(0, body_budget):
        summary = report.summary.strip() if summary_allowed else ""
        if summary and len(summary) <= max(0, body_budget):
            omitted = len(report.answer) - len(summary)
            body = summary
            if omitted > 0:
                body += f"\n（完整回答 {len(report.answer)} 字，见报告全文）"
        else:
            body = _trim_answer(body, max(0, body_budget), report)
    chunks = [head]
    if body:
        chunks.append(body)
    if tail_text:
        chunks.append(tail_text)
    text = "\n".join(chunks)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def validate_answer(
    session: Session,
    facts: object,
    *,
    invocation_id: str = "",
    attempt: int = 0,
):
    """正式回答的发布前复核：按当前来源事实核对可定位绑定。"""
    from vsagent.core.agent.execution import fact_binding

    ans = answer(session, invocation_id=invocation_id, attempt=attempt)
    return fact_binding.validate_formal_answer(ans.text, facts)


def recheck_principal_summary(text: str, facts: object):
    """主控重新组织后再次核对关键事实；一次校验通过不等于全链路通过。"""
    from vsagent.core.agent.execution import fact_binding

    return fact_binding.recheck_principal_summary(text, facts)


def save_report(
    parent: Session,
    child: Session,
    text: str,
    *,
    ledger: object = None,
    built: object = None,
    facts: object = None,
) -> str:
    """写一份完整报告，作者冲突时另起文件，返回给模型看的绝对路径。

    传入 ``facts``（或 built.fact_store）时先做事实一致性校验：失配版本不落地，
    失败记录写到报告目录的 failures/ 下并抛出 FactConsistencyError。
    """
    path = _free_report_path(parent, child)
    if facts is None and built is not None:
        facts = getattr(built, "fact_store", None)
    if facts is not None:
        from vsagent.core.agent.execution import fact_binding

        store = fact_binding.coerce_store(facts)
        outcome = fact_binding.publish_checked(
            path,
            text,
            facts=store,
            failure_dir=path.parent / "failures",
            version=store.version or "",
            attempt=int(getattr(child, "task_attempt", 0) or 1),
            allow_partial=True,
        )
        if not outcome.published:
            raise fact_binding.FactConsistencyError(
                "报告未通过事实一致性校验，受影响版本未发布："
                f"{outcome.reason}（失败记录：{outcome.failure_record}）"
            )
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    child.report_ref = str(path)
    report = getattr(built, "report", None)
    if report is not None:
        report.report_ref = str(path)
    if ledger is not None:
        child.returned_refs = returned_refs_for(child, built, ledger)
        if report is not None:
            report.produced_refs = tuple(child.returned_refs)
    child.touch()
    return str(path)


def save_index(parent: Session, text: str, key: str = "") -> str:
    path = index_path(parent, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def section_lines(text: str) -> list[tuple[str, int, int]]:
    """按出现顺序列出二级章节与它覆盖的起止行号，供模型直接按区间读取。"""
    rows = text.splitlines()
    found: list[tuple[str, int]] = []
    for number, line in enumerate(rows, 1):
        stripped = line.strip()
        if not stripped.startswith("## "):
            continue
        title = stripped[3:].strip()
        if title and title != "目录":
            found.append((title, number))
    sections: list[tuple[str, int, int]] = []
    for index, (title, start) in enumerate(found):
        stop = found[index + 1][1] - 1 if index + 1 < len(found) else len(rows)
        while stop > start and not rows[stop - 1].strip():
            stop -= 1
        sections.append((title, start, stop))
    return sections
