from __future__ import annotations

import asyncio
import hashlib
import json
import multiprocessing
import os
import re
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import tomli_w

from . import atomic
from .file_log import record as log_read
from .models import INTERRUPTED_STATUS_NOTE, Session, new_session_id, sync_sequences
from .paths import config_home

STATE_VERSION = 2

SESSIONS_DIRECTORY = "sessions"
"""每份会话正文的位置，与索引文件同目录。

索引（`state.toml`）只放全局设置与会话编号。正文按会话分文件之后，一次
保存只重写改动过的那一份：原先每次都要把全部会话序列化一遍，三十多 MB、
一千多行，在界面线程里同步做要一秒多。
"""

SESSION_FILE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
"""会话编号的形状。它要拼文件名，手工改过的编号不能直接拿来用。"""

_FILE_CACHE_LIMIT = 512
_FILE_CACHE: dict[Path, tuple[tuple[int, int, int, int], dict[str, Any], str]] = {}
"""已经解析过的会话正文（数据、指纹），按文件签名复用。

缓存里放的是解析出来的字典，不是会话对象：网页服务与应用跑在同一个进程里，
共用同一个会话对象会让一边读到另一边正在改的列表。构造对象只要几十毫秒，
比重新解析 TOML 便宜得多。

两个线程都会往里写，不加锁：命中与否错了只多解析一次，而字典自身的读写是
原子的。只在淘汰那一刻要小心，见 `_remember_file`。
"""

# 侧栏宽度的取值区间。下限保证标题还能认出几个字，上限保证中间那一栏不会被挤没。
RAIL_MIN, RAIL_MAX = 16, 60
SIDE_MIN, SIDE_MAX = 20, 60


LOST_CAMPAIGN_NOTE = "多角色执行随上次退出中断，需要重新派发"


def _settle_lost_campaign(session: Session) -> None:
    """上次退出时还在跑的多角色执行，落成失败并说明原因。

    调度器是内存对象（`host._campaigns`），重启之后没有执行者。留着
    `delegating` / `research` / `integration`，界面会一直显示一个不会动的
    「研究进行中」，模型据此以为还在跑、不去重新派发（P-83）。

    只处理这三个状态：`planning` 是「排过计划」，可能是只做了预演，留着不算错。
    """
    from vsagent.core.agent.execution.campaign_state import DELEGATING, FAILED, INTEGRATION, RESEARCH

    if session.campaign_state not in (DELEGATING, RESEARCH, INTEGRATION):
        return
    session.campaign_state = FAILED
    blockers = list(session.task_state.blockers)
    if LOST_CAMPAIGN_NOTE not in blockers:
        session.task_state.apply(blockers=[*blockers, LOST_CAMPAIGN_NOTE])


