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
TITLE_ACTIONS = {
    "bash": "运行这条命令",
    "read": "读取这个路径",
    "grep": "在这个路径里检索",
    "write": "写入这个路径",
    "patch": "修改这个路径",
    "register_artifact": "登记这份交付物",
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

    任务模式按 RT5-02 的两套原文展示；按钮与快捷键都返回真实
    Verdict/task 字段。非任务维护模式保留原有家族/会话弹窗。
    """

    BINDINGS = [
        Binding("enter", "allow", "允许一次", priority=True),
        Binding("y", "allow", "允许一次", priority=True),
        Binding("f", "allow_family", "同任务家族允许", priority=True),
        Binding("a", "allow_always", "本会话全部允许", priority=True),
        Binding("t", "allow_task", "允许当前任务", priority=True),
        Binding("h", "hold", "先扣住", priority=True),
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
        if self._task_mode:
            yield from self._compose_task()
            return
        with Vertical(id="permission-dialog", classes=BODY_CLASS):
            yield Static("VSAgent　请求执行权限", id="permission-eyebrow", markup=False)
            yield Static(self.title_text(), id="permission-title", markup=False)
            yield Static(
                f"Agent {self._agent_name}　·　工具 {self._tool_name}",
                id="permission-detail",
                markup=False,
            )
            yield Static(self._argument_label, id="permission-label", markup=False)
            with VerticalScroll(id="permission-argument"):
                yield Static(self.argument_text(), id="permission-argument-text", markup=False)
            if self._reason:
                with Horizontal(id="permission-reason-row"):
                    yield Static("⚠", id="permission-reason-icon", markup=False)
                    yield Static(f"原因　{self._reason}", id="permission-reason", markup=False)
            yield Static("─" * 200, id="permission-divider", markup=False)
            with Horizontal(id="permission-actions"):
                yield Static("拒绝  N", id="permission-deny", markup=False)
                yield Static("先扣住  H", id="permission-hold", markup=False)
                yield Static("全部允许  A", id="permission-all", markup=False)
                yield Static("家族允许  F", id="permission-family", markup=False)
                yield Static("允许一次  Y", id="permission-allow", markup=False)
            yield Static(self.hint_text(), id="permission-hint")

    def _compose_task(self) -> ComposeResult:
        with Vertical(id="permission-dialog", classes=BODY_CLASS):
            yield Static("VSAgent　请求执行权限", id="permission-eyebrow", markup=False)
            yield Static(self.title_text(), id="permission-title", markup=False)
            if self._task_scope:
                yield Static(self.task_scope_text(), id="permission-task-scope", markup=False)
                yield Static(self._argument_label, id="permission-label", markup=False)
                with VerticalScroll(id="permission-argument"):
                    yield Static(
                        self.argument_text(), id="permission-argument-text", markup=False
                    )
                with Horizontal(id="permission-actions"):
                    yield Button("允许当前任务", id="permission-allow-task")
                    yield Button("仅允许本次", id="permission-allow-once")
                    yield Button("拒绝", id="permission-deny")
            else:
                yield Static(self.single_scope_text(), id="permission-single-scope", markup=False)
                with Horizontal(id="permission-actions"):
                    yield Button("仅允许本次", id="permission-allow-once")
                    yield Button("拒绝", id="permission-deny")

    def title_text(self) -> str:
        """任务模板标题或旧维护弹窗标题。"""
        if self._task_mode and self._task_scope:
            role = str(self._task_scope.get("role") or self._role or "当前角色")
            return f"是否允许{role}在本次任务中执行以下操作？"
        if self._task_mode:
            role = self._role or self._agent_name
            operation = (
                self._operation
                or TITLE_ACTIONS.get(self._tool_name, f"执行 {self._tool_name}")
            )
            return f"{role} 请求{operation}"
        action = TITLE_ACTIONS.get(self._tool_name, "执行这次调用")
        return f"允许 {self._tool_name} {action}？"

    def task_scope_text(self) -> str:
        """任务授权原文：只显示服务端给出的真实字段，没有值时写无。"""
        scope = self._task_scope
        goal = str(scope.get("goal") or "").strip() or "无"
        operations = str(
            scope.get("operations")
            or (
                f"{scope.get('operation_text') or scope.get('operation') or self._operation}"
                f"（{scope.get('tool') or self._tool_name}）"
            )
        ).strip() or "无"
        raw_inputs = scope.get("readonly_inputs") or scope.get("inputs") or []
        inputs = "、".join(str(item) for item in raw_inputs) or "无"
        raw_roots = scope.get("writable_roots") or []
        roots = "、".join(str(item) for item in raw_roots) or "无"
        verified = str(
            scope.get("capability_text")
            or scope.get("verified_capabilities")
            or "未验证"
        )
        return "\n".join(
            (
                f"任务目标　{goal}",
                f"操作范围　{operations}",
                f"只读输入　{inputs}",
                f"可写目录　{roots}",
                f"执行环境及限制　{verified}",
                "授权在任务结束或撤销时失效。未列出的操作需要重新判断。",
            )
        )

    def single_scope_text(self) -> str:
        """单次决策原文：无可用任务范围时只展示本次确认所需信息。"""
        target = (self._target or self._argument or "无").strip() or "无"
        reason = (self._reason or "需要确认").strip()
        impact = self._impact or "本次操作只影响当前请求，不会自动获得后续审批权限。"
        return "\n".join(
            (
                f"涉及对象　{target}",
                f"需要确认的原因　{reason}",
                f"可能影响　{impact}",
            )
        )

    def hint_text(self) -> str:
        """底部一行小字：写出键盘动作的真实范围。"""
        if self._task_mode:
            if self._task_scope:
                return "回车/Y 仅允许本次　·　T 允许当前任务（任务结束或撤销后失效）　·　N 拒绝"
            return "回车/Y 仅允许本次　·　没有可用任务范围，不展示任务授权　·　N 拒绝"
        return (
            "回车允许一次　·　F 同一任务同类调用放行（有工具名单、预算与有效期）　·　"
            "A 之后本会话不再询问（含越界与计费），切换会话恢复。　·　"
            "H 先扣住，回来再说　·　点空白处拒绝"
        )

    def argument_text(self) -> str:
        """参数预览正文，过长时截断并写明去哪里看全文。"""
        argument = self._argument or "（无）"
        if len(argument) > ARGUMENT_LIMIT:
            argument = (
                argument[: ARGUMENT_LIMIT - 3]
                + "…（已截断，完整参数见消息区里的工具卡片）"
            )
        return argument

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """任务模式的真实按钮与对应 action 共用同一个返回值。"""
        event.stop()
        if event.button.id == "permission-allow-task":
            self.action_allow_task()
        elif event.button.id == "permission-allow-once":
            self.action_allow()
        elif event.button.id == "permission-deny":
            self.action_deny()

    def action_allow(self) -> None:
        """允许这一次；永不把 task 置真。"""
        self.dismiss(PermissionAnswer(Verdict.ALLOW, False))

    def action_allow_task(self) -> None:
        """Allow only the current task; the loop re-checks scope before I/O."""
        if not self._task_mode or not self._task_scope:
            self.action_deny()
            return
        self.dismiss(PermissionAnswer(Verdict.ALLOW, False, task=True))

    def action_allow_family(self) -> None:
        """允许这一类调用，范围限定在同一任务家族与授权的预算之内。"""
        if self._task_mode:
            self.action_deny()
            return
        self.dismiss(PermissionAnswer(Verdict.ALLOW, False, family=True))

    def action_allow_always(self) -> None:
        """允许这一次，并把本会话的所有工具调用一次性放行。"""
        if self._task_mode:
            self.action_deny()
            return
        self.dismiss(PermissionAnswer(Verdict.ALLOW, True))

    def action_hold(self) -> None:
        """先扣住这一步：这一轮停下，等用户回来批准后再执行。"""
        if self._task_mode:
            self.action_deny()
            return
        self.dismiss(PermissionAnswer(Verdict.DENY, False, hold=True))

    def action_deny(self) -> None:
        """拒绝这一次。"""
        self.dismiss(PermissionAnswer(Verdict.DENY, False))
