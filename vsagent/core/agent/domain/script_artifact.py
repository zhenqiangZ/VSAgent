from __future__ import annotations

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Any

from vsagent.core import atomic
from vsagent.core.agent.execution.pocket_scope import scope_for
from vsagent.core.agent.state.ledger import SessionLedger, fingerprint_parts
from vsagent.core.agent.tools import Tool, ToolResult, ToolSpec
from vsagent.core.agent.validators.inputs import handle_like, unusable
from vsagent.core.paths import config_home
from . import products
from .registration import RegistrationError, SourceChanged, publish_file_copy

_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")


def artifact_root() -> Path:
    """普通文件由系统管理的持久位置接管，任务目录只供计算。"""
    return config_home() / "artifacts" / "pocket"


class RegisterArtifactTool(Tool):
    spec = ToolSpec(
        name="register_artifact",
        description=(
            "这份本任务已生成的普通文件需要留作可复核交付吗？\n"
            "输入：path 为本任务输出文件，summary 为说明；parents 与 label 可选。\n"
            "输出：核对并保存实际文件版本，返回可读取的 artifact 引用及来源状态。\n"
            "边界：只收普通文件；原始输入、临时中间件和正式口袋对象不能冒充普通交付。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "当前任务输出文件路径"},
                "summary": {"type": "string", "description": "非空的交付说明"},
                "parents": {"type": "array", "items": {"type": "string"}, "description": "实际用到的登记来源 handle"},
                "label": {"type": "string", "description": "可选的简短文件标签"},
            },
            "required": ["path", "summary"],
            "additionalProperties": False,
        },
    )
    primary_argument = "path"
    context_argument = "ledger"
    session_argument = "session"
    root_argument = "root"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ledger = arguments["ledger"]
        session = arguments["session"]
        if not isinstance(ledger, SessionLedger):
            return ToolResult(output="内核装配问题：登记文件缺少会话登记表。", failed=True)
        path_raw = arguments.get("path")
        summary = arguments.get("summary")
        if not isinstance(path_raw, str) or not path_raw.strip():
            return ToolResult(output="请提供本任务文件路径。", failed=True)
        if not isinstance(summary, str) or not summary.strip():
            return ToolResult(output="请提供非空交付说明。", failed=True)
        label = arguments.get("label") or ""
        if not isinstance(label, str) or (label and not _LABEL.fullmatch(label)):
            return ToolResult(output="label 只能使用简短字母、数字或 ._-。", failed=True)
        parents = arguments.get("parents")
        if parents is None:
            parents = []
        if not isinstance(parents, list) or not all(isinstance(item, str) for item in parents):
            return ToolResult(output="parents 应当是实际使用的来源 handle 数组。", failed=True)
        scope = scope_for(session, arguments["root"])
        permitted, reason = scope.permitted("write", {"path": path_raw})
        if not permitted:
            return ToolResult(output=f"文件未登记：{reason}", failed=True)
        source = scope.write_path(path_raw)
        deliverables = scope.outputs.resolve() if scope.outputs is not None else None
        owned = source.is_relative_to(scope.writable) or (
            deliverables is not None and source.is_relative_to(deliverables)
        )
        if not source.is_file() or source.is_symlink() or not owned:
            return ToolResult(output="文件未登记：目标不存在、不属于本任务或不是普通文件。", failed=True)
        if any(not isinstance(item, str) or not item.strip() for item in parents):
            return ToolResult(output="文件未登记：来源 handle 不能为空。", failed=True)
        if any(not handle_like(item) for item in parents) or len(set(parents)) != len(parents):
            return ToolResult(output="文件未登记：来源须为不重复的实际登记 handle。", failed=True)
        bad = await asyncio.to_thread(unusable, parents, ledger)
        if bad:
            return ToolResult(output="文件未登记：来源不可用：" + "；".join(f"{key} {why}" for key, why in bad), failed=True)
        return await self._persist(source, summary.strip(), parents, label, session, ledger)

    @classmethod
    async def _persist(cls, source: Path, summary: str, parents: list[str], label: str, session: Any, ledger: SessionLedger) -> ToolResult:
        """写盘在线程里，登记在事件循环里。

        取消只会在 `await` 处抛给调用方；如果把 `ledger.add` 也放进线程，调用方
        已经收到取消，线程却会继续把条目写进登记表，留下一条没人认领的“迟到成功”。
        写盘留在线程是必要的（同步 IO 不能占着事件循环），登记这一步必须是可取消的。
        """
        written = await asyncio.to_thread(cls._write_copy, source, parents, session)
        if isinstance(written, ToolResult):
            return written
        saved, digest = written
        await asyncio.to_thread(ledger.reconcile)
        fingerprint = fingerprint_parts(digest, tuple(parents), source.name, session.task_id or session.id)
        for entry in ledger.find(kind="artifact", fingerprint=fingerprint):
            if entry.meta.get("kind") == "analysis_result" and entry.status == "active" and entry.file_state == "ok" and entry.path == saved:
                return ToolResult(output=f"文件版本已经登记为 {entry.handle}，可由 registry 核对和读取。", meta={"handle": str(entry.handle), "reused": True, "sha256": digest})
        entry = ledger.add("artifact", path=saved, summary=summary, fingerprint=fingerprint, parents=parents,
                           meta={"kind": "analysis_result", "file": source.name, "label": label, "sha256": digest, "sources": parents, "source_status": "explicit" if parents else "unknown"},
                           link_current_receptor=False, published_by=session.task_id or session.id)
        return ToolResult(output=f"已登记普通文件 {source.name} 为 {entry.handle}；来源 {'、'.join(parents) if parents else '未确认'}；可由 registry 核对后读取。",
                          meta={"handle": str(entry.handle), "sha256": digest, "path": str(saved), "reused": False})

    @staticmethod
    def _write_copy(source: Path, parents: list[str], session: Any) -> tuple[Path, str] | ToolResult:
        """把源文件写成内容寻址副本；共用 publish_file_copy，不另立发布策略。"""
        try:
            data = source.read_bytes()
        except OSError:
            return ToolResult(output="文件未登记：读取当前文件失败，请核对它是否还在。", failed=True)
        if not data:
            return ToolResult(output="文件未登记：当前文件为空。", failed=True)
        params = {"version": 1, "sha256": hashlib.sha256(data).hexdigest(), "name": source.name, "parents": parents, "task": session.task_id or session.id}
        try:
            saved, digest, _reused = publish_file_copy(
                source,
                dest_root=artifact_root(),
                stem=source.stem,
                params=params,
                filename=source.name,
                expected_sha256=params["sha256"],
            )
        except SourceChanged:
            return ToolResult(output="文件未登记：复制期间工作文件发生变化，请核对当前版本。", failed=True)
        except RegistrationError as error:
            if error.code == "empty_source":
                return ToolResult(output="文件未登记：当前文件为空。", failed=True)
            if error.code == "verify_failed":
                return ToolResult(output="文件未登记：持久副本校验不一致。", failed=True)
            return ToolResult(output="文件未登记：持久化失败，交付目录写入没有完成。", failed=True)
        except OSError:
            # 落盘失败时不能留下半个引用：没写进交付目录就等于没登记。
            return ToolResult(output="文件未登记：持久化失败，交付目录写入没有完成。", failed=True)
        return saved, digest


def domain_tools() -> list[Tool]:
    return [RegisterArtifactTool()]


if __name__ == "__main__":
    from debug_tools import main

    raise SystemExit(main(__name__, domain_tools()))