def width_from(state: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    """读出状态文件里的一栏宽度，写坏或越界时退回默认值与区间。"""
    try:
        value = int(state.get(key, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))



def _digest(body: dict[str, Any]) -> str:
    """一份会话正文的指纹，用来判断这次保存要不要重写它。

    这里只需要「变没变」，格式无所谓：同一份内容用 TOML 算要 1.1 秒，
    用 JSON 算只要 0.12 秒。TOML 只写给真正变过的那几份。
    """
    text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _remember_file(
    path: Path,
    signature: tuple[int, int, int, int],
    data: dict[str, Any],
    digest: str,
) -> None:
    """记下一份刚解析过的会话正文。超量时丢掉最早记下的那一份。"""
    if path not in _FILE_CACHE and len(_FILE_CACHE) >= _FILE_CACHE_LIMIT:
        # 两个线程可能同时到这里，看到同一个「最早那份」。带默认值地删除，
        # 后到的那个删不到就算了，不能让一次读取因为淘汰而抛错。
        _FILE_CACHE.pop(next(iter(_FILE_CACHE)), None)
    _FILE_CACHE[path] = (signature, data, digest)


def _save_process_main(
    manager: "SessionManager",
    path: str | None,
    session_ids: set[str] | None,
    revision: int,
    conn: Any,
) -> None:
    """独立进程入口：继承 fork 时的会话快照，序列化并写盘后回传结果。"""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        os.close(devnull)
        snapshot = manager._save_snapshot(
            path, session_ids, revision=revision
        )
        written = manager._write_snapshot(snapshot)
    except BaseException as error:
        # 子进程边界要把失败原因交回父进程；子进程自身退出码也标成失败。
        conn.send((False, f"{type(error).__name__}: {error}"))
        conn.close()
        raise SystemExit(1)
    conn.send((True, (written, snapshot[7], snapshot[8], snapshot[9])))
    conn.close()


class SessionManager:
    """管理会话的创建、切换与持久化。"""

    def __init__(self, state_path: Path | None = None) -> None:
        self.state_path = state_path or default_state_path()
        self.sessions: dict[str, Session] = {}
        self.current_session_id: str = ""
        self.theme: str = "textual-dark"
        self.last_model_id: str = ""
        self.last_agent: str = "Build"
        self.show_thinking: bool = True
        # 聊天界面两栏的宽度由用户拖动分栏界线决定，启动时按状态文件里那一份摆回来。
        self.rail_width: int = 30
        self.side_width: int = 30
        # 上次写出去的正文，按会话编号记。内容一样就跳过：一次保存只动
        # 改动过的那几份，不再把全部历史重写一遍。
        self._written: dict[str, str] = {}
        self._written_base: Path | None = None
        # Session objects stay on the event loop. These locks order process writes against
        # synchronous user-initiated saves and serialize async snapshots from this loop.
        self._save_lock = threading.Lock()
        self._async_save_lock = asyncio.Lock()
        self._save_revision = 0
        # 状态版本与脏会话：自动保存只处理有变化的会话，保存完成只确认本次快照版本。
        self.state_revision = 0
        self.persisted_revision = 0
        self.dirty_sessions: set[str] = set()
        self.save_in_progress = False
        self._save_active = 0
        self._dirty_versions: dict[str, int] = {}
        self._globals_dirty_at: int | None = None

    @property
    def has_unsaved_changes(self) -> bool:
        """当前状态版本是否还没写入磁盘。"""
        return self.state_revision != self.persisted_revision

    def mark_dirty(self, session_id: str | None = None) -> int:
        """登记一次状态变化；只给编号时记脏会话，空编号记全局设置。"""
        self.state_revision += 1
        if session_id:
            self.dirty_sessions.add(session_id)
            self._dirty_versions[session_id] = self.state_revision
        else:
            self._globals_dirty_at = self.state_revision
        return self.state_revision

    def _begin_save(self) -> None:
        self._save_active += 1
        self.save_in_progress = True

    def _end_save(self) -> None:
        self._save_active = max(0, self._save_active - 1)
        self.save_in_progress = self._save_active > 0

    @property
    def current(self) -> Session:
        """返回当前会话，不存在时自动创建。"""
        session = self.sessions.get(self.current_session_id)
        if session is None:
            session = self.new_session()
        return session

    def new_session(
        self, title: str = "New Session", *, workspace_mode: str = ""
    ) -> Session:
        """创建新会话并切换为当前会话。

        `workspace_mode` 由产品入口显式传入：科研主控用 `task`，软件维护用
        `project`。库本身的默认空值保留给直接构造会话的测试与工具。
        """
        session = self.create_session(title, workspace_mode=workspace_mode)
        self.current_session_id = session.id
        self.mark_dirty()
        return session

    def create_session(
        self,
        title: str = "New Session",
        *,
        parent_id: str = "",
        root_id: str = "",
        depth: int = 0,
        origin: str = "user",
        seed_start: int = 0,
        seed_end: int = 0,
        status: str = "idle",
        spawned_at: float = 0.0,
        workspace_mode: str = "",
    ) -> Session:
        """创建一个会话，**不切换**当前会话。

        子 agent 必须走这一条：切换 current 会让根会话界面在下次重建时读到子会话，
        而子 agent 是后台跑的另一条线，跟用户正看着哪一屏没有关系。
        """
        session = Session(id=new_session_id(), title=title)
        session.model_id = self.last_model_id
        session.agent_name = self.last_agent
        session.parent_id = parent_id
        session.root_id = root_id
        session.depth = depth
        session.origin = origin
        session.seed_start = seed_start
        session.seed_end = seed_end
        session.status = status
        session.spawned_at = spawned_at
        session.workspace_mode = str(workspace_mode or "")
        self.sessions[session.id] = session
        self.mark_dirty(session.id)
        return session

    def children_of(self, session_id: str) -> list[Session]:
        """某个会话的直接子 agent，按创建时间升序。"""
        children = [
            session
            for session in self.sessions.values()
            if session.parent_id == session_id
        ]
        return sorted(children, key=lambda item: item.created_at)

    def root_sessions(self) -> list[Session]:
        """根会话列表，按更新时间倒序。子 agent 不进会话选择器。"""
        return [
            session
            for session in self.list_sessions()
            if not session.parent_id and session.depth == 0
        ]

    def get_session(self, session_id: str) -> Session | None:
        """按 ID 取会话。"""
        return self.sessions.get(session_id)

    def switch_session(self, session_id: str) -> Session | None:
        """切换当前会话，ID 不存在时返回 None。"""
        if session_id not in self.sessions:
            return None
        if self.current_session_id != session_id:
            self.current_session_id = session_id
            self.mark_dirty()
        return self.sessions[session_id]

    def list_sessions(self) -> list[Session]:
        """按更新时间倒序返回会话列表。"""
        return sorted(self.sessions.values(), key=lambda item: item.updated_at, reverse=True)

    def rename_session(self, session_id: str, title: str) -> bool:
        """重命名会话，返回是否成功。

        顺手把来源记成 `user`：自动起名只覆盖 `default`，人改过的名字
        下一轮不能再被模型改掉。
        """
        session = self.sessions.get(session_id)
        if session is None:
            return False
        value = title.strip()
        if value:
            session.title = value
            session.title_source = "user"
        session.touch()
        self.mark_dirty(session.id)
        return True

    def delete_session(self, session_id: str) -> bool:
        """删除会话，删掉当前会话时自动切到最近的根会话。

        删根会话要连它的子 agent 一起删：子 agent 的 `parent_id` 指向一个
        已经不存在的会话时，右栏永远列不出来，状态文件里却还留着它们的消息。
        """
        if session_id not in self.sessions:
            return False
        doomed = {session_id}
        doomed.update(
            session.id
            for session in self.sessions.values()
            if session.parent_id == session_id
        )
        for sid in doomed:
            del self.sessions[sid]
            self.dirty_sessions.discard(sid)
            self._dirty_versions.pop(sid, None)
        if self.current_session_id in doomed:
            remaining = self.root_sessions() or self.list_sessions()
            self.current_session_id = remaining[0].id if remaining else ""
        self.mark_dirty()
        return True

    def clear_messages(self, session_id: str) -> bool:
        """清空会话内的消息。"""
        session = self.sessions.get(session_id)
        if session is None:
            return False
        session.messages.clear()
        session.touch()
        self.mark_dirty(session.id)
        return True

    def _globals(self) -> dict[str, Any]:
        """索引文件里的全局部分：窗口设置与当前会话，不含会话正文。"""
        return {
            "version": STATE_VERSION,
            "theme": self.theme,
            "current_session_id": self.current_session_id,
            "last_model_id": self.last_model_id,
            "last_agent": self.last_agent,
            "show_thinking": self.show_thinking,
            "rail_width": self.rail_width,
            "side_width": self.side_width,
        }

    def _session_path(self, base: Path, session_id: str) -> Path:
        return base / SESSIONS_DIRECTORY / f"{session_id}.toml"

    def _partial_work(self, session_ids: set[str]) -> bool:
        """部分自动保存是否有需要写盘的内容。"""
        if self._globals_dirty_at is not None:
            return True
        for session in self.list_sessions():
            if not SESSION_FILE_ID.match(session.id):
                continue
            if session.id not in self._written:
                return True
            if session.id in session_ids and session.id in self.dirty_sessions:
                return True
        return False

    def _save_snapshot(
        self,
        path: str | Path | None = None,
        session_ids: set[str] | None = None,
        *,
        revision: int | None = None,
    ) -> tuple[
        Path,
        Path,
        dict[str, Any],
        list[dict[str, Any]],
        list[tuple[str, dict[str, Any]]],
        dict[str, str],
        int,
        int,
        dict[str, int],
        int | None,
    ]:
        """捕获纯字典快照；异步保存在 fork 子进程里调用，读到的是 fork 那一刻的内存副本。"""
        target = Path(path) if path else self.state_path
        base = target.parent
        if self._written_base != base:
            self._written.clear()
            self._written_base = base
        requested = None if session_ids is None else set(session_ids)
        entries: list[dict[str, Any]] = []
        bodies: list[tuple[str, dict[str, Any]]] = []
        for session in self.list_sessions():
            if not SESSION_FILE_ID.match(session.id):
                entries.append(session.to_dict())
                continue
            entries.append({"id": session.id})
            if session.id not in self._written:
                include = True
            elif requested is None:
                include = True
            else:
                include = (
                    session.id in requested and session.id in self.dirty_sessions
                )
            if include:
                bodies.append((session.id, session.to_dict()))
        included_ids = {session_id for session_id, _body in bodies}
        if requested is None:
            dirty_snapshot = dict(self._dirty_versions)
        else:
            dirty_snapshot = {
                session_id: revision
                for session_id, revision in self._dirty_versions.items()
                if session_id in included_ids
            }
        if revision is None:
            self._save_revision += 1
            revision = self._save_revision
        return (
            target,
            base,
            self._globals(),
            entries,
            bodies,
            dict(self._written),
            revision,
            self.state_revision,
            dirty_snapshot,
            self._globals_dirty_at,
        )

    @staticmethod
    def _write_snapshot(snapshot: tuple) -> dict[str, str]:
        """序列化并原子写入不可变快照，可在独立进程中执行。"""
        (
            target,
            base,
            globals_state,
            entries,
            bodies,
            written,
            _revision,
            _state_revision,
            _dirty_snapshot,
            _globals_dirty_at,
        ) = snapshot
        folder = base / SESSIONS_DIRECTORY
        for session_id, body in bodies:
            digest = _digest(body)
            if written.get(session_id) == digest:
                continue
            folder.mkdir(parents=True, exist_ok=True)
            atomic.write_text(
                folder / f"{session_id}.toml",
                tomli_w.dumps(body),
                newline="",
                mode=0o600,
            )
            written[session_id] = digest
        payload = {**globals_state, "sessions": entries}
        atomic.write_text(target, tomli_w.dumps(payload), newline="", mode=0o600)
        return written

    def _finish_save_process(
        self,
        process: Any,
        conn: Any,
    ) -> tuple[dict[str, str], int, dict[str, int], int | None]:
        """等待保存进程并回传结果；线程里释放写锁，主线程阻塞时同步保存也能接上。"""
        try:
            try:
                ok, payload = conn.recv()
            except EOFError:
                ok, payload = False, None
            process.join()
            if not ok:
                detail = payload or f"退出码 {process.exitcode}"
                raise RuntimeError(f"保存进程失败：{detail}")
            if process.exitcode != 0:
                raise RuntimeError(f"保存进程失败：退出码 {process.exitcode}")
            written, state_revision, dirty_snapshot, globals_dirty_at = payload
            return written, state_revision, dirty_snapshot, globals_dirty_at
        finally:
            try:
                process.join()
                process.close()
            finally:
                conn.close()
                self._save_lock.release()

    def _apply_save_meta(
        self,
        *,
        token: int,
        base: Path,
        state_revision: int,
        dirty_snapshot: dict[str, int],
        globals_dirty_at: int | None,
        written: dict[str, str],
    ) -> None:
        # A synchronous save may have run after the worker released the file lock but
        # before this coroutine resumed. Never let that older completion overwrite its cache.
        if token == self._save_revision:
            self._written = written
            self._written_base = base
        self.persisted_revision = max(self.persisted_revision, state_revision)
        for session_id, revision in dirty_snapshot.items():
            if self._dirty_versions.get(session_id) == revision:
                self.dirty_sessions.discard(session_id)
                self._dirty_versions.pop(session_id, None)
        if (
            globals_dirty_at is not None
            and self._globals_dirty_at == globals_dirty_at
        ):
            self._globals_dirty_at = None

    def _apply_save_result(self, snapshot: tuple, written: dict[str, str]) -> None:
        self._apply_save_meta(
            token=snapshot[6],
            base=snapshot[1],
            state_revision=snapshot[7],
            dirty_snapshot=snapshot[8],
            globals_dirty_at=snapshot[9],
            written=written,
        )

    def save_to_toml(self, path: str | Path | None = None) -> Path:
        """Synchronously save a complete state snapshot (for explicit user actions)."""
        self._begin_save()
        try:
            with self._save_lock:
                snapshot = self._save_snapshot(path)
                written = self._write_snapshot(snapshot)
                self._apply_save_result(snapshot, written)
            return snapshot[0]
        finally:
            self._end_save()

    async def save_to_toml_async(
        self,
        session_ids: set[str] | None = None,
        path: str | Path | None = None,
    ) -> Path:
        """在独立进程中序列化并写入状态快照。

        fork 时子进程继承此刻的会话内存，快照捕获、TOML 序列化与原子写盘都不在
        主进程执行；父进程只等待结果并确认版本。部分自动保存仍只序列化脏会话。
        """
        async with self._async_save_lock:
            if session_ids is not None and not self._partial_work(session_ids):
                return Path(path) if path else self.state_path
            self._begin_save()
            try:
                self._save_lock.acquire()
                target = Path(path) if path else self.state_path
                self._save_revision += 1
                token = self._save_revision
                context = multiprocessing.get_context("fork")
                recv_conn, send_conn = context.Pipe(duplex=False)
                process = context.Process(
                    target=_save_process_main,
                    args=(
                        self,
                        str(path) if path is not None else None,
                        session_ids,
                        token,
                        send_conn,
                    ),
                )
                try:
                    process.start()
                except BaseException:
                    recv_conn.close()
                    send_conn.close()
                    self._save_lock.release()
                    raise
                send_conn.close()
                worker = asyncio.create_task(
                    asyncio.to_thread(self._finish_save_process, process, recv_conn)
                )
                try:
                    result = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    # 子进程不能中途取消；等它写完并释放写锁后再传播取消，避免旧快照覆盖新保存。
                    try:
                        await worker
                    except Exception:
                        pass
                    raise
                written, state_revision, dirty_snapshot, globals_dirty_at = result
                self._apply_save_meta(
                    token=token,
                    base=target.parent,
                    state_revision=state_revision,
                    dirty_snapshot=dirty_snapshot,
                    globals_dirty_at=globals_dirty_at,
                    written=written,
                )
                return target
            finally:
                self._end_save()

    def load_from_toml(self, path: str | Path | None = None) -> bool:
        """从 TOML 文件载入状态，文件不存在时返回 False。"""
        target = Path(path) if path else self.state_path
        if not target.exists():
            log_read(target, purpose="state.load", ok=False, detail="文件不存在")
            return False
        try:
            with target.open("rb") as handle:
                state = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as error:
            # 坏状态文件在这里只记一笔再抛：上层要自己决定是重建还是退出。
            log_read(target, purpose="state.load", ok=False, detail=f"{type(error).__name__}：{error}")
            raise
        log_read(target, purpose="state.load", size=target.stat().st_size)
        self.load_from_state(state, base=target.parent)
        return True

    def _session_from(self, raw: Any, base: Path) -> Session | None:
        """把索引里的一条还原成会话；按合法 id 读取单独保存的会话文件。"""
        if not isinstance(raw, dict):
            return None
        session_id = str(raw.get("id") or "")
        if not SESSION_FILE_ID.match(session_id):
            return None
        path = self._session_path(base, session_id)
        # 只对「正文没了」跳过：其余 OSError 直接抛出去。临时打不开（句柄耗尽、
        # 网络盘抖动）时跳过一条，下一次保存就会把它的编号从索引里抹掉，
        # 会话从此在界面上消失。
        try:
            info = path.stat()
        except FileNotFoundError:
            # 正文没了：跳过这一条，不编一个空会话出来。
            return None
        signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        cached = _FILE_CACHE.get(path)
        if cached is not None and cached[0] == signature:
            session = Session.from_dict(cached[1])
            self._written[session_id] = cached[2]
            return session
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        data = tomllib.loads(text)
        session = Session.from_dict(data)
        digest = _digest(data)
        _remember_file(path, signature, data, digest)
        self._written[session_id] = digest
        return session

    def load_from_state(
        self, state: dict[str, Any], *, base: Path | None = None
    ) -> None:
        """按已经解析好的状态字典填充内存。

        与 load_from_toml 分开是为了让调用方自己掌握读取那一刻的内容：
        状态文件可能正被写入，调用方读到的字节需要自己校验完整与否，校验
        通过之后直接把这份字典交进来，不必再读一次文件。
        """
        folder = Path(base) if base is not None else self.state_path.parent
        self.sessions = {}
        self._written = {}
        self._written_base = folder
        for raw in state.get("sessions") or []:
            session = self._session_from(raw, folder)
            if session is None:
                continue
            # 上次退出时还在跑的，进程已经不在了。标成 interrupted 并留下
            # 明确说明，不能继续显示 running，也不伪装成正常 idle 完成。
            if session.status == "running":
                session.status = "interrupted"
                session.status_note = INTERRUPTED_STATUS_NOTE
                session.last_exit_reason = "process_restart"
            if isinstance(session.wait_state, dict) and session.wait_state.get("status") == "waiting":
                session.wait_state = {
                    **session.wait_state,
                    "status": "interrupted",
                    "ended_at": time.time(),
                    "reason": "process_restart",
                }
            _settle_lost_campaign(session)
            self.sessions[session.id] = session
        self.current_session_id = str(state.get("current_session_id", ""))
        if self.current_session_id not in self.sessions:
            first = self.list_sessions()
            self.current_session_id = first[0].id if first else ""
        self.theme = str(state.get("theme", self.theme))
        self.last_model_id = str(state.get("last_model_id", ""))
        self.last_agent = str(state.get("last_agent", self.last_agent))
        self.show_thinking = bool(state.get("show_thinking", True))
        self.rail_width = width_from(state, "rail_width", 30, RAIL_MIN, RAIL_MAX)
        self.side_width = width_from(state, "side_width", 30, SIDE_MIN, SIDE_MAX)
        self.state_revision = 0
        self.persisted_revision = 0
        self.dirty_sessions.clear()
        self._dirty_versions.clear()
        self._globals_dirty_at = None
        self.save_in_progress = False
        self._save_active = 0
        sync_sequences(
            (session.id for session in self.sessions.values()),
            (message.id for session in self.sessions.values() for message in session.messages),
            (
                part.id
                for session in self.sessions.values()
                for message in session.messages
                for part in message.parts
            ),
        )


def default_state_path() -> Path:
    """返回默认状态文件路径。"""
    return config_home() / "state.toml"

