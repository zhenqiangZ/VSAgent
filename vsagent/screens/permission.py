from __future__ import annotations

from dataclasses import dataclass

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Static

from ..core.agent.permission import Verdict
from .click_dismiss import BODY_CLASS, ClickDismissModal

ARGUMENT_LIMIT = 2000
ARGUMENT_LABELS = {
    "bash": "命令",
    "read": "路径",
    "write": "路径",
    "patch": "路径",
    "grep": "模式",
}


def argument_label_for(tool_name: str) -> str:
    """主参数在弹窗上的标签。"""
    return ARGUMENT_LABELS.get(tool_name, "参数")


@dataclass(frozen=True)
class PermissionAnswer:
    """用户在弹窗上给出的答复。"""

    verdict: Verdict
    remember: bool
    family: bool = False
    hold: bool = False
    task: bool = False


class PermissionDialog(ClickDismissModal[PermissionAnswer]):
    """工具调用前的询问弹窗。

    统一版式：只展示这次要执行的命令（其他工具展示主参数），不展示工具名、
    原因、角色或任务范围。动作按钮只有「拒绝」「仅允许本次」「本会话全部免批」，
    任务模式下多一个「允许当前任务」。
    """

    BINDINGS = [
        Binding("enter", "allow", "允许一次", priority=True),
        Binding("y", "allow", "允许一次", priority=True),
        Binding("t", "allow_task", "允许当前任务", priority=True),
        Binding("a", "allow_always", "本会话全部免批", priority=True),
        Binding("n", "deny", "拒绝", priority=True),
        Binding("escape", "deny", "拒绝", priority=True),
    ]

    CANCEL_RESULT = PermissionAnswer(Verdict.DENY, False)

    def __init__(
        self,
        tool_name: str,
        argument: str,
        agent_name: str,
        reason: str,
        *,
        task_mode: bool = False,
        task_scope: dict[str, object] | None = None,
        role: str = "",
        operation: str = "",
        target: str = "",
        impact: str = "",
    ) -> None:
        super().__init__()
        self._tool_name = tool_name
        self._argument = argument
        # 保留这些字段供调用方与既有判据读取，但弹窗正文只渲染执行命令。
        self._agent_name = agent_name
        self._reason = reason
        self._task_mode = task_mode
        self._task_scope = dict(task_scope or {})
        self._role = role
        self._operation = operation
        self._target = target
        self._impact = impact
        self._argument_label = argument_label_for(tool_name)

    def compose(self) -> ComposeResult:
        with Vertical(id="permission-dialog", classes=BODY_CLASS):
            yield Static(self._argument_label, id="permission-label", markup=False)
            with VerticalScroll(id="permission-argument"):
                yield Static(self.argument_text(), id="permission-argument-text", markup=False)
            with Horizontal(id="permission-actions"):
                yield Button("拒绝", id="permission-deny")
                if self._task_mode and self._task_scope:
                    yield Button("允许当前任务", id="permission-allow-task")
                yield Button("仅允许本次", id="permission-allow-once")
                yield Button("本会话全部免批", id="permission-all")

    def argument_text(self) -> str:
        """参数预览正文，过长时截断。"""
        argument = self._argument or "（无）"
        if len(argument) > ARGUMENT_LIMIT:
            argument = argument[: ARGUMENT_LIMIT - 1] + "…"
        return argument

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """按钮与快捷键共用同一套返回值。"""
        event.stop()
        if event.button.id == "permission-allow-task":
            self.action_allow_task()
        elif event.button.id == "permission-allow-once":
            self.action_allow()
        elif event.button.id == "permission-all":
            self.action_allow_always()
        elif event.button.id == "permission-deny":
            self.action_deny()

    def action_allow(self) -> None:
        """允许这一次；永不把 task 置真。"""
        self.dismiss(PermissionAnswer(Verdict.ALLOW, False))

    def action_allow_task(self) -> None:
        """Allow only the current task; the loop re-checks scope before I/O."""
        if not self._task_mode or not self._task_scope:
            # 没有任务范围时不存在这个按钮；键盘按到 t 也不静默拒绝。
            return
        self.dismiss(PermissionAnswer(Verdict.ALLOW, False, task=True))

    def action_allow_always(self) -> None:
        """本会话所有工具一次性免批（应用层会同步到同一任务家族）。"""
        self.dismiss(PermissionAnswer(Verdict.ALLOW, True))

    def action_deny(self) -> None:
        """拒绝这一次。"""
        self.dismiss(PermissionAnswer(Verdict.DENY, False))
