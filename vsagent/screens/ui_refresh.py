from __future__ import annotations

import time
from typing import Callable, Iterable, Protocol

# 流式正文沿用消息区已有的 50ms 窗口，工具进度与科研主题各自留出更长的合并时间。
STREAM_REFRESH_SECONDS = 0.05
TOOL_REFRESH_SECONDS = 0.09
RESEARCH_REFRESH_SECONDS = 0.15
MAX_REFRESH_WAIT_SECONDS = 0.30

MESSAGES = "messages"
TOPICS = "topics"
RAIL = "rail"
RESEARCH = "research"
REFRESH_FLAGS = frozenset((MESSAGES, TOPICS, RAIL, RESEARCH))

FlushCallback = Callable[[frozenset[str]], None]


class TimerHandle(Protocol):
    def stop(self) -> None: ...


ScheduleCallback = Callable[[float, Callable[[], None]], TimerHandle]


class UIRefreshCoordinator:
    """合并界面刷新请求，并按会话隔离待执行的刷新。

    同一批事件只触发一次组件刷新；连续事件不会不断把定时器往后推，
    最长等待时间到达时先刷新一次，避免界面一直停在旧状态。
    """

    def __init__(
        self,
        flush: FlushCallback,
        schedule: ScheduleCallback,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_wait: float = MAX_REFRESH_WAIT_SECONDS,
    ) -> None:
        self._flush_callback = flush
        self._schedule = schedule
        self._clock = clock
        self._max_wait = max_wait
        self._session_id = ""
        self._dirty: set[str] = set()
        self._enabled: dict[str, bool] = {flag: True for flag in REFRESH_FLAGS}
        self._timer: TimerHandle | None = None
        self._deadline: float | None = None
        self._first_dirty_at: float | None = None

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def messages_dirty(self) -> bool:
        return MESSAGES in self._dirty

    @property
    def topics_dirty(self) -> bool:
        return TOPICS in self._dirty

    @property
    def rail_dirty(self) -> bool:
        return RAIL in self._dirty

    @property
    def research_dirty(self) -> bool:
        return RESEARCH in self._dirty

    @property
    def dirty_flags(self) -> frozenset[str]:
        return frozenset(self._dirty)

    def bind(self, session_id: str) -> None:
        """切到另一个会话时丢弃旧会话的全部待执行刷新。"""
        if session_id == self._session_id:
            return
        self.cancel()
        self._session_id = session_id

    def cancel(self) -> None:
        """停止定时器并清空待执行标记。"""
        self._stop_timer()
        self._dirty.clear()
        self._first_dirty_at = None

    def set_channel_enabled(self, flag: str, enabled: bool) -> None:
        """控制某个通道是否执行刷新；关闭时仍然保留脏标记。

        隐藏的侧栏继续接收事件，但只在重新显示时补一次刷新。
        """
        if self._enabled.get(flag, True) == enabled:
            return
        self._enabled[flag] = enabled
        if not enabled:
            if not self._active_dirty():
                self._stop_timer()
                self._first_dirty_at = None
            return
        if flag not in self._dirty:
            return
        now = self._clock()
        if self._first_dirty_at is None:
            self._first_dirty_at = now
        self._schedule_deadline(now, now)

    def request(
        self,
        flags: Iterable[str],
        delay: float,
        *,
        session_id: str | None = None,
    ) -> bool:
        """登记一批刷新标记，按给定延迟合并执行。"""
        if not self._accepts(session_id):
            return False
        requested = set(flags)
        if not requested:
            return False
        self._dirty.update(requested)
        active = self._active_dirty()
        if not active:
            return True
        now = self._clock()
        if self._first_dirty_at is None:
            self._first_dirty_at = now
        target = now + max(0.0, delay)
        deadline = min(target, self._first_dirty_at + self._max_wait)
        if self._deadline is not None and self._deadline <= deadline:
            return True
        self._schedule_deadline(deadline, now)
        return True

    def request_now(
        self,
        flags: Iterable[str],
        *,
        session_id: str | None = None,
    ) -> bool:
        """登记并立即执行，用于错误、权限与任务完成这类必须马上可见的事件。"""
        if not self._accepts(session_id):
            return False
        self._dirty.update(flags)
        self.flush()
        return True

    def flush(self) -> None:
        """执行当前所有已启用通道的脏标记。"""
        self._stop_timer()
        active = self._active_dirty()
        self._first_dirty_at = None
        if not active:
            return
        self._dirty.difference_update(active)
        self._flush_callback(frozenset(active))

    def _accepts(self, session_id: str | None) -> bool:
        if session_id is None or not session_id:
            return True
        if not self._session_id:
            self._session_id = session_id
            return True
        return session_id == self._session_id

    def _active_dirty(self) -> set[str]:
        return {flag for flag in self._dirty if self._enabled.get(flag, True)}

    def _schedule_deadline(self, deadline: float, now: float) -> None:
        self._stop_timer()
        self._deadline = deadline
        # Textual 的定时器不接受 0 间隔：立即刷新也给一个极短的正数窗口。
        delay = max(0.001, deadline - now)
        self._timer = self._schedule(delay, self._on_timer)

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        self._deadline = None

    def _on_timer(self) -> None:
        self._timer = None
        self._deadline = None
        self.flush()
