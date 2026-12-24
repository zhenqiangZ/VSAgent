from __future__ import annotations

import asyncio
import importlib
import json
import os
import pkgutil
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("VSA_WORKSPACES_ROOT", str(ROOT / ".probe" / "workspaces"))
# 冒烟夹具验证根会话的软件维护工具，显式使用项目目录，不混入任务隔离。
os.environ.setdefault("VSA_WORKSPACE_MODE", "project")
sys.path.insert(0, str(ROOT))

# 搜索增强推理在应用层默认 shadow；冒烟检查按固定请求条数断言，先关掉。
os.environ.setdefault("VSA_SAR", "off")

import vsagent  # noqa: E402
from vsagent import palette as ui_palette  # noqa: E402
import re  # noqa: E402
from rich.cells import cell_len  # noqa: E402
from rich.text import Text  # noqa: E402
from textual import events  # noqa: E402
from textual.app import App, ComposeResult  # noqa: E402
from textual.css.stylesheet import Stylesheet  # noqa: E402
from textual.drivers import web_driver  # noqa: E402
from textual.scrollbar import ScrollTo  # noqa: E402
from textual.screen import Screen  # noqa: E402
from textual.widget import Widget  # noqa: E402
from textual.widgets import Input, ListView, Static  # noqa: E402

from vsagent.app import VSAgentApp  # noqa: E402
from vsagent.core.agent.state.memory import MemoryStore
from vsagent.core.agent.permission import PermissionPolicy, Verdict  # noqa: E402
from vsagent.core.agent.roles.prompt import KEEP_MESSAGES
from vsagent.core.command_registry import CommandRegistry  # noqa: E402
from vsagent.core.connection import (  # noqa: E402
    Connection,
    connection_path_for,
    save_connection,
)
from vsagent.core.event_bus import EventBus  # noqa: E402
from vsagent.core.exporter import export_filename, render_session_markdown  # noqa: E402
from vsagent.core.external_editor import (  # noqa: E402
    build_command,
    editor_buffer_path,
    read_buffer,
    resolve_editor,
    split_editor_command,
    write_buffer,
)
from vsagent.core.file_refs import resolve_file_refs  # noqa: E402
from vsagent.core.models import (  # noqa: E402
    EFFORTS,
    Event,
    Hypothesis,
    Message,
    Part,
    PartType,
    Session,
    Step,
    ToolStatus,
)
from vsagent.core.project_scan import BEGIN_MARK, END_MARK  # noqa: E402
from vsagent.core.session_manager import (  # noqa: E402
    RAIL_MIN,
    SIDE_MIN,
    SessionManager,
)
from vsagent.screens.chat import ChatScreen, SideOptionList, SidePanel, research_rich_text, research_summary  # noqa: E402
from vsagent.screens.connection_form import ConnectionFormScreen  # noqa: E402
from vsagent.screens.context_usage import ContextUsageScreen  # noqa: E402
from vsagent.screens.forward_guard import ForwardGuard  # noqa: E402
from vsagent.screens.help import HelpScreen  # noqa: E402
from vsagent.screens.home import (  # noqa: E402
    QUICK_TEMPLATES,
    HomeAction,
    HomeInput,
    HomeScreen,
    QuickTask,
)
from vsagent.screens.message import MessageScreen  # noqa: E402
from vsagent.screens.permission import PermissionDialog  # noqa: E402
from vsagent.screens.session_picker import (  # noqa: E402
    ConfirmDialog,
    RenameDialog,
    SessionPickerScreen,
)
from vsagent.screens.theme_selector import ThemeSelectorScreen  # noqa: E402
from vsagent.screens.tools_panel import ToolsPanelScreen  # noqa: E402
from vsagent.widgets.agent_autocomplete import AGENTS  # noqa: E402
from vsagent.widgets.command_palette import CommandPalette  # noqa: E402
from vsagent.widgets.editor_pane import (  # noqa: E402
    IGNORED_DIRS,
    EditorPane,
    search_files,
)
from vsagent.widgets.messages_pane import (  # noqa: E402
    HISTORY_PAGE,
    MAX_MOUNTED,
    MAX_MOUNTED_UNITS,
    MessagesPane,
    ReasoningPartView,
    SimplePartView,
    TextPartView,
    ToolCard,
)
from vsagent.widgets.session_list import (  # noqa: E402
    NewTaskRow,
    SessionList,
    SessionRow,
)
from vsagent.widgets.splitter import Splitter  # noqa: E402
from vsagent.widgets.topic_list import TopicList, TopicRow  # noqa: E402
from vsagent.widgets.status_bar import (  # noqa: E402
    SidebarToggle,
    StatusBar,
    format_tokens,
    git_branch,
    shorten_path,
)
from vsagent.widgets.toast import ToastNotification, ToastRack  # noqa: E402
from vsagent.widgets.top_bar import TopBar, TopLink  # noqa: E402

import vsagent.widgets.status_bar as status_bar_module  # noqa: E402

# test_agent 与本文件同目录。按文件路径加载本文件时（`.probe/check_command_coverage.py`
# 就是这么做的）`tests` 不在搜索路径上，这里自己补一次。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_agent import CHECKS as AGENT_CHECKS  # noqa: E402
from test_agent import run_agent_checks  # noqa: E402

# 界面这一侧的生成走真实接口那条链路，远端模型由回环地址上的假服务替换。
from fake_model_server import (  # noqa: E402
    FakeModelServer,
    Reply,
    delta_chunk,
    reasoning_chunks,
    text_chunks,
    tool_call_delta,
    usage_chunk,
)

STATE_PATH = ROOT / ".probe" / "state_test.toml"

# 一轮回复的脚本。第一步返回思考、正文、一次工具调用，第二步给出收尾正文。
# 界面这一侧的断言都建立在这一段固定的内容上。
REPLY_TEXT = "这是界面测试用的流式回复，分片到达之后再合并。"
SUMMARY_TEXT = "看完了，就这些。"
TOOL_MARK = "echo hi"
TOOL_OUTPUT = "hi"
READ_PREFIX = "smoke-read"
READ_FILES: list[Path] = []

# 每条分片之间的间隔。窗口合并那一条断言要求窗口里真的攒得住多份增量：分片间隔要明显短于
# 合并窗口，否则每条分片各自进入一个窗口，合并就看不出来。服务把所有分片一次写完的话，
# 界面上只看到一次更新，那条断言同样失去意义。
CHUNK_DELAY = 0.004

CHECKS: list[str] = []


def build_app(state_path: Path, **options: object) -> VSAgentApp:
    """冒烟测试用的应用：判定层不拦任何工具。

    这一组断言验的是界面。默认策略会让需要确认的工具停下来等答复，而这里排的
    应答脚本带一个主控获准的 read 调用，界面上没有东西去答复它。判定那一条链由
    test_agent.py 验，弹窗自己那几条断言在第 4 步单独开，那一条自己传 policy。
    """
    return VSAgentApp(
        root=ROOT,
        state_path=state_path,
        policy=PermissionPolicy(default_ask=frozenset()),
        **options,  # type: ignore[arg-type]
    )


def _read_arguments() -> dict:
    """每次脚本工具调用用一份新的只读夹具，避免同一会话的读取去重吞掉正文。"""
    path = ROOT / ".probe" / f"{READ_PREFIX}-{len(READ_FILES) + 1}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("hi\n", encoding="utf-8")
    READ_FILES.append(path)
    return {"path": str(path.relative_to(ROOT))}


def script_reply(
    server: FakeModelServer,
    *,
    tool_name: str = "read",
    arguments: dict | None = None,
) -> None:
    """给服务的下一次与下下次请求排好应答。"""
    payload = arguments if arguments is not None else _read_arguments()
    server.script(
        Reply(
            chunks=[
                *reasoning_chunks("先看一下上下文。", size=4),
                *text_chunks(REPLY_TEXT, size=2),
                delta_chunk(
                    tool_calls=[
                        tool_call_delta(
                            0,
                            call_id="c1",
                            name=tool_name,
                            arguments=json.dumps(payload),
                        )
                    ]
                ),
                delta_chunk(finish_reason="tool_calls"),
                usage_chunk(12, 34),
            ],
            delay=CHUNK_DELAY,
        ),
        Reply(
            chunks=[
                *text_chunks(SUMMARY_TEXT, size=3),
                delta_chunk(finish_reason="stop"),
                usage_chunk(20, 8),
            ],
            delay=CHUNK_DELAY,
        ),
    )


def check(condition: bool, label: str) -> None:
    """记录一条断言结果，失败时直接抛出。"""
    if not condition:
        raise AssertionError(label)
    CHECKS.append(label)


def span_style(text: Text, needle: str) -> str:
    """渲染结果里某一段文字用的样式字符串。

    `render()` 返回的是 Rich `Text`，颜色存在 span 上；按文字找那一段，
    比按位置切更稳——前面几段的宽度会随栏宽变。
    """
    for span in text.spans:
        if text.plain[span.start : span.end] == needle:
            return str(span.style)
    return ""


def rendered_lines(widget: Widget) -> list[str]:
    """把一个组件子树画出来的每一行取成文本，空行丢掉。

    Markdown 把正文铺在一棵子组件树上，父组件自己 render() 出来是空的，
    要连着子树一起读才看得到实际文字。
    """
    return [
        stripped
        for child in widget.walk_children(with_self=True)
        for index in range(child.region.height)
        for stripped in (child.render_line(index).text.strip(),)
        if stripped
    ]


async def wait_idle(app: VSAgentApp, pilot, timeout: float = 8.0) -> None:
    """等待当前生成任务结束。"""
    waited = 0.0
    while waited < timeout:
        screen = app.screen
        if isinstance(screen, ChatScreen) and not screen._busy:
            return
        await pilot.pause(0.1)
        waited += 0.1
    raise AssertionError("等待生成任务结束超时")


async def type_text(pilot, text: str) -> None:
    """逐字符输入文本。"""
    await pilot.press(*list(text))


def latest_toast(app: VSAgentApp) -> str:
    """取最近一条提示的文字。

    断言带上它才分得清两种情形：命令根本没走到（提示是别的内容），
    还是走到了而当着没东西可撤销（提示会写「没有可撤销的消息」）。
    """
    bodies = [str(toast.content) for toast in app.screen.query(".toast-body")]
    return f"「{bodies[-1]}」" if bodies else "（没有提示）"


def state_on_disk() -> SessionManager:
    """把状态文件读成一份新的会话管理器。

    判据不能是"文件里有某个字符串"，而要跟内存里那一份逐个会话对比：
    改完内存要立刻写盘，等下一个保存点的后果是这里读到的还是旧状态。
    """
    manager = SessionManager(state_path=STATE_PATH)
    manager.load_from_toml()
    return manager


def shape_of(manager: SessionManager) -> list[tuple[str, str, int]]:
    """会话的（编号, 标题, 消息条数），内存与磁盘比对这个形状。"""
    return [
        (session.id, session.title, len(session.messages))
        for session in manager.list_sessions()
    ]


def declared_bindings() -> list[tuple[type, str, str]]:
    """列出包里每条按键绑定声明的（类, 按键, 动作）。

    `Binding("ctrl+c", "quit_app", ...)` 这类绑定如果找不到对应的动作方法，
    Textual 不会报错，按下去也没有任何反应，所以要把这个对应关系静态查一遍。
    """
    found: list[tuple[type, str, str]] = []
    for info in pkgutil.walk_packages(vsagent.__path__, "vsagent."):
        module = importlib.import_module(info.name)
        for value in vars(module).values():
            if not isinstance(value, type) or value.__module__ != info.name:
                continue
            if not hasattr(value, "BINDINGS"):
                continue
            for entry in value.BINDINGS:
                # 两种写法都收：Binding 对象，以及 (按键, 动作, 说明) 三元组
                if isinstance(entry, tuple):
                    found.append((value, entry[0], entry[1]))
                else:
                    found.append((value, entry.key, entry.action))
    return found


def action_exists(cls: type, action: str) -> bool:
    """动作名能不能对应上一个方法。

    动作可以带参数（Textual 自己写成 `action_cursor_up(True)`），也可以带命名空间
    （`app.quit`），两种都要剥掉再查方法名。屏幕上是 `app.` 开头的动作由 App 提供。
    """
    name = action.split("(", 1)[0].rsplit(".", 1)[-1]
    return hasattr(cls, f"action_{name}") or hasattr(VSAgentApp, f"action_{name}")


# 只在某个弹窗开着时才生效的按键，不算快捷键表里的一行。
CONTEXTUAL_KEYS = {"up", "down", "escape"}

# 走 SimplePartView 的 Part 类型。其余四种各自有专门的组件（正文、思考折叠块、工具卡片、补丁）。
SIMPLE_PART_TYPES = [
    PartType.FILE,
    PartType.AGENT,
    PartType.STEP_START,
    PartType.STEP_FINISH,
    PartType.PATCH,
    PartType.SUBTASK,
    PartType.RETRY,
    PartType.COMPACTION,
]

# 循环层只产出 TEXT / REASONING / TOOL / STEP_START / STEP_FINISH，剩下的类型靠这里的样本过一遍渲染分支。
PART_SAMPLES: dict[PartType, Part] = {
    PartType.FILE: Part(type=PartType.FILE, file_path="vsagent/app.py", text="1\n2\n3"),
    PartType.AGENT: Part(type=PartType.AGENT, agent_name="Build"),
    PartType.STEP_START: Part(type=PartType.STEP_START, text="start"),
    PartType.STEP_FINISH: Part(type=PartType.STEP_FINISH, text="finish"),
    PartType.PATCH: Part(type=PartType.PATCH, text="vsagent/app.py", patch_added=12, patch_removed=3),
    PartType.SUBTASK: Part(type=PartType.SUBTASK, agent_name="explore", text="找一下入口"),
    PartType.RETRY: Part(type=PartType.RETRY, text="第 2 次"),
    PartType.COMPACTION: Part(type=PartType.COMPACTION, text="省略了 3 条"),
    PartType.ERROR: Part(type=PartType.ERROR, text="请求没有成功：服务暂时不可用"),
}


async def run_coalesce_checks() -> None:
    """流式文本的合并窗口：连着来的更新只重写一次。

    正文与思考块重写一次都不便宜（Markdown 要重解析，思考块是整段 Static 重排），
    所以这里数「重写了几次」而不是量耗时——次数是确定的，耗时在慢机器上会飘。
    """

    class Demo(App):
        def compose(self) -> ComposeResult:
            self.fold = ReasoningPartView(Part(type=PartType.REASONING))
            # 打开旧会话时，思考块是照已有正文新建的，之后不会再有更新送来。
            self.saved = ReasoningPartView(
                Part(type=PartType.REASONING, text="已经存好的思考正文")
            )
            self.text = TextPartView(Part(type=PartType.TEXT))
            yield self.fold
            yield self.saved
            yield self.text

    app = Demo()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        check(
            app.fold._body is None and app.saved._body is None,
            "折叠的思考块只建标题行，不建正文组件",
        )
        await pilot.click(app.saved.query_one(".fold-header"))
        await pilot.pause()
        check(
            app.saved._body is not None
            and "已经存好的思考正文" in str(app.saved._body.render()),
            f"展开之后照已有正文建出思考块正文：{app.saved._body}",
        )
        writes: list[str] = []
        real_write = app.fold.write_text

        def counting(text: str) -> None:
            writes.append(text)
            real_write(text)

        app.fold.write_text = counting  # type: ignore[method-assign]

        part = Part(type=PartType.REASONING, text="折叠时新增的正文。")
        app.fold.sync(part)
        await pilot.pause(0.15)
        app.fold.flush_text()
        check(not writes, "折叠的思考块不重排新增正文")
        await pilot.click(app.fold.query_one(".fold-header"))
        await pilot.pause()
        check(writes == [part.text], "展开时显示最新正文")
        writes.clear()
        # 一口气推 20 段、中间不让出事件循环：合并窗口还没到点，一次都不该写。
        for index in range(20):
            part.text += f"第 {index} 句。"
            app.fold.sync(part)
        check(not writes, f"连着来的更新没有一段一次重写：{len(writes)} 次")

        await pilot.pause(0.3)
        check(len(writes) == 1, f"窗口到点之后只重写一次：{len(writes)} 次")
        check(
            str(app.fold._body.render()) == part.text,
            f"写出去的是最后一份文本：{str(app.fold._body.render())!r}",
        )

        # 一轮结束时不等窗口：`flush_text` 立刻把压在里面的最后一段写出来。
        part.text += "收尾。"
        app.fold.sync(part)
        app.fold.flush_text()
        check(len(writes) == 2, f"收尾那次不等窗口：{len(writes)} 次")
        check(
            str(app.fold._body.render()).endswith("收尾。"),
            f"收尾那段也写出来了：{str(app.fold._body.render())!r}",
        )
        text = Part(type=PartType.TEXT, text="# 标题\n\n第一段\n\n")
        app.text.sync(text)
        await pilot.pause(0.3)
        check(app.text.source == text.text, "增量 Markdown 已显示首段")
        text.text += "第二段 **加粗**\n"
        app.text.sync(text)
        await pilot.pause(0.3)
        check(app.text.source == text.text, "增量 Markdown 保留完整文本")
        text.text += "\n[参考][ref]\n\n[ref]: https://example.org\n"
        app.text.sync(text)
        app.text.finish_text()
        await pilot.pause(0.3)
        check(app.text.source == text.text, "结束时完整渲染最新 Markdown")


async def run_tools_panel_checks() -> None:
    """`/tools` 面板：列出全部工具、逐条开关、改完立刻生效。

    单独开一个应用，`root` 指向 `.probe/` 下的一份副本：面板会写
    `root/.vsagent/tools.toml`，用仓库根那个会把开发机上的真实开关冲掉。
    """
    root = ROOT / ".probe" / "tools_panel"
    shutil.rmtree(root, ignore_errors=True)
    config = root / ".vsagent"
    config.mkdir(parents=True, exist_ok=True)
    tools_file = config / "tools.toml"
    tools_file.write_text("[tools]\nsearch_pdb = false\n", encoding="utf-8")

    app = VSAgentApp(
        root=root,
        state_path=root / "state.toml",
        policy=PermissionPolicy(default_ask=frozenset()),
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        app.execute_command("/tools")
        await pilot.pause()
        screen = app.screen
        check(isinstance(screen, ToolsPanelScreen), f"/tools 打开的是工具面板：{type(screen).__name__}")
        if not isinstance(screen, ToolsPanelScreen):
            return

        view = screen.query_one("#tools-list", ListView)

        def titles() -> list[str]:
            return [str(item.query_one(".tool-row-title").render()) for item in view.children]

        # 面板要列的是**全部**工具：只列开着的那些，关掉之后就再也打不开了。
        check(
            len(titles()) == len(app.tool_catalog()),
            f"面板列出全部工具：画面 {len(titles())}，全部 {len(app.tool_catalog())}",
        )
        check("○ search_pdb" in titles(), f"关掉的工具是空心圆：{titles()[:4]}")
        check("● bash" in titles(), "开着的工具是实心圆")
        check(
            f"{len(app.tool_catalog()) - 1}/{len(app.tool_catalog())} 已启用"
            in str(screen.query_one("#tools-title").render()),
            f"标题栏报开着几个：{str(screen.query_one('#tools-title').render())!r}",
        )
        check("search_pdb" not in app.agent.registry.names(), "开面板之前它就不在注册表里")

        # 光标移到那一行，按空格打开。
        index = [entry.name for entry in screen.entries].index("search_pdb")
        view.index = index
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()
        check(
            "● search_pdb" in str(view.children[index].query_one(".tool-row-title").render()),
            f"空格打开被关掉的工具：{str(view.children[index].query_one('.tool-row-title').render())!r}",
        )
        check("search_pdb" in app.agent.registry.names(), "打开之后工具立刻进了注册表，不用重启")
        check(
            "search_pdb" in {spec["function"]["name"] for spec in app.agent.registry.specs()},
            "打开之后它在请求体的 tools 数组里",
        )
        check(
            "search_pdb = false" not in tools_file.read_text(encoding="utf-8"),
            f"打开之后文件里不再有它：{tools_file.read_text(encoding='utf-8')!r}",
        )

        # 再按一次关回去：写盘、注册表、请求体三处要一起变。
        await pilot.press("space")
        await pilot.pause()
        check(
            "○ search_pdb" in str(view.children[index].query_one(".tool-row-title").render()),
            "再按一次关掉",
        )
        check("search_pdb" not in app.agent.registry.names(), "关掉之后它又不在注册表里了")
        check(
            "search_pdb = false" in tools_file.read_text(encoding="utf-8"),
            f"关掉之后写回文件：{tools_file.read_text(encoding='utf-8')!r}",
        )

        # enter 与空格是同一件事：面板上没写「按空格」以外的键位提示，
        # 但回车是这类列表的默认动作，不该按了没反应。
        await pilot.press("enter")
        await pilot.pause()
        check(
            "search_pdb" in app.agent.registry.names(),
            "回车也能开关，不是只有空格",
        )
        await pilot.press("enter")
        await pilot.pause()

        await pilot.press("escape")
        await pilot.pause()
        check(not isinstance(app.screen, ToolsPanelScreen), "esc 关掉面板，回到原来的界面")

    shutil.rmtree(root, ignore_errors=True)


async def run_rail_checks() -> None:
    """左栏：主界面的任务列表与聊天界面的会话树 / 主题列表。

    单独开一个应用、单独一份状态文件：这一组会造两个会话并点着切，塞进主流程
    会把后面那些「当前会话是哪一条」的断言搅乱。
    """
    path = ROOT / ".probe" / "rail_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    app = build_app(path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.4)
        manager = app.session_manager
        first = manager.current
        first.title = "第一条任务"
        manager.create_session("第二条任务")

        home = app.screen
        home.refresh_tasks()
        await pilot.pause()
        rows = list(home.query_one("#home-recent").query(SessionRow))
        check(
            len(rows) == len(manager.root_sessions()),
            f"主界面一条会话一行：{len(rows)} 行，会话 {len(manager.root_sessions())} 条",
        )
        check(
            sum(1 for row in rows if row.has_class("-current")) == 1,
            "最近任务把当前会话标出来，且只标一条",
        )
        recent = rows
        check(len(recent) == len(manager.root_sessions()), "输入框下面列出最近任务")

        # 标题行右端是「新建任务」入口：清空输入框、把焦点放回去，不建空会话。
        new_task = home.query_one(NewTaskRow)
        check(
            str(new_task.content) == "+ 新建任务",
            f"最近任务那一行是新建任务入口：{str(new_task.content)!r}",
        )
        headers = [str(item.content) for item in home.query(".rail-title")]
        check(
            headers and headers[0] in ("最近任务", "运行中"),
            f"最近任务标题在第一行：{headers}",
        )
        home.input.text = "打了一半的草稿"
        before = len(manager.root_sessions())
        await pilot.click(new_task)
        await pilot.pause()
        check(home.input.text == "", "点新建任务清空输入框")
        check(home.input.has_focus, "点新建任务后焦点回到输入框")
        check(len(manager.root_sessions()) == before, "点新建任务不建空会话")
        check(isinstance(app.screen, HomeScreen), "点新建任务留在主界面")

        target = next(row for row in rows if row.session_id == first.id)
        await pilot.click(target)
        await pilot.pause(0.4)
        check(isinstance(app.screen, ChatScreen), "点最近任务一行进入聊天界面")
        check(
            manager.current_session_id == first.id,
            f"点最近任务一行切到那个会话：现在是 {manager.current_session_id}",
        )

        chat = app.screen
        rail = chat.query_one("#chat-rail")
        pane = chat.query_one("#messages-pane").region
        check(rail.region.width == 30, f"聊天左栏 30 列：{rail.region.width}")
        check(pane.x == rail.region.right + 1, "消息区隔着一条分栏界线紧挨左栏")

        sessions = list(chat.query_one("#chat-sessions").query(SessionRow))
        check(len(sessions) == len(manager.root_sessions()), "聊天左栏列出最近的会话")
        check(len(chat.query(NewTaskRow)) == 0, "聊天左栏没有新建任务行")
        chat_headers = [str(item.content) for item in chat.query(".rail-section")]
        check(
            any(text.startswith("最近任务 ") for text in chat_headers),
            f"聊天左栏第二段叫最近任务：{chat_headers}",
        )
        topics = list(chat.query_one("#chat-topics").query(TopicRow))
        check(topics == [], "还没有主题时主题列表是空的")

        # 一条带主题的消息进来：左栏多一行主题，点它把那一章打开。
        user = Message(role="user")
        user.add_part(Part(type=PartType.TEXT, text="看看 EGFR 的口袋"))
        first.messages.append(user)
        assistant = Message(role="assistant")
        assistant.add_part(Part(type=PartType.TEXT, text="先取 4HJO 的结构。"))
        first.messages.append(assistant)
        chat.rebuild_session()
        await pilot.pause()
        topics = list(chat.query_one("#chat-topics").query(TopicRow))
        check(len(topics) == 1, f"主题列表跟着会话长出主题：{len(topics)} 行")
        views = chat.messages.topics
        check(
            bool(views) and topics[0].key == views[0].key,
            "左栏的主题与消息区算出来的是同一份",
        )
        # 分节标题带条数：栏拖窄之后标题只剩几个字，数字是这一段唯一还读得出来的信息。
        headers = [str(item.content) for item in chat.query(".rail-section")]
        check(
            any(text.startswith("最近任务 ") for text in headers)
            and any(text.startswith("主题 ") for text in headers),
            f"会话与主题的分节标题都带条数：{headers}",
        )
        # 短标题补空格，状态字形一律停在最右边那一列：一列竖着扫下去才看得出哪条还在跑。
        check(
            all(
                cell_len(str(row.render())) == row.content_size.width
                for row in topics
            ),
            "主题行补齐到栏宽："
            f"{[(str(row.render()), row.content_size.width) for row in topics]}",
        )
        check(
            span_style(topics[0].render(), " ✓").lower() == ui_palette.OK.lower(),
            f"主题的完成标记用绿色：{span_style(topics[0].render(), ' ✓')}",
        )
        # 每一步都会刷新左栏，内容没变就不要再建一遍：重建一次等于把滚动位置推回顶部。
        session_rows = list(chat.query_one("#chat-sessions").query(SessionRow))
        chat.refresh_rail()
        await pilot.pause()
        check(
            list(chat.query_one("#chat-sessions").query(SessionRow)) == session_rows,
            "会话没有变化时不重建左栏",
        )
        check(
            chat.query_one("#chat-topics").query(TopicRow).first() is topics[0],
            "主题没有变化时不重建主题列表",
        )
        await pilot.click(topics[0])
        await pilot.pause()
        check(views[0].key in chat.messages._manual_open, "点主题列表把那一章打开")

        # 窄终端里左栏让位：80 列时消息区要能放下正文。
        await pilot.resize_terminal(80, 24)
        await pilot.pause(0.3)
        check(
            chat.query_one("#chat-rail").styles.display == "none",
            "80 列时聊天左栏收起",
        )

    path.unlink(missing_ok=True)


async def run_narrow_checks() -> None:
    """窄终端：两屏的左栏在 92 列处收起，字标与正文不被挤坏。

    阈值两侧各量一次（92 与 91），只测「宽的时候在、窄的时候不在」抓不到把阈值
    写反或写成 80 这类错误。80 列再验一次字标不折行：那是左栏收起的理由。
    """
    path = ROOT / ".probe" / "narrow_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    app = build_app(path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.4)
        manager = app.session_manager
        manager.current.title = "主任务"
        for index in range(4):
            manager.create_session(f"窄屏测试任务 {index}")
        # 一条长标题：两行卡片里第一行也只截断不折行，折行会把列表撑乱。
        manager.create_session("很长的一条任务标题" * 8)

        home = app.screen
        home.refresh_tasks()
        await pilot.pause()

        center = home.query_one("#home-center")
        check(
            center.region.width == 120,
            f"主界面只有一栏，占满整屏：{center.region.width}",
        )

        await pilot.resize_terminal(91, 36)
        await pilot.pause(0.3)
        check(
            center.region.width == 91,
            f"窄屏里中间栏仍占满整屏：{center.region.x}+{center.region.width}",
        )
        rows = list(home.query_one("#home-recent").query(SessionRow))
        check(
            bool(rows) and all(row.region.height == 2 for row in rows),
            "最近任务在窄屏里仍然是两行一条卡片",
        )

        await pilot.resize_terminal(80, 24)
        await pilot.pause(0.3)
        logo = home.query_one("#home-logo")
        check(logo.region.height == 5, f"80 列时字标仍是 5 行、没有折行：{logo.region.height}")
        check(
            home.query_one("#home-help").region.height == 1,
            "80 列时提示行仍占一行",
        )

        await pilot.resize_terminal(120, 40)
        await pilot.pause(0.3)
        check(
            center.region.width == 120,
            f"放大回 120 列仍是满宽：{center.region.width}",
        )

        # 聊天界面同一套阈值。
        first = manager.root_sessions()[0]
        app.open_session(first.id)
        await pilot.pause(0.4)
        chat = app.screen
        rail = chat.query_one("#chat-rail")
        pane = chat.query_one("#messages-pane")
        check(rail.region.width == 30, f"宽屏聊天左栏 30 列：{rail.region.width}")
        check(pane.region.x == rail.region.right + 1, "消息区隔着一条分栏界线紧挨左栏")
        check(
            pane.region.width == app.size.width - 31,
            f"消息区用掉左栏与界线以外的全部宽度：{pane.region.width}",
        )

        chat.set_sidebar(True)
        await pilot.pause(0.3)
        check(
            pane.region.width == app.size.width - 62,
            f"侧栏打开时消息区再让 30 列与两条界线：{pane.region.width}",
        )
        chat.set_sidebar(False)
        await pilot.pause(0.2)

        user = Message(role="user")
        user.add_part(Part(type=PartType.TEXT, text="窄屏里也要有主题"))
        first.messages.append(user)
        chat.rebuild_session()
        await pilot.pause(0.3)
        topic_rows = list(chat.query_one("#chat-topics").query(TopicRow))
        check(
            bool(topic_rows) and all(row.region.height == 1 for row in topic_rows),
            "宽屏里主题列表一行一条",
        )

        await pilot.resize_terminal(91, 36)
        await pilot.pause(0.3)
        check(rail.styles.display == "none", "91 列时聊天左栏收起")
        check(
            chat.query_one("#rail-split").styles.display == "none",
            "聊天左栏收起后它的界线一起收起",
        )
        check(
            pane.region.x == 0 and pane.region.width == 91,
            f"左栏收起后消息区占满整屏：{pane.region.x}+{pane.region.width}",
        )

        await pilot.resize_terminal(92, 36)
        await pilot.pause(0.3)
        check(rail.styles.display != "none", "回到 92 列聊天左栏又出现")

    path.unlink(missing_ok=True)


async def run_status_bar_branch_checks() -> None:
    """在隔离仓库里验证状态栏：有分支时显示，无分支时只显示路径。"""
    base = ROOT / ".probe"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix="status-bar-git-") as raw:
        repo = Path(raw) / "workspace-with-a-long-name" / "nested-project"
        repo.mkdir(parents=True)
        git_env = os.environ.copy()
        git_env["GIT_CONFIG_COUNT"] = "1"
        git_env["GIT_CONFIG_KEY_0"] = "safe.directory"
        git_env["GIT_CONFIG_VALUE_0"] = str(repo)
        subprocess.run(
            ["git", "init"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            env=git_env,
        )
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=VSAgent",
                "-c",
                "user.email=vsa@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "init",
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            env=git_env,
        )
        branch = "vsa-status-branch"
        subprocess.run(
            ["git", "branch", "-M", branch],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            env=git_env,
        )
        nonrepo = Path(raw) / "plainfolder"
        nonrepo.mkdir()
        old_cwd = Path.cwd()
        git_keys = (
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_KEY_0",
            "GIT_CONFIG_VALUE_0",
        )
        old_git_env = {key: os.environ.get(key) for key in git_keys}

        class _BarApp(App):
            def compose(self) -> ComposeResult:
                yield StatusBar()

        try:
            os.environ["GIT_CONFIG_COUNT"] = "1"
            os.environ["GIT_CONFIG_KEY_0"] = "safe.directory"
            os.environ["GIT_CONFIG_VALUE_0"] = str(repo)
            os.chdir(repo)
            for size in ((120, 40), (40, 12)):
                app = _BarApp()
                async with app.run_test(size=size) as pilot:
                    await pilot.pause()
                    bar = app.query_one(StatusBar)
                    for _ in range(40):
                        if bar._branch:
                            break
                        await pilot.pause(0.1)
                    check(
                        bar._branch == branch,
                        f"{size} 下后台补入真实分支：{bar._branch!r}",
                    )
                    shown = str(bar.query_one("#status-left").render())
                    check(
                        shorten_path(bar._cwd) in shown,
                        f"{size} 下状态栏保留长路径：{shown}",
                    )
                    check(
                        branch in shown,
                        f"{size} 下状态栏写入真实分支：{shown}",
                    )
                    check(
                        len(shorten_path(bar._cwd)) == 28,
                        f"{size} 下长路径按 28 字符截断：{shorten_path(bar._cwd)}",
                    )

            os.chdir(nonrepo)
            app = _BarApp()
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                bar = app.query_one(StatusBar)
                for _ in range(40):
                    if bar._branch:
                        break
                    await pilot.pause(0.1)
                shown = str(bar.query_one("#status-left").render())
                check(
                    bar._branch == "-",
                    f"非 Git 目录不伪造分支：{bar._branch!r}",
                )
                check(
                    shown.rstrip().endswith(shorten_path(bar._cwd)),
                    f"非 Git 目录仍显示路径且不把 - 当分支：{shown}",
                )
        finally:
            os.chdir(old_cwd)
            for key, value in old_git_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


async def run_splitter_checks() -> None:
    """聊天界面的两栏宽度：方向键、拖动、夹取区间、写进状态文件、终端缩窄后还原。"""
    path = ROOT / ".probe" / "splitter_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    app = build_app(path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.4)
        manager = app.session_manager

        # 聊天界面：左栏、右栏各一条界线，消息区与输入框一起变窄。
        manager.create_session("分栏测试")
        app.open_session(manager.current.id)
        await pilot.pause(0.4)
        chat = app.screen
        rail = chat.query_one("#chat-rail")
        pane = chat.query_one("#messages-pane")
        editor = chat.query_one(EditorPane)
        check(rail.region.width == 30, f"聊天左栏初始 30 列：{rail.region.width}")
        chat.query_one("#rail-split", Splitter).focus()
        await pilot.press("right")
        await pilot.pause()
        check(rail.region.width == 31, f"右键把聊天左栏加到 31 列：{rail.region.width}")
        check(
            pane.region.width == editor.region.width,
            f"左栏加宽后消息区与输入框仍同宽：{pane.region.width} / {editor.region.width}",
        )

        for _ in range(30):
            await pilot.press("left")
        await pilot.pause()
        check(rail.region.width == RAIL_MIN, f"聊天左栏最窄夹到 {RAIL_MIN} 列：{rail.region.width}")

        chat.set_sidebar(True)
        await pilot.pause(0.2)
        panel = chat.query_one(SidePanel)
        check(panel.region.width == 30, f"右栏初始 30 列：{panel.region.width}")
        # 界线在右栏左边：按左键把界线往左推，右栏变宽。
        chat.query_one("#side-split", Splitter).focus()
        await pilot.press("left")
        await pilot.pause()
        check(panel.region.width == 31, f"左键把右栏加到 31 列：{panel.region.width}")
        check(
            pane.region.width == editor.region.width,
            "右栏加宽后消息区与输入框仍同宽",
        )
        state = tomllib.loads(path.read_text(encoding="utf-8"))
        check(
            state["rail_width"] == RAIL_MIN and state["side_width"] == 31,
            f"两条界线各自的宽度都落了盘：{state['rail_width']} / {state['side_width']}",
        )

        # 终端临时变窄：画面上收一档，状态文件里那份不动；宽回来之后还原。
        await pilot.resize_terminal(90, 36)
        await pilot.pause(0.3)
        check(rail.styles.display == "none", "90 列时聊天左栏收起")
        check(
            tomllib.loads(path.read_text(encoding="utf-8"))["side_width"] == 31,
            "终端变窄不改状态文件里的宽度",
        )
        await pilot.resize_terminal(120, 40)
        await pilot.pause(0.3)
        check(
            rail.region.width == RAIL_MIN and panel.region.width == 31,
            f"宽回来之后两栏恢复用户设定：{rail.region.width} / {panel.region.width}",
        )

        chat.set_sidebar(False)
        await pilot.pause(0.2)
        check(
            chat.query_one("#side-split").styles.display == "none",
            "右栏收起后它的界线一起收起",
        )

    # 下次启动按同一份状态文件摆回来。
    reloaded = SessionManager(path)
    check(reloaded.load_from_toml(), "重新读回状态文件")
    check(
        (reloaded.rail_width, reloaded.side_width) == (RAIL_MIN, 31),
        f"重启后两栏宽度是上次拖出来的那一份："
        f"{reloaded.rail_width} / {reloaded.side_width}",
    )

    path.unlink(missing_ok=True)


async def run_home_action_checks(server: FakeModelServer) -> None:
    """输入框底部一行：Agent 与模型状态、发送；键入 @ 的补全；顶栏入口与点空白处关弹窗。"""
    path = ROOT / ".probe" / "home_action_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    script_reply(server)
    app = build_app(path)
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause(0.4)
        home = app.screen
        actions = home.query_one("#home-actions")
        status = home.query_one("#home-status")
        send = home.query_one("#home-send-hint")
        labels = [str(item.content) for item in actions.query(HomeAction)]
        check(
            labels == ["Enter 发送"],
            f"输入框底部只剩发送这一格：{labels}",
        )
        check(
            "Build" in str(status.content)
            and app.current_model_label in str(status.content),
            f"左端显示当前 Agent 与模型：{str(status.content)!r}",
        )
        box = home.query_one("#home-box")
        check(
            actions.region.y > home.input.region.y
            and actions.region.bottom < box.region.bottom,
            f"底部这一行在输入框内部的最下面：{actions.region}，输入框 {box.region}",
        )
        check(
            send.region.right == home.query_one("#home-box-main").content_region.right,
            f"发送提示贴在输入框右端：{send.region.right}",
        )

        # 切 Agent 之后底部状态跟着更新。
        await pilot.press("tab")
        await pilot.pause()
        check(
            "Plan" in str(status.content),
            f"切 Agent 后底部状态跟着更新：{str(status.content)!r}",
        )

        # 键入 @ 触发文件补全：入口从底部行收回了，手打 @ 照样能引用文件。
        home.input.text = "@"
        await pilot.pause()
        check(home.file_popup.is_open, "键入 @ 打开文件补全弹窗")
        candidates = home.file_popup.visible_items
        check(bool(candidates), f"文件补全给出候选：{candidates}")
        check(
            candidates == search_files(ROOT, ""),
            "候选与 search_files 是同一份",
        )

        # 上下键挪高亮，回车采纳。
        first_index = home.file_popup.index
        await pilot.press("down")
        await pilot.pause()
        check(
            home.file_popup.index == (first_index + 1) % len(candidates),
            f"down 把高亮往后挪一格：{first_index} -> {home.file_popup.index}",
        )
        await pilot.press("up")
        await pilot.pause()
        check(home.file_popup.index == first_index, "up 把高亮挪回原来那一格")
        await pilot.press("enter")
        await pilot.pause()
        check(not home.file_popup.is_open, "回车采纳之后文件补全收起")
        check(
            home.input.text == f"@{candidates[first_index]} ",
            f"采纳之后填的是 @路径 加一个空格：{home.input.text!r}",
        )
        check(isinstance(app.screen, HomeScreen), "采纳文件不提交任务")

        # esc 收起候选，输入内容留着。
        home.input.text = "@"
        await pilot.pause()
        check(home.file_popup.is_open, "再输入 @ 候选又打开")
        await pilot.press("escape")
        await pilot.pause()
        check(not home.file_popup.is_open, "esc 收起文件补全")
        check(home.input.text == "@", f"收起候选不动输入内容：{home.input.text!r}")

        # 模型与工具的入口仍在顶栏；打开之后点空白处关闭。
        home.input.text = "草稿"
        model_link = next(link for link in home.query(TopLink) if link.command == "model")
        await pilot.click(model_link)
        await pilot.pause()
        check(isinstance(app.screen, ConnectionFormScreen), "顶栏模型入口打开接口表单")
        await pilot.click(offset=(1, 1))
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "点空白处关掉表单回到主界面")
        check(home.input.text == "草稿", f"开面板不动输入框里的草稿：{home.input.text!r}")

        tools_link = next(link for link in home.query(TopLink) if link.command == "tools")
        await pilot.click(tools_link)
        await pilot.pause()
        check(isinstance(app.screen, ToolsPanelScreen), "顶栏工具入口打开工具面板")
        await pilot.click(offset=(1, 1))
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "点空白处关掉面板回到主界面")

        # 发送：与回车同一条路，建任务并进入聊天界面。
        home.input.text = "从发送提示进来"
        await pilot.pause()
        await pilot.click(home.query_one("#home-send-hint"))
        await pilot.pause(0.5)
        check(isinstance(app.screen, ChatScreen), "点发送进入聊天界面")
        check(
            app.session_manager.current.messages[0].parts[0].text == "从发送提示进来",
            "发送的是输入框里那段文字",
        )
        await wait_idle(app, pilot)

    path.unlink(missing_ok=True)


async def run_home_recent_checks() -> None:
    """最近任务：主题数、产物数、时间与最近一次结果。"""
    path = ROOT / ".probe" / "home_recent_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    app = build_app(path)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.4)
        manager = app.session_manager
        home = app.screen

        done = manager.current
        done.title = "靶点与口袋核对"
        done.status = "done"
        sealed = Event(
            id="evt_1",
            title="取结构",
            summary="4HJO 的 ATP 口袋在 A 链",
            cut_message=1,
        )
        sealed.steps.append(
            Step(
                seq=1,
                tools=["dock"],
                artifacts=["docking#1", "docking#2"],
                result="成功：2 个位姿",
            )
        )
        done.events.append(sealed)

        failed = manager.create_session("失败的一条")
        failed.status = "failed"
        failed.status_note = "状态说明不该盖过失败原因"
        broken = Event(id="evt_2", title="取结构", cut_message=1, exit_reason="error")
        broken.steps.append(
            Step(seq=1, tools=["fetch_structure"], issues=["结构下载失败"])
        )
        failed.events.append(broken)

        empty = manager.create_session("还没有跑过的")

        running = manager.create_session("正在跑的")
        running.status = "running"
        running.status_note = "正在准备受体"

        home.refresh_tasks()
        await pilot.pause(0.3)
        rows = {
            row.session_id: row
            for row in home.query_one("#home-recent").query(SessionRow)
        }
        check(len(rows) == 4, f"最近任务列出四条：{len(rows)}")
        # 完成是低饱和绿；失败、运行中、空闲各自保持原来的颜色。
        check(
            span_style(rows[done.id].render(), "完成").lower() == ui_palette.OK.lower(),
            f"完成态用绿色：{span_style(rows[done.id].render(), '完成')}",
        )
        check(
            span_style(rows[failed.id].render(), "失败").lower() == ui_palette.ERROR.lower(),
            f"失败仍是红色：{span_style(rows[failed.id].render(), '失败')}",
        )
        check(
            span_style(rows[running.id].render(), "运行中").lower() == ui_palette.ACCENT.lower(),
            f"运行中仍是蓝色：{span_style(rows[running.id].render(), '运行中')}",
        )
        check(
            span_style(rows[empty.id].render(), "空闲").lower() == ui_palette.TEXT_3.lower(),
            f"空闲仍是灰色：{span_style(rows[empty.id].render(), '空闲')}",
        )

        text = str(rows[done.id].render())
        lines = text.split("\n")
        check(len(lines) == 2, f"最近任务改成两行卡片：{text!r}")
        check("1 主题 · 2 产物" in lines[1], f"第二行写出主题数与产物数：{lines[1]!r}")
        check("4HJO" in lines[1], f"最近结果取最后一条主题的结论：{lines[1]!r}")
        head = lines[0].split("  ")[0]
        check(
            head.startswith("靶点") and cell_len(head) >= 8,
            f"标题保留开头，没有被结果挤成空串：{head!r}",
        )
        check(
            all(cell_len(line) <= rows[done.id].content_size.width for line in lines),
            f"两行都不超出内容宽度："
            f"{[cell_len(line) for line in lines]} / {rows[done.id].content_size.width}",
        )

        text = str(rows[failed.id].render())
        check("1 主题 · 0 产物" in text, f"失败的一次同样数产物：{text!r}")
        check("结构下载失败" in text, f"没有结论时取失败原因：{text!r}")
        check(
            "状态说明不该盖过失败原因" not in text,
            f"失败原因排在状态说明前面：{text!r}",
        )

        text = str(rows[empty.id].render())
        check("0 主题 · 0 产物" in text, f"没跑过的任务写 0：{text!r}")
        check(
            home._recent_meta(empty).count("·") == 2,
            f"没有结果时只有主题、产物、时间两处分隔：{home._recent_meta(empty)!r}",
        )

        text = str(rows[running.id].render())
        check("0 主题 · 0 产物" in text, f"正在跑的任务也写计数：{text!r}")
        check("正在准备受体" in text, f"没有结论与失败原因时取状态说明：{text!r}")

        # 窄栏宽：两行各自按可用宽度截断，标题与计数都还在。
        narrow = SessionRow(
            done, width=40, meta=home._recent_meta(done), two_line=True
        )
        narrow_lines = str(narrow.render()).split("\n")
        check(len(narrow_lines) == 2, f"窄栏宽仍是两行：{narrow_lines!r}")
        check(
            all(cell_len(line) <= 40 for line in narrow_lines),
            f"窄栏宽下两行都不溢出：{[cell_len(line) for line in narrow_lines]}",
        )
        check("…" in narrow_lines[1], f"宽度不够时第二行截断：{narrow_lines[1]!r}")
        check(
            narrow_lines[0].startswith("靶点"),
            f"第一行仍是标题，没有被第二行挤掉：{narrow_lines[0]!r}",
        )

    path.unlink(missing_ok=True)


async def run_home_quick_checks() -> None:
    """快捷入口：三个模板填进输入框，不提交；矮终端里整行收起。"""
    path = ROOT / ".probe" / "home_quick_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    app = build_app(path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.4)
        home = app.screen
        quick = home.query_one("#home-quick")
        check(quick.styles.display == "block", "40 行终端里快捷入口在")
        chips = list(quick.query(QuickTask))
        check(
            [str(chip.content) for chip in chips] == ["研究", "结构", "知识"],
            f"三个模板按顺序排列：{[str(chip.content) for chip in chips]}",
        )
        check(
            quick.region.y > home.query_one("#home-box").region.bottom,
            "快捷入口在输入框下方",
        )
        check(
            quick.region.y < home.query_one("#home-recent").region.y,
            "快捷入口在最近任务上方",
        )

        # 点一个模板：文字填进输入框，光标放到末尾，任务不提交。
        template = QUICK_TEMPLATES["structure"][1]
        await pilot.click(home.query_one("#quick-structure"))
        await pilot.pause()
        check(home.input.text == template, f"点结构填入对应模板：{home.input.text!r}")
        check(isinstance(app.screen, HomeScreen), "点模板不跳界面")
        check(home.input.has_focus, "填完焦点回到输入框")
        check(
            home.input.cursor_location == (0, len(template)),
            f"光标停在模板末尾：{home.input.cursor_location}",
        )

        # 再点另一个：整段换成新模板，与前一段不拼接。
        await pilot.click(home.query_one("#quick-research"))
        await pilot.pause()
        check(
            home.input.text == QUICK_TEMPLATES["research"][1],
            f"再点研究换成另一段模板：{home.input.text!r}",
        )

        # 24 行终端里这一行收起，字标与提示行才放得下。
        await pilot.resize_terminal(80, 24)
        await pilot.pause(0.3)
        check(quick.styles.display == "none", "24 行终端里快捷入口收起")
        check(
            home.query_one("#home-help").region.height == 1,
            "收起后提示行仍占一行",
        )
        await pilot.resize_terminal(120, 40)
        await pilot.pause(0.3)
        check(quick.styles.display == "block", "放大回 40 行快捷入口回来")

    path.unlink(missing_ok=True)


async def run_home_top_bar_checks() -> None:
    """顶栏：应用名、四格入口、位置，以及入口走的是命令那条路。"""
    path = ROOT / ".probe" / "home_top_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    app = build_app(path)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.4)
        home = app.screen
        bar = home.query_one(TopBar)
        check(bar.region.y == 0 and bar.region.height == 1, f"顶栏贴在最上面一行：{bar.region}")
        check(
            home.query_one("#home-body").region.y == bar.region.bottom,
            "顶栏下面紧接着正文",
        )
        brand = home.query_one(".top-brand")
        check(str(brand.content) == "VSAgent", f"顶栏左边是应用名：{str(brand.content)!r}")
        links = list(bar.query(TopLink))
        check(
            [str(item.content) for item in links] == ["模型", "工具", "主题", "帮助"],
            f"右侧四格按顺序排列：{[str(item.content) for item in links]}",
        )
        check(
            brand.region.right <= links[0].region.x,
            f"四格排在应用名右边：{brand.region.right} / {links[0].region.x}",
        )
        check(
            links[-1].region.right == bar.region.right,
            f"最后一格贴右边缘：{links[-1].region.right} / {bar.region.right}",
        )

        # 入口走的是斜杠命令那条路：帮助与工具各开一次面板，esc 回来。
        await pilot.click(next(item for item in links if item.command == "help"))
        await pilot.pause()
        check(isinstance(app.screen, HelpScreen), "点帮助打开帮助界面")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "esc 从帮助回到主界面")

        await pilot.click(next(item for item in links if item.command == "tools"))
        await pilot.pause()
        check(isinstance(app.screen, ToolsPanelScreen), "点工具打开工具面板")
        await pilot.press("escape")
        await pilot.pause()

        # 顶栏只在主界面；聊天界面顶部直接是消息区。
        app.open_session(app.session_manager.current.id)
        await pilot.pause(0.4)
        check(len(app.screen.query(TopBar)) == 0, "聊天界面没有顶栏")

    path.unlink(missing_ok=True)


async def run_modal_click_checks() -> None:
    """弹窗点空白处关闭：只读弹窗、表单、权限询问与确认框的返回值，键盘 esc 仍可用。"""
    path = ROOT / ".probe" / "modal_click_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    app = build_app(path)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.4)

        # 只读弹窗：点内部不关，点遮罩关闭。
        app.push_screen(MessageScreen("只读弹窗", ["第一行", "第二行"]))
        await pilot.pause()
        body = app.screen.query_one(".modal-body")
        region = body.region
        await pilot.click(offset=(region.x + 2, region.y + 2))
        await pilot.pause()
        check(isinstance(app.screen, MessageScreen), "点弹窗内部不关闭")
        await pilot.click(offset=(1, 1))
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "点遮罩关闭只读弹窗")

        # 键盘 esc 仍然是关闭弹窗的一条路。
        app.push_screen(MessageScreen("只读弹窗二", ["内容"]))
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "esc 仍能关闭弹窗")

        # 接口表单：点遮罩返回空值，不把半成品写进配置。
        app.push_screen(ConnectionFormScreen(), lambda value: None)
        await pilot.pause()
        check(isinstance(app.screen, ConnectionFormScreen), "接口表单已经打开")
        await pilot.click(offset=(1, 1))
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "点遮罩关闭接口表单")

        # 权限询问：点遮罩必须等价于拒绝，不能误放行工具调用。
        answers = []
        app.push_screen(
            PermissionDialog("bash", "echo hi", "Build", ""), answers.append
        )
        await pilot.pause()
        await pilot.click(offset=(1, 1))
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "点遮罩关闭权限询问")
        check(
            len(answers) == 1
            and answers[0].verdict == Verdict.DENY
            and not answers[0].remember,
            f"点遮罩等价于拒绝，不放行工具：{answers}",
        )

        # 确认框：点遮罩等价于取消，不会当成确认。
        confirmed = []
        app.push_screen(ConfirmDialog("要删除吗？"), confirmed.append)
        await pilot.pause()
        await pilot.click(offset=(1, 1))
        await pilot.pause()
        check(
            confirmed == [False],
            f"确认框点遮罩等价于取消：{confirmed}",
        )

    path.unlink(missing_ok=True)


async def run_forward_guard_checks() -> None:
    """组件摘掉之后的一帧内按下鼠标：命中旧地图时不能崩。

    Textual 的摘除是异步的，真正把 `parent` 置空与合成器地图重排不在同一帧。
    消息区在流式输出时不停补挂和裁剪，这一帧里按下鼠标，旧地图给出的组件已经
    不在树上；`ForwardGuard` 要拦住这种事件，正常按下仍照常处理。
    """

    class Guarded(ForwardGuard, Screen):
        def compose(self) -> ComposeResult:
            yield Static("一行正文", id="guard-target")

    class Demo(App):
        def on_mount(self) -> None:
            self.push_screen(Guarded())

    app = Demo()
    async with app.run_test(size=(40, 12)) as pilot:
        for _ in range(40):
            if isinstance(app.screen, Guarded):
                break
            await pilot.pause(0.05)
        screen = app.screen
        target = screen.query_one("#guard-target", Static)
        region = target.region

        def press() -> events.MouseDown:
            return events.MouseDown(
                target,
                region.x + 1,
                region.y,
                0,
                0,
                1,
                False,
                False,
                False,
                screen_x=region.x + 1,
                screen_y=region.y,
            )

        screen._forward_event(press())
        check(screen._select_state is not None, "普通按下照常开始选区")
        screen.clear_selection()

        await target.remove()
        check(target.parent is None, "摘掉之后组件已经不在父节点上")
        check(
            target in screen._compositor.visible_widgets,
            "摘掉之后合成器地图还留着旧命中",
        )
        try:
            screen._forward_event(press())
        except AttributeError as error:
            check(False, f"旧命中上的按下不该抛错：{error}")
        else:
            check(True, "旧命中上的按下被跳过")

        await pilot.pause()
        check(
            target not in screen._compositor.visible_widgets,
            "重排之后旧命中从地图上消失",
        )
        screen._forward_event(press())
        check(True, "重排之后的按下照常走完")


async def run_chat_rail_checks() -> None:
    """聊天左栏：只列最近八条会话，每条两行卡片，会话区与主题区之间不再有分隔条。"""
    path = ROOT / ".probe" / "chat_rail_state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    app = build_app(path)
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause(0.4)
        manager = app.session_manager
        for index in range(12):
            manager.create_session(f"会话 {index + 1}")
        app.open_session(manager.current.id)
        await pilot.pause(0.4)
        chat = app.screen
        sessions = chat.query_one("#chat-sessions")
        topics = chat.query_one("#chat-topics")
        rows = list(sessions.query(SessionRow))
        check(len(rows) == 8, f"聊天左栏只列最近八条会话：{len(rows)}")
        check(
            all(row.region.height == 2 for row in rows),
            f"每条会话是两行卡片：{[row.region.height for row in rows]}",
        )
        check(
            not chat.query("#rail-vsplit"),
            "会话区与主题区之间不再有横向分隔条",
        )
        check(
            sessions.region.height == 12,
            f"会话区固定十二条高：{sessions.region.height}",
        )
        check(
            topics.region.height
            == chat.query_one("#chat-rail").content_size.height - sessions.region.height,
            f"主题区拿走剩下的高度：{topics.region.height}",
        )

    path.unlink(missing_ok=True)


def run_input_decode_checks() -> None:
    """输入解码：坏字节按替换字符处理，输入线程不退出。

    Textual 8.x 的终端驱动按严格 UTF-8 解码 stdin（上游 issue #6456）。终端送来
    GBK 字节或管道里的二进制时，增量解码抛出 UnicodeDecodeError，输入线程随之退出，
    键盘与鼠标一起失灵。启动前换上的解码器要真的接管这三个驱动模块。
    """
    from vsagent.__main__ import tolerate_invalid_input

    tolerate_invalid_input()
    modules = [web_driver]
    if sys.platform != "win32":
        from textual.drivers import linux_driver, linux_inline_driver

        modules += [linux_driver, linux_inline_driver]
    for module in modules:
        decode = module.getincrementaldecoder("utf-8")().decode
        check(
            decode(b"ab\x8fcd") == "ab\ufffdcd",
            f"{module.__name__} 的坏字节按替换字符解码",
        )
        check(
            decode(b"ab\xe4", final=True) == "ab\ufffd",
            f"{module.__name__} 的截断字节按替换字符解码",
        )


async def run() -> None:
    run_input_decode_checks()
    await run_async_persistence_checks()
    server = FakeModelServer()
    server.start()
    # 接口参数写进与状态文件同目录的 connection.toml：所有测试应用的 state_path
    # 都在 `.probe/` 下，因此这一份对它们同时生效。
    save_connection(
        connection_path_for(STATE_PATH),
        Connection(server.base_url, "secret", "smoke-model", context_window=1_000_000),
    )
    try:
        await run_tool_card_checks()
        await run_topic_card_checks()
        run_topic_state_checks()
        await run_artifact_row_checks()
        await run_topic_scroll_checks()
        await run_live_step_checks()
        run_viewer_address_checks()
        await run_coalesce_checks()
        await run_tools_panel_checks()
        await run_rail_checks()
        await run_narrow_checks()
        await run_status_bar_branch_checks()
        await run_splitter_checks()
        await run_chat_rail_checks()
        await run_modal_click_checks()
        await run_forward_guard_checks()
        await run_home_recent_checks()
        await run_home_quick_checks()
        await run_home_top_bar_checks()
        await run_home_action_checks(server)
        await run_interface_checks(server)
    finally:
        server.stop()
        for path in READ_FILES:
            path.unlink(missing_ok=True)


async def run_async_persistence_checks() -> None:
    """后台保存：部分自动保存、完整收尾保存，以及异步旧快照不能覆盖新同步保存。"""
    path = ROOT / ".probe" / "async-persistence" / "state.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    manager = SessionManager(path)
    first = manager.create_session("first")
    second = manager.create_session("second")
    first.task_dependencies = ["prepare_inputs"]
    manager.current_session_id = first.id
    manager.save_to_toml()

    manager.rename_session(first.id, "first autosaved")
    manager.rename_session(second.id, "second still dirty")
    await manager.save_to_toml_async({first.id})
    partial = SessionManager(path)
    check(partial.load_from_toml(), "部分后台保存之后状态文件可读")
    check(partial.get_session(first.id).title == "first autosaved", "部分后台保存写入指定会话")
    check(partial.get_session(second.id).title == "second", "部分后台保存不误写其它脏会话")

    await manager.save_to_toml_async()
    complete = SessionManager(path)
    check(complete.load_from_toml(), "完整后台保存之后状态文件可读")
    check(complete.get_session(second.id).title == "second still dirty", "完整后台保存收齐其余脏会话")

    # Hold the save process after it has captured its snapshot. A newer synchronous save must
    # wait for the process, then win on disk; the older coroutine must not roll back _written.
    started = path.parent / "worker-started"
    release = path.parent / "worker-release"
    started.unlink(missing_ok=True)
    release.unlink(missing_ok=True)
    original = manager._write_snapshot

    def delayed(snapshot):
        started.write_text("1", encoding="utf-8")
        deadline = time.monotonic() + 5
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        return original(snapshot)

    manager._write_snapshot = delayed
    try:
        manager.rename_session(first.id, "older async snapshot")
        pending = asyncio.create_task(manager.save_to_toml_async())
        deadline = time.monotonic() + 3
        while not started.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        check(started.exists(), "后台保存在独立进程中开始执行")
        manager.rename_session(first.id, "newer sync snapshot")
        release.write_text("1", encoding="utf-8")
        manager.save_to_toml()
        await pending
    finally:
        manager._write_snapshot = original
        started.unlink(missing_ok=True)
        release.unlink(missing_ok=True)

    final = SessionManager(path)
    check(final.load_from_toml(), "并发保存之后状态文件仍可读")
    check(final.get_session(first.id).title == "newer sync snapshot", "旧后台快照不会覆盖更新的同步保存")
    check(
        final.get_session(first.id).task_dependencies == ["prepare_inputs"],
        "结构化派发的前置任务关系随会话持久化",
    )
    path.unlink(missing_ok=True)


async def run_tool_card_checks() -> None:
    """工具卡：两级折叠、状态字形、执行计时。

    这几条不依赖会话，单独开一个只放一张卡片的小应用，断言不用绕开别的组件。
    """
    long_output = "\n".join(f"line {i:02d}" for i in range(40))

    def make_part(status: ToolStatus, age: float = 0.0) -> Part:
        return Part(
            type=PartType.TOOL,
            tool_name="bash",
            tool_status=status,
            tool_input={"command": "echo hi"},
            tool_output=long_output,
            timestamp=time.time() - age,
        )

    class Demo(App):
        def compose(self) -> ComposeResult:
            self.card = ToolCard(make_part(ToolStatus.COMPLETED))
            self.card.sync(make_part(ToolStatus.COMPLETED))
            yield self.card

    app = Demo()
    async with app.run_test(size=(90, 30)) as pilot:
        await pilot.pause(0.2)
        card = app.card
        header_rich = card._header_text()
        header = str(card.query_one(".tool-header").render())
        check(isinstance(header_rich, Text) and bool(header_rich.spans), "工具标题使用分段富文本样式")
        check("✓ bash" in header, f"卡片头上有状态字形与工具名：{header}")
        check("$" not in header, f"卡片头不再按工具类别挑图标：{header}")
        check("完成" not in header, f"状态只用字形表达，不另写一遍中文：{header}")
        check(
            card.styles.border_left[0] in ("", "none"),
            f"卡片不画左侧竖线：{card.styles.border_left}",
        )

        # 默认收起：卡上只剩一行标题，明细组件也留到展开时再建。一轮跑十几步，
        # 每张卡都摊开的话消息区全被工具正文占满。
        check(
            not card._details_built
            and not card.query(".tool-params")
            and not card.query(".tool-output")
            and not card.query(".tool-tail")
            and not card.query(".tool-more")
            and not card.query(".tool-files"),
            "默认收起时只建标题行，不建明细组件",
        )
        check(header.startswith("▸"), f"收起时标题行是合上的箭头：{header}")

        # Collapsed updates must not build the body, but opening must show
        # the newest Part rather than the original historical snapshot.
        latest = make_part(ToolStatus.COMPLETED)
        latest.tool_output = "temporary output"
        card.sync(latest)
        check(not card._details_built, "折叠状态更新不建明细组件")
        card.set_output_visible(True)
        output = card.query_one(".tool-output")
        tail = card.query_one(".tool-tail")
        more = card.query_one(".tool-more")
        check(str(output.render()) == "temporary output", "展开时建出明细并渲染最新输出")
        card.set_output_visible(False)
        card.sync(make_part(ToolStatus.COMPLETED))
        await pilot.pause()

        # 点标题行展开：开头三行、末尾三行、中间折成一行。
        await pilot.click(card.query_one(".tool-header"))
        await pilot.pause()
        check(
            str(output.render()).splitlines() == ["line 00", "line 01", "line 02"],
            f"展开之后只留开头三行：{str(output.render()).splitlines()[:4]}",
        )
        check(
            str(tail.render()).splitlines() == ["line 37", "line 38", "line 39"],
            f"展开之后末尾三行还在：{str(tail.render()).splitlines()}",
        )
        check("省略 34 行" in str(more.render()), f"省略行写明折了多少行：{more.render()}")

        # 点省略行展开中间那一段：省略行留在原地（不然展开几百行之后「收起」
        # 就滚出屏幕了），中间那一段接在它后面。
        await pilot.click(more)
        await pilot.pause()
        check("收起" in str(more.render()), f"展开之后省略行变成「收起」：{more.render()}")
        check(
            len(str(tail.render()).splitlines()) == 37,
            f"展开之后中间那段接在省略行后面：{len(str(tail.render()).splitlines())} 行",
        )
        check(
            str(output.render()).splitlines() == ["line 00", "line 01", "line 02"],
            "展开不挪动省略行，开头三行仍在它上面",
        )

        # 点正文不该有任何动作：用户点一下常常只是想读或选中。
        await pilot.click(output)
        await pilot.pause()
        check("收起" in str(more.render()), "点正文不会把展开的输出去掉")
        check(str(output.styles.display) == "block", "点正文不会把输出收起来")

        await pilot.click(more)
        await pilot.pause()
        check("省略 34 行" in str(more.render()), "再点一次折回去")

        # 标题行才是整段输出的开关。
        await pilot.click(card.query_one(".tool-header"))
        await pilot.pause()
        check(str(output.styles.display) == "none", "点标题行收起整段输出")
        check(str(more.styles.display) == "none", "收起时省略行也一起收起")
        check(str(tail.styles.display) == "none", "收起时末尾三行也一起收起")
        await pilot.click(card.query_one(".tool-header"))
        await pilot.pause()
        check(str(output.styles.display) == "block", "再点标题行展开整段输出")

        # 展开之后参数全列出来：标题行只装得下第一个键，盒子与力场都在这里。
        detailed = Part(
            type=PartType.TOOL,
            tool_name="dock",
            tool_status=ToolStatus.COMPLETED,
            tool_input={"receptor": "receptor#1", "box": [20, 20, 20], "scoring": "vina"},
            tool_output="最佳 -7.2",
            tool_meta={"handle": "docking#2"},
            timestamp=time.time(),
        )
        card.sync(detailed)
        await pilot.pause()
        params = card.query_one(".tool-params")
        files = card.query_one(".tool-files")
        params_rich = card._params_text()
        params_text = str(params.render())
        check(isinstance(params_rich, Text) and bool(params_rich.spans), "参数键和值使用分层富文本样式")
        check(str(params.styles.display) == "block", "展开之后参数段占位置")
        check(
            "receptor: receptor#1" in params_text and "scoring: vina" in params_text,
            f"参数全列出来：{params_text}",
        )
        check("box: [20, 20, 20]" in params_text, f"非字符串按 JSON 写：{params_text}")
        check(params_text.startswith("参数"), f"参数段带标题：{params_text.splitlines()[:1]}")
        files_rich = card._files_text()
        files_render = files.render()
        check(str(files_render) == "产物 docking#2", f"产物从 tool_meta 取：{files_render}")
        check(isinstance(files_rich, Text) and bool(files_rich.spans), "产物引用使用强调色富文本")

        # 失败那一刻卡片自己展开：标题行变红只说明出事了，错误原文才可用。
        card.set_output_visible(False)
        card.sync(
            Part(
                type=PartType.TOOL,
                tool_name="dock",
                tool_status=ToolStatus.RUNNING,
                tool_output="",
                timestamp=time.time(),
            )
        )
        await pilot.pause()
        check(not card._show_output, "执行中仍然收起")
        card.sync(
            Part(
                type=PartType.TOOL,
                tool_name="dock",
                tool_status=ToolStatus.FAILED,
                tool_output="受体坐标缺失",
                timestamp=time.time(),
            )
        )
        await pilot.pause()
        check(card._show_output, "失败时卡片自己展开")
        check(
            str(card.query_one(".tool-output").render()) == "受体坐标缺失",
            "错误原文就在展开的输出里",
        )

        # 执行计时：看到「●」才开始计时，完成后停在最终值。
        card.sync(make_part(ToolStatus.RUNNING, age=5))
        header = str(card.query_one(".tool-header").render())
        check(
            re.search(r"● bash \d+(\.\d+)?s", header) is not None,
            f"执行中的卡片带耗时：{header}",
        )
        card.sync(make_part(ToolStatus.COMPLETED, age=5))
        header = str(card.query_one(".tool-header").render())
        check(
            re.search(r"✓ bash \d+(\.\d+)?s", header) is not None,
            f"完成之后耗时停在最终值：{header}",
        )

        # 旧会话里建出来的完成态卡片：时间戳是几天前，不能算出一个几天的耗时。
        old = ToolCard(make_part(ToolStatus.COMPLETED, age=86400))
        old.sync(make_part(ToolStatus.COMPLETED, age=86400))
        header = str(old._header.render())
        check(
            re.search(r"\d+(\.\d+)?s", header) is None,
            f"没亲眼看到执行中的卡片不显示耗时：{header}",
        )


async def run_topic_card_checks() -> None:
    """主题卡：三层的位置、默认展开状态、收起之后的位置与恢复。

    单独开一个小应用，不经过模型服务：这里验的是「位置」与「可见性」，
    与一轮怎么跑无关。
    """
    from vsagent.core.agent.state.event_log import record_step, seal_topic
    from vsagent.core.models import Session
    from vsagent.widgets.topic_card import StepRow, TopicHeader

    session = Session(id="ses_topic_ui", title="主题卡")
    user = session.add_message(Message(role="user"))
    user.add_part(Part(type=PartType.TEXT, text="准备受体"))
    assistant = session.add_message(Message(role="assistant"))
    assistant.add_part(Part(type=PartType.STEP_START, text="1 · fake"))
    first_call = Part(
        type=PartType.TOOL,
        tool_name="bash",
        tool_status=ToolStatus.COMPLETED,
        tool_input={"command": "ls"},
        tool_output="a.pdb",
    )
    assistant.add_part(first_call)
    second_call = Part(
        type=PartType.TOOL,
        tool_name="bash",
        tool_status=ToolStatus.COMPLETED,
        tool_input={"command": "wc -l a.pdb"},
        tool_output="42",
    )
    assistant.add_part(second_call)
    # 第一个主题切在同一条助手消息的中间：第二个主题的头必须落在那一格上。
    seal_topic(session, cut=(1, 2))
    user2 = session.add_message(Message(role="user"))
    user2.add_part(Part(type=PartType.TEXT, text="跑对接"))
    assistant2 = session.add_message(Message(role="assistant"))
    assistant2.add_part(Part(type=PartType.STEP_START, text="2 · fake"))
    dock_call = Part(
        type=PartType.TOOL,
        tool_name="dock",
        tool_status=ToolStatus.RUNNING,
        tool_input={"receptor": "receptor#1"},
        tool_output="",
    )
    assistant2.add_part(dock_call)
    record_step(
        session,
        step_no=1,
        parts=[second_call],
        message_index=1,
        part_start=2,
        part_end=3,
    )

    class Demo(App):
        def compose(self) -> ComposeResult:
            self.pane = MessagesPane()
            yield self.pane

        def on_mount(self) -> None:
            self.pane.rebuild(session.messages, session, running=True)

    app = Demo()
    async with app.run_test(size=(90, 30)) as pilot:
        await pilot.pause()
        pane = app.pane
        headers = list(pane.query(TopicHeader))
        check(len(headers) == 2, f"两个主题两个头：{len(headers)}")
        head1, head2 = headers[0], headers[1]
        check(head1.topic.sealed and not head2.topic.sealed, "两个头的状态分得清")
        check(head1.parent is pane, "从消息开头起的主题，头挂在消息区这一层")
        check(
            head2.parent is not pane,
            "从消息中间起的主题，头跟在它所属的那条消息里",
        )
        check(
            str(head2.plain()).find("正在运行 dock") >= 0,
            f"进行中的主题写当前工具：{str(head2.plain())}",
        )

        # 默认只展开最后一个：更早的主题收起，它的工具卡不占位置，但提问还在。
        check(not pane._is_open(head1.topic.key), "更早的主题默认收起")
        check(pane._is_open(head2.topic.key), "最后一个主题默认展开")
        check(user.id in pane._message_views, "用户消息是任务的头，不随主题收起")
        check(
            pane._message_views[user.id].region.y < head1.region.y,
            "主题头排在用户消息下面",
        )
        check(
            pane._part_views[first_call.id].has_class("-topic-hidden"),
            "收起主题里的工具卡不占位置",
        )

        rows = list(pane.query(StepRow))
        check(len(rows) == 3, f"两条主题的步加运行中的那一步：{len(rows)}")
        row2 = next(row for row in rows if row.step.part_start == 2)
        check(
            "bash" in str(row2.render()),
            f"行上写着这一步做了什么：{str(row2.render())}",
        )
        older_row = next(
            row
            for row in rows
            if row.step.message_index == 1 and row.step.part_start == 1
        )
        check(older_row.has_class("-topic-hidden"), "收起主题里的步行跟着不占位置")
        # 第三个主题的工具已经开跑、这一步还没记下来，流水里也要有一行。
        live_row = next(
            row
            for row in rows
            if row.step.message_index == 3 and row.step.part_start == 1
        )
        check("●" in str(live_row.render()), f"运行中的那一步写实心圆：{str(live_row.render())}")

        # 点一下展开：整段回来，位置仍在头后面。
        await pilot.click(head1)
        await pilot.pause()
        await pilot.pause()
        check(pane._is_open(head1.topic.key), "点一下展开这个主题")
        check(
            not pane._part_views[first_call.id].has_class("-topic-hidden"),
            "展开之后工具卡回来",
        )
        check(
            pane._message_views[user.id].region.y < head1.region.y < head2.region.y,
            "提问、第一个主题、第二个主题的先后不乱",
        )

        # 再点一下收起，位置不变。
        await pilot.click(head1)
        await pilot.pause()
        await pilot.pause()
        check(
            pane._part_views[first_call.id].has_class("-topic-hidden"),
            "再点一下又收起",
        )
        # 收起之后仍要看出这一段调过什么：说明行列出工具名，标题行写调用次数。
        check(
            "工具 bash" in head1.plain(),
            f"收起的主题在说明行列出工具：{head1.plain()}",
        )
        check(
            "次调用" in head1.plain(),
            f"标题行写调用次数而不是工具种类：{head1.plain()}",
        )

        # 整条消息都落在收起的主题里时，它连视图都不建。
        pane.toggle_topic(head2.topic.key)
        await pilot.pause()
        check(assistant2.id not in pane._message_views, "收起主题里的整条消息不建视图")
        pane.toggle_topic(head2.topic.key)
        await pilot.pause()

        # 自动折叠不动用户手动打开的：先打开，再走一遍折叠。
        # 这里直接调消息区的入口，点击路径上面两条已经验过，不再依赖屏幕坐标。
        if not pane._is_open(head1.topic.key):
            pane.toggle_topic(head1.topic.key)
        await pilot.pause()
        check(pane._is_open(head1.topic.key), "准备状态：这条主题是打开的")
        pane.fold_sealed_topics()
        await pilot.pause()
        check(pane._is_open(head1.topic.key), "用户打开过的主题不被自动折叠收走")

        # 点步行：这一步的工具卡跟着收起，行本身仍在。
        row = pane._step_rows[(1, 2)]
        await pilot.click(row)
        await pilot.pause()
        card = pane._part_views[second_call.id]
        check(card.has_class("-step-hidden"), "收起一步之后它的工具卡不占位置")
        check(not row.has_class("-topic-hidden"), "步行自己留在原处当入口")

        # 主题级开关：一次展开这个主题里全部工具的输出，别的主题不跟着动。
        # 步行先展开，工具卡才回到画面上。
        await pilot.click(row)
        await pilot.pause()
        header = pane._header_views[head1.topic.key]
        check(
            "展开全部工具" in str(header._tools.render()),
            f"主题展开时出现工具开关：{header._tools.render()}",
        )
        await pilot.click(header._tools)
        await pilot.pause()
        check(card._show_output, "点主题里的开关展开这一步的工具输出")
        check(
            not pane._part_views[dock_call.id]._show_output,
            "另一个主题的工具不跟着展开",
        )
        check(
            "收起全部工具" in str(header._tools.render()),
            f"展开之后开关换成「收起」：{header._tools.render()}",
        )
        await pilot.click(header._tools)
        await pilot.pause()
        check(not card._show_output, "再点一次把这一主题的工具收回去")

        # 等确认：标题行换成半圆，说明行只补哪个工具在等。
        dock_call.tool_status = ToolStatus.AWAITING
        pane.refresh_topics()
        await pilot.pause()
        check(
            "◐ 等待确认" in head2.plain(),
            f"等确认的主题标题行换成半圆：{head2.plain()}",
        )
        check(
            "dock 等你答复" in head2.plain(),
            f"说明行点名在等的工具：{head2.plain()}",
        )

    # 主题从助手消息的开头起时，标题行挂在消息外面。收起它之后标题行必须还在，
    # 跟着消息一起摘掉的话这个主题就从画面上消失，再没有地方点开。
    session2 = Session(id="ses_topic_head", title="头留在画面上")
    user3 = session2.add_message(Message(role="user"))
    user3.add_part(Part(type=PartType.TEXT, text="问"))
    assistant3 = session2.add_message(Message(role="assistant"))
    assistant3.add_part(Part(type=PartType.TEXT, text="先说一句"))
    assistant3.add_part(Part(type=PartType.STEP_START, text="1 · fake"))
    call3 = Part(
        type=PartType.TOOL,
        tool_name="bash",
        tool_status=ToolStatus.COMPLETED,
        tool_input={"command": "ls"},
        tool_output="ok",
    )
    assistant3.add_part(call3)
    assistant3.add_part(Part(type=PartType.TEXT, text="答完了"))
    seal_topic(session2, cut=(1, 0), title="第一段")
    record_step(
        session2, step_no=1, parts=[call3], message_index=1, part_start=2, part_end=3
    )

    class Demo2(App):
        def compose(self) -> ComposeResult:
            self.pane = MessagesPane()
            yield self.pane

        def on_mount(self) -> None:
            self.pane.rebuild(session2.messages, session2, running=False)

    app2 = Demo2()
    async with app2.run_test(size=(90, 30)) as pilot2:
        await pilot2.pause()
        pane2 = app2.pane
        second = pane2._topics[-1]
        pane2.toggle_topic(second.key)
        await pilot2.pause()
        await pilot2.pause()
        head = pane2._header_views.get(second.key)
        check(head is not None and head.is_mounted, "收起主题之后标题行还在，还有地方点开")
        check(assistant3.id not in pane2._message_views, "收起的主题里整条消息不建视图")
        pane2.toggle_topic(second.key)
        await pilot2.pause()
        await pilot2.pause()
        check(
            pane2._header_views[second.key].region.y
            < pane2._message_views[assistant3.id].region.y,
            "展开之后消息排在标题行下面",
        )


def run_topic_state_checks() -> None:
    """主题的结局在封存之前就要对。

    失败与中断全靠轮末封存才显示的话，用户按停那一刻与真出错那一刻看到的
    都是同一副「进行中」的样子，事后也分不出谁是谁。
    """
    from vsagent.core.agent.state.event_log import record_step
    from vsagent.core.agent.state.topics import topic_views
    from vsagent.widgets.topic_card import detail_color, detail_text, topic_state

    def build(status: str, tool_status: ToolStatus, output: str) -> Session:
        session = Session(id=f"ses_state_{status}_{tool_status.value}", title="状态")
        user = session.add_message(Message(role="user"))
        user.add_part(Part(type=PartType.TEXT, text="问一句"))
        assistant = session.add_message(Message(role="assistant"))
        assistant.add_part(Part(type=PartType.STEP_START, text="1 · fake"))
        part = Part(
            type=PartType.TOOL,
            tool_name="dock",
            tool_status=tool_status,
            tool_input={"receptor": "receptor#1"},
            tool_output=output,
        )
        assistant.add_part(part)
        session.status = status
        record_step(
            session, step_no=1, parts=[part], message_index=1, part_start=1, part_end=2
        )
        return session

    cancelled = topic_views(build("cancelled", ToolStatus.FAILED, "interrupted"), running=False)[-1]
    check(cancelled.status == "interrupted", f"取消的那一轮画成中断：{cancelled.status}")

    failed = topic_views(build("done", ToolStatus.FAILED, "受体坐标缺失"), running=False)[-1]
    check(failed.status == "failed", f"停在失败上的一段画成失败：{failed.status}")

    unsealed = topic_views(
        build("done", ToolStatus.COMPLETED, "ok"), running=False
    )[-1]
    check(unsealed.status == "unsealed", f"进程断在一轮中间画成未封存：{unsealed.status}")

    # 一轮还在跑、中间某步失败过：标题仍是进行中，说明行的第一句必须是失败。
    running = topic_views(
        build("running", ToolStatus.FAILED, "受体坐标缺失"), running=True
    )[-1]
    check(running.status == "running", "还在一轮里时标题写进行中")
    detail = detail_text(running, True)
    check(detail.startswith("失败："), f"说明行先写失败再写当前动作：{detail}")
    check(detail_color(running) == ui_palette.ERROR, f"失败过的说明行是红色：{detail_color(running)}")

    running_ok = topic_views(
        build("running", ToolStatus.COMPLETED, "ok"), running=True
    )[-1]
    check(
        detail_color(running_ok) == ui_palette.ACCENT,
        f"正常进行中的说明行是蓝色：{detail_color(running_ok)}",
    )
    check(
        detail_color(unsealed) == ui_palette.TEXT_2,
        f"停下来的主题说明行用次要文字色：{detail_color(unsealed)}",
    )

    # 等待确认是运行中的一个相位：字形换成与工具卡一致的半圆，标题行与左栏
    # 读同一个判断，两处不会画成两种样子。
    waiting = topic_views(
        build("running", ToolStatus.AWAITING, ""), running=True
    )[-1]
    check(topic_state(waiting) == "waiting", f"等确认的主题按等待画：{topic_state(waiting)}")
    row = TopicRow(waiting, width=30)
    text = row.render()
    check(str(text).endswith(" ◐"), f"左栏主题行的等待字形是半圆：{str(text)}")
    check(
        span_style(text, " ◐").lower() == ui_palette.WARN.lower(),
        f"等待字形用琥珀色：{span_style(text, ' ◐')}",
    )
    check(
        detail_text(waiting, True).startswith("dock 等你答复"),
        f"说明行点名在等的工具：{detail_text(waiting, True)}",
    )
    still_running = topic_views(
        build("running", ToolStatus.RUNNING, ""), running=True
    )[-1]
    check(topic_state(still_running) == "running", "真在跑的主题仍画实心圆")


async def run_artifact_row_checks() -> None:
    """主题下面那一行产物：收起时也在，名字点得动。"""
    from vsagent.core.agent.state.event_log import seal_topic
    from vsagent.widgets.topic_card import ArtifactRow

    session = Session(id="ses_artifact_row", title="产物行")
    user = session.add_message(Message(role="user"))
    user.add_part(Part(type=PartType.TEXT, text="写一份运行目录"))
    assistant = session.add_message(Message(role="assistant"))
    assistant.add_part(Part(type=PartType.STEP_START, text="1 · fake"))
    assistant.add_part(
        Part(
            type=PartType.TOOL,
            tool_name="write_run",
            tool_status=ToolStatus.COMPLETED,
            tool_input={"receptor": "receptor#1"},
            tool_output="写出 runs/1iep",
            tool_meta={"handle": "run#1"},
        )
    )
    seal_topic(session, cut=(2, 0), title="写出一份运行目录")

    opened: list[str] = []

    class Demo(App):
        def compose(self) -> ComposeResult:
            self.pane = MessagesPane()
            yield self.pane

        def on_mount(self) -> None:
            self.pane.rebuild(session.messages, session, running=False)

        def on_artifact_chip_picked(self, message) -> None:
            opened.append(message.handle)

    app = Demo()
    async with app.run_test(size=(90, 30)) as pilot:
        await pilot.pause()
        pane = app.pane
        topic = pane.topics[-1]
        check(topic.artifacts == ["run#1"], f"主题的产物来自工具的结构化读数：{topic.artifacts}")

        rows = list(pane.query(ArtifactRow))
        check(len(rows) == 1, f"有产物的主题带一行产物：{len(rows)}")
        row = rows[0]
        check(row._handles == ("run#1",), f"行上列出 handle：{row._handles}")
        check(not row.has_class("-hidden"), "有产物时这一行不藏")

        # 收起主题：过程没了，产物那一行必须还在。
        pane.toggle_topic(topic.key)
        await pilot.pause()
        await pilot.pause()
        check(row.is_mounted and not row.has_class("-hidden"), "收起主题后产物行还在")

        chip = row.query_one("ArtifactChip")
        await pilot.click(chip)
        await pilot.pause()
        check(opened == ["run#1"], f"点名字把 handle 交上去：{opened}")


async def run_topic_scroll_checks() -> None:
    """折叠与展开之后，视口里那一段留在原处。

    按总高度差补偿会把整屏平移：折叠由点击触发，变化发生在被点的那一行下面，
    视口上方一行都不该跟着动。三条路各验一次，外加「贴底时点一下不再被拽回底部」。
    """
    from vsagent.core.agent.state.event_log import record_step, seal_topic
    from vsagent.widgets.topic_card import StepRow, TopicHeader

    session = Session(id="ses_topic_scroll", title="折叠滚动")
    for topic_no in range(6):
        user = session.add_message(Message(role="user"))
        user.add_part(Part(type=PartType.TEXT, text=f"第 {topic_no} 个问题"))
        assistant = session.add_message(Message(role="assistant"))
        assistant.add_part(Part(type=PartType.STEP_START, text=f"{topic_no} · fake"))
        calls = []
        for call_no in range(4):
            call = Part(
                type=PartType.TOOL,
                tool_name="bash",
                tool_status=ToolStatus.COMPLETED,
                tool_input={"command": f"echo {topic_no}-{call_no}"},
                tool_output="\n".join(f"第 {line} 行" for line in range(6)),
            )
            assistant.add_part(call)
            calls.append(call)
        record_step(
            session,
            step_no=topic_no,
            parts=calls,
            message_index=len(session.messages) - 1,
            part_start=1,
            part_end=5,
        )
        assistant.add_part(Part(type=PartType.TEXT, text=f"结论 {topic_no}"))
        seal_topic(session, cut=(len(session.messages), 0))

    class Demo(App):
        def compose(self) -> ComposeResult:
            self.pane = MessagesPane()
            yield self.pane

        def on_mount(self) -> None:
            self.pane.rebuild(session.messages, session, running=False)

    async def settle(pilot) -> None:
        # 补偿排在刷新之后，还要等布局连着两帧不变才动手，多停几帧才读得准。
        for _ in range(12):
            await pilot.pause()

    app = Demo()
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(pilot)
        pane = app.pane
        headers = list(pane.query(TopicHeader))
        check(len(headers) == 6, f"六个主题六个头：{len(headers)}")
        target = headers[2]

        pane.scroll_to_widget(target, animate=False, top=True)
        await settle(pilot)
        row = target.region.y
        check(row >= 0, f"目标头滚进视口：{row}")

        pane.toggle_topic(target.topic.key)
        await settle(pilot)
        check(
            target.region.y == row,
            f"展开之后头部那一行不动：{row} → {target.region.y}",
        )
        check(pane.scroll_y > 0, f"展开之后视口仍在原来的位置：scroll_y={pane.scroll_y}")

        pane.toggle_topic(target.topic.key)
        await settle(pilot)
        check(
            target.region.y == row,
            f"收起之后头部那一行不动：{row} → {target.region.y}",
        )

        # 第二层：工具的展开与收起。
        pane.toggle_topic(target.topic.key)
        await settle(pilot)
        pane.scroll_to_widget(target, animate=False, top=True)
        await settle(pilot)
        row = target.region.y
        pane.toggle_topic_tools(target.topic.key)
        await settle(pilot)
        check(
            target.region.y == row,
            f"展开全部工具之后头部那一行不动：{row} → {target.region.y}",
        )

        # 第三层：收起步。步行自己是锚点，它的行也不该动。
        steps = [step for step in pane.query(StepRow) if 0 <= step.region.y < 30]
        check(bool(steps), "视口里有一行步")
        step_row = steps[0]
        step_line = step_row.region.y
        pane.toggle_step(step_row.step.message_index, step_row.step.part_start)
        await settle(pilot)
        check(
            step_row.region.y == step_line,
            f"收起一步之后那一行不动：{step_line} → {step_row.region.y}",
        )

        # 贴底跟随的时候点一下：头部留住，视口不再被拽回底部。
        pane.scroll_to_bottom()
        await settle(pilot)
        visible = [head for head in headers if 0 <= head.region.y < 30]
        check(bool(visible), "底部上有一屏可见的头")
        head = visible[0]
        head_line = head.region.y
        pane.toggle_topic(head.topic.key)
        await settle(pilot)
        check(
            head.region.y == head_line,
            f"贴底时点一下，头部那一行不动：{head_line} → {head.region.y}",
        )
        check(
            not pane.following,
            "点开之后不再跟随：下一次流式输出不该把视口拽走",
        )

        # 跳到一个更早的主题：位置由这一次滚动决定，补偿不该把它拽回去。
        pane.focus_topic(headers[0].topic.key)
        await settle(pilot)
        window = pane.region
        check(
            window.y <= headers[0].region.y < window.y + 2,
            f"跳到第一个主题之后它的头在视口顶端：{headers[0].region.y}，消息区 {window.y}",
        )


async def run_live_step_checks() -> None:
    """运行中的那一步在流水里也有一行。

    步要等这一段跑完才记下来；没有这一行时，画面里只有工具卡，主题头写着
    「正在运行 dock · 已 2 步」，第三步却不在清单上。这一行的状态取工具卡上的
    实时值，记成步前后是同一行。
    """
    from vsagent.core.agent.state.event_log import record_step
    from vsagent.core.agent.state.topics import step_status, topic_views
    from vsagent.widgets.topic_card import StepRow

    session = Session(id="ses_live_step", title="运行中的步")
    user = session.add_message(Message(role="user"))
    user.add_part(Part(type=PartType.TEXT, text="跑对接"))
    assistant = session.add_message(Message(role="assistant"))
    assistant.add_part(Part(type=PartType.STEP_START, text="1 · fake"))
    dock = Part(
        type=PartType.TOOL,
        tool_name="dock",
        tool_status=ToolStatus.RUNNING,
        tool_input={"receptor": "receptor#1"},
    )
    assistant.add_part(dock)
    later = Part(
        type=PartType.TOOL,
        tool_name="analyze_pose",
        tool_status=ToolStatus.PENDING,
        tool_input={"pose": "pose#1"},
    )
    assistant.add_part(later)
    session.status = "running"

    tail = topic_views(session, running=True)[-1]
    live = tail.live_step
    check(live is not None and live.seq == 1, f"还没记成步的那一步也在视图里：{live}")
    check(live is not None and live.tools == ["dock", "analyze_pose"], "实时步列出这一轮的工具")
    check(tail.steps == [], "实时步不进已记录的那一份：步数仍按记下来的算")
    check(step_status(session.messages, live) == "running", "有工具在跑时步写运行中")

    class Demo(App):
        def compose(self) -> ComposeResult:
            self.pane = MessagesPane()
            yield self.pane

        def on_mount(self) -> None:
            self.pane.rebuild(session.messages, session, running=True)

    app = Demo()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        pane = app.pane
        row = pane._step_rows.get((1, 1))
        check(row is not None and row.is_mounted, "运行中的步在消息区有一行")
        check("●" in str(row.render()), f"行上写运行中的字形：{str(row.render())}")
        check(row.seconds == 0.0, "运行中的步不显示耗时：工具卡上另有秒表")
        card = pane._part_views[dock.id]
        check(row.region.y < card.region.y, "步行排在它第一个工具卡上面")

        # 点这一行收起它的工具卡：行本身留在原处当入口，滚动补偿走同一套锚点规则。
        line = row.region.y
        pane.toggle_step(1, 1)
        await pilot.pause()
        await pilot.pause()
        check(card.has_class("-step-hidden"), "收起实时步之后工具卡不占位置")
        check(row.region.y == line, f"收起之后那一行不动：{line} → {row.region.y}")
        pane.toggle_step(1, 1)
        await pilot.pause()
        await pilot.pause()
        check(not card.has_class("-step-hidden"), "再点一下展开")

        # 等确认与失败都从工具卡的状态来，不必等这一步记下来。
        dock.tool_status = ToolStatus.AWAITING
        pane.refresh_topics()
        await pilot.pause()
        check("◐" in str(row.render()), f"等确认时步写半圆：{str(row.render())}")

        dock.tool_status = ToolStatus.FAILED
        pane.refresh_topics()
        await pilot.pause()
        check("✕ 失败" in str(row.render()), f"这一步失败时行上写失败：{str(row.render())}")

        # 记成步：同一行原地换成最终值，不新增第二行。
        record_step(
            session,
            step_no=1,
            parts=[dock, later],
            message_index=1,
            part_start=1,
            part_end=3,
        )
        pane.refresh_live()
        await pilot.pause()
        check(pane._topics[-1].live_step is None, "记成步之后不再有实时步")
        check(len(pane.query(StepRow)) == 1, f"记成步不新增一行：{len(pane.query(StepRow))}")
        check(pane._step_rows[(1, 1)] is row, "记成步前后是同一行")

        # 停下那一刻还在跑的那一步没记成步：按原文回填之后，那一行要按失败画。
        # 只看 `pending_steps` 会把它漏掉，行就停在最后那次字形上。
        stopped = Session(id="ses_live_stop", title="停下之后")
        stopped_user = stopped.add_message(Message(role="user"))
        stopped_user.add_part(Part(type=PartType.TEXT, text="跑两步"))
        stopped_assistant = stopped.add_message(Message(role="assistant"))
        stopped_assistant.add_part(Part(type=PartType.STEP_START, text="1 · fake"))
        done = Part(
            type=PartType.TOOL,
            tool_name="bash",
            tool_status=ToolStatus.COMPLETED,
            tool_input={"command": "ls"},
            tool_output="ok",
        )
        stopped_assistant.add_part(done)
        record_step(
            stopped,
            step_no=1,
            parts=[done],
            message_index=1,
            part_start=1,
            part_end=2,
        )
        stopped_assistant.add_part(Part(type=PartType.STEP_START, text="2 · fake"))
        cut = Part(
            type=PartType.TOOL,
            tool_name="dock",
            tool_status=ToolStatus.FAILED,
            tool_input={"receptor": "receptor#1"},
        )
        stopped_assistant.add_part(cut)
        pane.rebuild(stopped.messages, stopped, running=False)
        await pilot.pause()
        stopped_rows = list(pane.query(StepRow))
        check(len(stopped_rows) == 2, f"停下之后两步都在：{len(stopped_rows)}")
        stopped_row = next(row for row in stopped_rows if row.step.part_start == 3)
        check(
            "✕ 失败" in str(stopped_row.render()),
            f"停下之后那一步按失败画：{str(stopped_row.render())}",
        )

        # 停在「模型要了工具、工具还没开始」那一刻：这一步的状态是未开始。
        # 步行与工具卡同一套字形，点开时重算一次状态，这条路也要画得出来。
        never = Session(id="ses_live_pending", title="还没开始")
        never_user = never.add_message(Message(role="user"))
        never_user.add_part(Part(type=PartType.TEXT, text="跑一步"))
        never_assistant = never.add_message(Message(role="assistant"))
        never_assistant.add_part(Part(type=PartType.STEP_START, text="1 · fake"))
        never_assistant.add_part(
            Part(
                type=PartType.TOOL,
                tool_name="read_turn",
                tool_status=ToolStatus.PENDING,
                tool_input={"step": 89},
            )
        )
        pane.rebuild(never.messages, never, running=False)
        await pilot.pause()
        pending_row = pane._step_rows.get((1, 1))
        check(pending_row is not None, "还没开始的那一步也有一行")
        check(
            "○" in str(pending_row.render()),
            f"还没开始的步画空心圆：{str(pending_row.render())}",
        )
        pane.toggle_step(1, 1)
        await pilot.pause()
        check(
            "○" in str(pending_row.render()),
            f"点开之后仍是空心圆：{str(pending_row.render())}",
        )


def run_viewer_address_checks() -> None:
    """产物地址：工具与界面共用一份拼装。

    地址写错的表现是「点一下打开首页」或打开另一份运行目录，而界面上看起来一切正常，
    所以两条分支各验一次。
    """
    from vsagent.core.agent.domain.export import viewer_address
    from vsagent.core.agent.state.ledger import LedgerError, SessionLedger

    ledger = SessionLedger(snapshot_path=ROOT / ".probe" / "ledger_viewer.json")
    ledger.reset()

    class Viewer:
        port = 8123

    run_entry = ledger.add("artifact", meta={"run_id": "1iep"})
    check(
        viewer_address(ledger, str(run_entry.handle), Viewer())
        == "http://127.0.0.1:8123/#/structure/1iep",
        "运行目录的地址指向结构页",
    )
    survey_entry = ledger.add("artifact", meta={"survey_id": "P00533"})
    check(
        viewer_address(ledger, str(survey_entry.handle), Viewer())
        == "http://127.0.0.1:8123/#/survey/P00533",
        "结构全景的地址指向全景页",
    )
    receptor_entry = ledger.add("receptor", path=ROOT / "runs" / "x.pdb")
    try:
        viewer_address(ledger, str(receptor_entry.handle), Viewer())
    except LedgerError as error:
        check("receptor" in str(error), f"拿受体当产物时说明它是什么：{error}")
    else:
        check(False, "拿受体当产物应当被拦下来")


PERMISSION_STATE_PATH = ROOT / ".probe" / "state_permission.toml"

# 询问弹窗上各按键的期望：工具最终状态，以及卡片上留下的输出。
# escape 与 n 是同一个动作，两条都排进来是为了让"随手按一下不会放过去"这一条有据可查。
# enter 与 y 同为允许一次：弹窗上填色的那个按钮是默认操作。
PERMISSION_CASES: list[tuple[str, ToolStatus, str]] = [
    ("y", ToolStatus.COMPLETED, TOOL_OUTPUT),
    ("enter", ToolStatus.COMPLETED, TOOL_OUTPUT),
    ("n", ToolStatus.FAILED, "用户拒绝"),
    ("a", ToolStatus.COMPLETED, TOOL_OUTPUT),
    ("escape", ToolStatus.FAILED, "用户拒绝"),
]


async def wait_for_screen(app: VSAgentApp, pilot, kind: type, timeout: float = 8.0) -> object:
    """等某一类屏幕成为最上面那一层，并且已经铺好内容。

    `App._push_screen` 先把屏幕同步放进 `_screen_stack`，再等挂载完成
    （`textual/app.py:3022` 是那一次放进，`await await_mount()` 在它后面）。
    所以 `app.screen` 变成弹窗的那一刻，弹窗里的组件还没建出来，
    这时候去 `query_one("#permission-title")` 会抛 `NoMatches`。
    要连组件建出来一起等，只看 `isinstance` 会偶发失败。
    """
    waited = 0.0
    while waited < timeout:
        screen = app.screen
        if isinstance(screen, kind) and screen.is_mounted and len(screen.children) > 0:
            return screen
        await pilot.pause(0.1)
        waited += 0.1
    raise AssertionError(
        f"等待 {kind.__name__} 出现超时，当前最上面是 {type(app.screen).__name__}"
    )


def dialog_text(dialog: PermissionDialog) -> str:
    """把弹窗上的文字拼成一段，便于断言。

    原因那一行是条件渲染的（没有原因就不出），用 `query` 而不是 `query_one`，
    少一个组件时这里不会先抛 NoMatches。
    """
    selectors = (
        "#permission-title",
        "#permission-detail",
        "#permission-label",
        "#permission-argument-text",
        "#permission-reason",
        "#permission-hint",
    )
    return " ".join(
        str(node.render()) for selector in selectors for node in dialog.query(selector)
    )


def last_tool_part(app: VSAgentApp) -> Part:
    """当前会话里最后一张工具卡片对应的 Part。"""
    for message in reversed(app.session_manager.current.messages):
        for part in reversed(message.parts):
            if part.type is PartType.TOOL:
                return part
    raise AssertionError("这一轮没有产生工具 Part")


async def run_permission_round(server: FakeModelServer, key: str) -> tuple[ToolStatus, str]:
    """按一个按键走完一轮生成，返回工具最终状态与卡片上的输出。"""
    server.clear()
    script_reply(server, tool_name="bash", arguments={"command": TOOL_MARK})
    PERMISSION_STATE_PATH.unlink(missing_ok=True)
    app = VSAgentApp(root=ROOT, state_path=PERMISSION_STATE_PATH)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.session_manager.current.agent_role = "worker"
        await type_text(pilot, "run it")
        await pilot.press("enter")
        dialog = await wait_for_screen(app, pilot, PermissionDialog)
        assert isinstance(dialog, PermissionDialog)
        shown = dialog_text(dialog)
        check("bash" in shown, f"弹窗里写着要调用哪个工具：{shown}")
        check(TOOL_MARK in shown, f"弹窗里写着这次调用的参数：{shown}")
        check("原因" in shown, f"弹窗里写着被拦下来的原因：{shown}")
        hint = str(dialog.query_one("#permission-hint").render())
        # a 键的授权范围是整个会话，提示行要如实写出来：越界与计费都包括在内。
        check(
            "不再询问" in hint and "越界" in hint and "切换会话" in hint,
            f"提示行写明 a 键的真实范围与恢复方式：{hint}",
        )
        preview = dialog.query_one("#permission-argument")
        check(preview.region.height >= 3, f"参数单独放在一块可滚动的预览里：{preview.region}")
        # 标签跟着工具走：bash 的主参数是命令，不是笼统的「参数」。
        check(
            str(dialog.query_one("#permission-label").render()) == "命令",
            f"参数标签按工具命名：{dialog.query_one('#permission-label').render()!r}",
        )
        check(
            TOOL_MARK in str(dialog.query_one("#permission-argument-text").render()),
            "预览框里是这次要执行的那条命令",
        )
        check(
            dialog.query_one("#permission-hint").region.height >= 1,
            "提示行完整显示",
        )
        await pilot.press(key)
        await wait_idle(app, pilot)
        check(isinstance(app.screen, ChatScreen), f"按 {key} 之后弹窗关掉，回到聊天界面")
        part = last_tool_part(app)
        if key == "a":
            tool = app.agent.registry.get("bash")
            assert tool is not None
            decision = app.agent.policy.check(tool, {"command": TOOL_MARK}, "Build")
            check(
                decision.verdict is Verdict.ALLOW and not decision.note(),
                f"按 a 之后同样的调用不再问，卡片上也不写放行说明：{decision.note()!r}",
            )
            # 换一条**内容完全不同**的命令也放行：这是「本会话全放行」的关键，
            # 按命令原文记的时候这一条会失败。
            other = app.agent.policy.check(tool, {"command": "echo 完全不同的命令"}, "Build")
            check(
                other.verdict is Verdict.ALLOW,
                f"按 a 之后同工具的另一条命令也放行：{other.note()}",
            )
            # 别的默认要问的工具也一起放行——这就是「所有工具」的含义。
            write = app.agent.registry.get("write")
            assert write is not None
            crossed = app.agent.policy.check(write, {"path": "a.txt", "content": "x"}, "Build")
            check(
                crossed.verdict is Verdict.ALLOW,
                f"按 a 之后别的工具也放行：{crossed.note()}",
            )
            # 按 a 之后工作目录之外也一并放行：授权范围是整个会话。
            # 越界路径按平台取：POSIX 上反斜杠不是分隔符，`D:\x` 只是站内的文件名。
            outside_path = r"D:\Elsewhere\a.txt" if os.name == "nt" else "/etc/passwd"
            outside = app.agent.policy.check(
                write, {"path": outside_path, "content": "x"}, "Build"
            )
            check(
                outside.verdict is Verdict.ALLOW,
                f"按 a 之后工作目录之外也放行：{outside.note()}",
            )
        return part.tool_status, part.tool_output


async def run_permission_checks(server: FakeModelServer) -> None:
    """权限弹窗：每个按键各走一轮完整生成。"""
    for key, want_status, want_output in PERMISSION_CASES:
        status, output = await run_permission_round(server, key)
        check(
            status is want_status,
            f"按 {key} 之后工具状态是 {want_status.value}：实际 {status}",
        )
        check(
            output == want_output,
            f"按 {key} 之后卡片上的输出是「{want_output}」：实际「{output}」",
        )
    PERMISSION_STATE_PATH.unlink(missing_ok=True)


async def run_interface_checks(server: FakeModelServer) -> None:
    STATE_PATH.unlink(missing_ok=True)
    script_reply(server)
    app = build_app(STATE_PATH)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()

        check(isinstance(app.screen, HomeScreen), "启动后进入 HomeScreen")
        logo = str(app.screen.query_one("#home-logo").content)
        check(len(logo.splitlines()) >= 3, "HomeScreen 显示多行 ASCII 标题")
        check(logo.rstrip("\n").splitlines()[-1].strip() != "", "标题最后一行不是空行")

        home = app.screen
        center = home.query_one("#home-center").region
        box = home.query_one("#home-box").region
        help_line = home.query_one("#home-help").region
        footer = home.query_one("#home-footer").region
        version = home.query_one("#home-footer-right").region
        path_label = home.query_one("#home-footer-left").content
        # 中间栏的宽度可能是奇数，82 格宽的文本框两边各差一列是居中能做到的最接近结果。
        check(
            abs(2 * (box.x - center.x) + box.width - center.width) <= 1,
            "核心文本框在中间那一栏里水平居中",
        )
        check(help_line.right == box.right, "帮助行与文本框右边缘位置相同")
        check(footer.bottom == app.size.height, "底部状态栏贴在屏幕最底")
        check(version.right == app.size.width - 2, "版本号靠右显示")
        check(str(path_label) == str(ROOT), "底部状态栏左侧显示项目路径")
        check(app.focused is not None and app.focused.id == "home-input", "启动后焦点在输入框")

        bar = home.query_one("#home-accent-bar")
        check(bar.region.width == 1, "左侧竖条宽度为 1 列")
        check(bar.region.x == box.x, "左侧竖条贴在文本框最左边缘")
        check(bar.region.height == box.height, "左侧竖条贯穿文本框整个高度")
        check(bar.rich_style.bgcolor.name == ui_palette.ACCENT.lower(), "输入框聚焦时竖条为亮蓝色")
        check(
            home.query_one("#home-input").rich_style.bgcolor.name == ui_palette.LAYER.lower()
            and home.query_one("#home-box").rich_style.bgcolor.name == ui_palette.LAYER.lower(),
            "输入区与区块同底色，焦点进出不改变它（焦点只点亮左侧竖条）",
        )
        check(
            home.query_one("#home-input", HomeInput).highlight_cursor_line is False,
            "启动界面输入框关掉了光标行底色",
        )
        home.query_one("#home-input", HomeInput).blur()
        await pilot.pause()
        await pilot.pause()
        check(bar.rich_style.bgcolor.name == ui_palette.LINE_SOFT.lower(), "输入框失焦后竖条变暗")
        check(
            home.query_one("#home-box").rich_style.bgcolor.name == ui_palette.LAYER.lower(),
            "失焦后区块底色不变",
        )
        home.query_one("#home-input", HomeInput).focus()
        await pilot.pause()
        await pilot.pause()
        check(bar.rich_style.bgcolor.name == ui_palette.ACCENT.lower(), "重新聚焦后竖条恢复亮蓝色")

        field = home.query_one("#home-input", HomeInput)
        row = home.query_one("#home-prompt-row")
        info = home.query_one("#home-actions")
        check(info.region.y - row.region.bottom == 1, "输入行与底部状态行之间留出间距")
        check(field.region.height == 1, "空输入时文本框只有一行")
        field.text = "a" * 300
        await pilot.pause()
        check(field.region.height > 1, "输入变长后文本框换行增高")
        check(home.query_one("#home-box").region.height > box.height, "文本框整体跟着输入增高")
        check(
            home.query_one("#home-prompt-mark").region.y == field.region.y,
            "提示符与输入框首行位置一致",
        )
        check(bar.region.height == home.query_one("#home-box").region.height, "左侧竖条跟着文本框一起增高")
        field.text = ""
        await pilot.pause()
        check(field.region.height == 1, "清空输入后文本框收回一行")
        await pilot.press(*("abcdefghij" * 60))
        await pilot.pause()
        check(len(field.text) == 600, "连续输入全部写入输入框")
        check(field.region.height == 6, "输入超过高度上界后文本框不再增高")
        check(field.scroll_y == field.max_scroll_y and field.scroll_y > 0, "超出上界后文本框滚到底")
        top_line = field.render_line(0).text.rstrip()
        check(
            top_line != field.document.get_line(0)[: len(top_line)],
            "滚到底后文本框首行已不是输入的最开始",
        )
        field.text = ""
        await pilot.pause()
        check(field.region.height == 1, "清空后文本框复位")

        await pilot.press("tab")
        await pilot.pause()
        check(app.session_manager.last_agent == "Plan", "tab 在启动界面切换 Agent")
        check("Plan" in str(home.query_one("#home-status").content), "底部状态跟着切换 Agent")
        await pilot.press("tab")
        await pilot.pause()
        check(app.session_manager.last_agent == "Build", "再按 tab 切回原来的 Agent")

        await pilot.press("ctrl+p")
        await pilot.pause()
        check(isinstance(app.screen, CommandPalette), "ctrl+p 打开命令面板")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "esc 关闭命令面板回到启动界面")

        await type_text(pilot, "/model")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(app.screen, ConnectionFormScreen), "启动界面上 /model 打开接口表单")
        check(
            app.screen.query_one("#connection-model", Input).value == app.agent.config.model,
            "表单里预填了当前模型名",
        )
        check(
            app.screen.query_one("#connection-base-url", Input).value
            == app.agent.config.base_url,
            "表单里预填了当前接口地址",
        )
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, HomeScreen), "关闭接口表单回到启动界面")

        await type_text(pilot, "from home")
        await pilot.press("enter")
        for _ in range(50):
            if isinstance(app.screen, ChatScreen):
                break
            await pilot.pause(0.1)
        check(isinstance(app.screen, ChatScreen), "在启动界面输入回车进入 ChatScreen")
        check(
            app.session_manager.current.messages[0].parts[0].text == "from home",
            "启动界面的输入作为首条消息发出",
        )
        await wait_idle(app, pilot)

        chat = app.screen
        editor = chat.query_one(EditorPane)
        pane = chat.query_one(MessagesPane)
        # 输入框与消息区同在一栏里：宽度与左边界必须一致，否则上下两段对不齐。
        check(
            editor.region.x == pane.region.x
            and editor.region.width == pane.region.width,
            f"输入框与消息区同宽同左边界：输入 {editor.region.x}+{editor.region.width}，"
            f"消息 {pane.region.x}+{pane.region.width}",
        )

        # 刚进来还没在编辑器里提交过任何输入，历史是空的：往上往下翻都要什么都不做。
        # 上一条消息是从启动界面发出去的，走的是另一个组件，不会进这里的历史。
        check(editor.history == [], f"刚进聊天界面时历史为空：{editor.history}")
        await pilot.press("ctrl+up")
        await pilot.pause()
        check(editor.text == "" and editor._history_index == -1, "历史为空时往上翻不动")
        await pilot.press("ctrl+down")
        await pilot.pause()
        check(editor.text == "" and editor._history_index == -1, "历史为空时往下翻不动")

        # 输入框区块：最左侧那条 1 列宽的竖线在聚焦时点亮成亮蓝，失焦转暗。
        # 颜色读的是渲染后的样式：只写后代选择器时焦点变化不会触发重算，读不到新颜色。
        accent = editor.query_one("#editor-accent")
        check(accent.region.width == 1, "输入框左侧指示线宽 1 列")
        check(
            editor.input.highlight_cursor_line is False,
            "输入框关掉了光标行底色（那一层 $boost 随主题取值，会让光标所在行整行变一个颜色）",
        )
        check(
            accent.region.y == editor.input.content_region.y,
            f"指示线首行与正文首行同一行：线 {accent.region.y}，文字 {editor.input.content_region.y}",
        )
        accent_bottom = accent.region.y + accent.region.height - 1
        content = editor.content_region
        check(
            accent.region.y == content.y and accent_bottom == content.y + content.height - 1,
            f"竖线首行是区块内容区的首行、末行是内容区的末行："
            f"线 {accent.region.y}..{accent_bottom}，内容 {content.y}..{content.y + content.height - 1}"
            "（竖线与上界线之间夹一行空白时，那一行空白会被当成输入行）",
        )
        check(
            editor.query_one("#editor-input").rich_style.bgcolor.name
            == editor.rich_style.bgcolor.name,
            "输入区底色与区块一致（不写的话用的是 TextArea 自带的 $surface，换成 gruvbox 就亮出一档）",
        )
        check(
            editor.rich_style.bgcolor.name
            == chat.query_one("#status-bar").rich_style.bgcolor.name,
            "输入区块与状态栏同一层底色（底部四行连成一条，与消息区只差一档明度）",
        )
        check(
            accent.rich_style.bgcolor.name == ui_palette.ACCENT.lower(),
            f"输入框聚焦时指示线为亮蓝：{accent.rich_style.bgcolor.name}",
        )
        editor.input.blur()
        await pilot.pause()
        await pilot.pause()
        check(
            accent.rich_style.bgcolor.name == ui_palette.LINE_SOFT.lower(),
            f"输入框失焦后指示线转暗：{accent.rich_style.bgcolor.name}",
        )
        editor.focus_input()
        await pilot.pause()
        await pilot.pause()
        check(accent.rich_style.bgcolor.name == ui_palette.ACCENT.lower(), "重新聚焦后指示线恢复亮蓝")

        # 光标是白底深字的方块。光标落在空格上时只有底色看得见，蓝底会和强调色混在一起，
        # 看不出现在打到哪一格。
        cursor_style = editor.input.get_component_rich_style("text-area--cursor")
        check(
            cursor_style.bgcolor.name == ui_palette.CURSOR.lower(),
            f"输入光标为白色方块：{cursor_style.bgcolor.name}",
        )
        check(
            cursor_style.color.name == ui_palette.RAIL.lower(),
            f"光标下的字用深色，白底上才看得清：{cursor_style.color.name}",
        )
        # 消息区右侧的滚动条收成一列、取灰阶里最暗的几档：只回答「还能往哪滚」，
        # 不该比正文更抢眼。这里读的是 `styles` 上的 textual 颜色对象，
        # 取 `.hex`（大写、带 #），不是 rich 的 `.name`。
        check(
            str(pane.styles.scrollbar_size_vertical) == "1",
            f"消息区滚动条收成一列：{pane.styles.scrollbar_size_vertical}",
        )
        check(
            pane.styles.scrollbar_color.hex.lower() == ui_palette.LINE_STRONG.lower(),
            f"消息区滚动条取最暗的灰：{pane.styles.scrollbar_color.hex}",
        )
        check(
            pane.styles.scrollbar_color_hover.hex.lower() == ui_palette.TEXT_4.lower()
            and pane.styles.scrollbar_color_active.hex.lower() == ui_palette.TEXT_3.lower(),
            f"滚动条悬停与拖动各提一档：{pane.styles.scrollbar_color_hover.hex}"
            f" / {pane.styles.scrollbar_color_active.hex}",
        )

        # 输入区的高度跟着内容走：随内容长高、6 行封顶，再多出来的行由输入框自己滚动。
        # 底高取 1 行——输入框空着时不该占三行，消息区每让出一行都是内容多看到一行。
        # 区块贴着底边、高度 auto，所以长高时是上边缘往上退、消息区被压短，
        # 状态行与状态栏不动；提交清空之后整块退回 3 行（输入 1 + 间距 1 + 状态行 1）。
        editor.input.text = ""
        await pilot.pause()
        await pilot.pause()
        empty_height = editor.input.region.height
        check(empty_height == 1, f"空输入时输入区占 1 行底高：{empty_height}")
        check(
            editor.region.height == 3,
            f"空输入时区块共 3 行（输入 1 + 间距 1 + 状态行 1）：{editor.region.height}",
        )
        check(
            chat.query_one("#chat-body").region.height
            == app.size.height - chat.query_one(StatusBar).region.height,
            "对话区与输入框合起来占满状态栏以外的整个高度",
        )
        check(
            pane.region.height
            == chat.query_one("#chat-main").region.height - editor.region.height,
            "消息区占满输入框以外的全部高度",
        )
        pane_bottom = editor.region.bottom
        status_bar = app.screen.query_one("#status-bar")
        status_height = status_bar.region.height

        editor.input.text = "第一行\n第二行\n第三行\n第四行\n第五行"
        await pilot.pause()
        await pilot.pause()
        check(
            editor.input.region.height == 5,
            f"输入 5 行时输入区跟着长到 5 行：{editor.input.region.height}",
        )
        check(
            editor.region.bottom == pane_bottom,
            f"长高时区块贴着底边往上长：底边 {editor.region.bottom}（原本 {pane_bottom}）",
        )

        editor.input.text = "\n".join(f"第 {index} 行" for index in range(20))
        await pilot.pause()
        await pilot.pause()
        rows_needed = editor.input.virtual_size.height
        check(
            editor.input.region.height == 6,
            f"输入 20 行时输入区 6 行封顶：{editor.input.region.height}",
        )
        check(
            rows_needed > editor.input.region.height,
            f"封顶之后多出来的行由输入框自己滚动："
            f"内容 {rows_needed} 行，输入区 {editor.input.region.height} 行",
        )
        check(
            editor.region.bottom == pane_bottom,
            f"封顶后区块底边仍然不动：{editor.region.bottom}（原本 {pane_bottom}）",
        )
        check(
            status_bar.region.height == status_height,
            f"状态栏不被长高的输入区挤掉：{status_bar.region.height}（原本 {status_height}）",
        )

        editor.input.text = ""
        await pilot.pause()
        await pilot.pause()
        check(
            editor.input.region.height == empty_height,
            f"清空后输入区退回 3 行底高：{editor.input.region.height}",
        )

        # 光标要跟着滚动走到底。TextArea 在光标移动时只滚一次，用的还是插入之前算出来的
        # 滚动上限（刚插进去的那一行还没进虚拟高度），滚动量被截掉一行；内容超出可见高度
        # 之后光标就停在输入区外面一行，此后每插入一行都差这一行，屏幕上找不到光标。
        editor.input.clear()
        for index in range(12):
            editor.input.insert(f"第 {index} 行\n")
        await pilot.pause()
        await pilot.pause()
        cursor = editor.input.cursor_screen_offset
        content = editor.input.content_region
        check(
            editor.input.virtual_size.height > editor.input.region.height,
            f"这一段的输入内容确实超过了输入区的高度，下一条断言才有意义："
            f"内容 {editor.input.virtual_size.height} 行，输入区 {editor.input.region.height} 行",
        )
        check(
            content.y <= cursor.y <= content.y + content.height - 1,
            f"输入内容超出可见高度之后光标仍在输入区里：光标 y {cursor.y}，"
            f"输入区内容区 y {content.y}..{content.y + content.height - 1}",
        )

        editor.input.text = ""
        await pilot.pause()
        await pilot.pause()

        agent_label = editor.query_one("#editor-agent")
        effort_label = editor.query_one("#editor-effort")
        hint_label = editor.query_one("#editor-hint")
        check(
            editor.query_one("#editor-status").region.y > editor.input.region.y,
            "Agent 与模式信息排在输入区下方",
        )
        check(str(agent_label.render()) == "Build", f"状态行显示当前 Agent：{agent_label.render()}")
        check(
            accent.region.y + accent.region.height - 1 == agent_label.region.y,
            f"状态行与指示线末行同一行：线末行 {accent.region.y + accent.region.height - 1}，"
            f"状态行 {agent_label.region.y}",
        )
        check(
            agent_label.rich_style.color.name == ui_palette.TEXT_2.lower(),
            f"Agent 标签取次要文字那一档：{agent_label.rich_style.color.name}",
        )
        check(str(effort_label.render()) == "low", f"状态行显示推理强度：{effort_label.render()}")
        check(
            effort_label.rich_style.color.name == ui_palette.TEXT_2.lower(),
            f"推理强度与 Agent 同一档颜色：{effort_label.rich_style.color.name}",
        )
        check(len(editor.query("#editor-model")) == 0, "模型名不在输入框状态行上（底部状态栏已经有）")
        check(str(hint_label.render()) == "chat", f"状态行右端显示输入模式：{hint_label.render()}")
        check(
            hint_label.rich_style.color.name == ui_palette.TEXT_3.lower(),
            f"模式提示为暗灰：{hint_label.rich_style.color.name}",
        )
        # 状态行只在输入框有焦点时出现：失焦时用户是在读消息，这一行占的是消息区的高度。
        editor.input.blur()
        await pilot.pause()
        await pilot.pause()
        check(
            str(editor.query_one("#editor-status").styles.display) == "none",
            "输入框失焦时状态行收起",
        )
        editor.focus_input()
        await pilot.pause()
        await pilot.pause()
        check(
            str(editor.query_one("#editor-status").styles.display) == "block",
            "输入框重新获得焦点后状态行出现",
        )
        # 输入每变一个字符都会走到 _update_mode，而模式绝大多数时候一个字都没变。
        # 原来的写法每次按键都把三个模式类删一遍再加回一个，并且把状态行四个标签全写一遍；
        # Static.update() 每次都带走一遍整屏重新布局，实测每个字符 13.9 毫秒。
        hint_writes: list[str] = []
        real_hint_update = hint_label.update

        def counting_hint_update(text: object = "", **kwargs: object) -> object:
            hint_writes.append(str(text))
            return real_hint_update(text, **kwargs)

        hint_label.update = counting_hint_update  # type: ignore[method-assign]
        try:
            await type_text(pilot, "abcde")
            check(
                hint_writes == [],
                f"模式没变时状态行一个字都不重写：{hint_writes}",
            )
            editor.text = "/help"
            await pilot.pause()
            check(
                str(hint_label.render()) == "命令",
                f"斜杠开头时模式提示换成命令：{hint_label.render()}",
            )
            check(hint_writes == ["命令"], f"模式真变了才重写状态行：{hint_writes}")
        finally:
            hint_label.update = real_hint_update  # type: ignore[method-assign]

        editor.text = ""
        await pilot.pause()
        check(str(hint_label.render()) == "chat", "清空之后模式提示回到 chat")

        # 底部状态栏：左端会话名与项目路径，其后用量与快捷键提示，最右是侧栏开关。
        # 没有单独的标题栏：会话名就在这里，那一行省下来的是消息区的高度。
        bar = chat.query_one(StatusBar)
        left = bar.query_one("#status-left")
        usage = bar.query_one("#status-usage")
        keys = bar.query_one("#status-keys")
        toggle = chat.query_one(SidebarToggle)
        check(
            str(left.render()).startswith(app.session_manager.current.title),
            f"状态栏左端先写会话名：{left.render()}",
        )
        check(
            shorten_path(bar._cwd) in str(left.render()),
            f"状态栏左端同时写着项目路径：{left.render()}",
        )
        check(
            left.rich_style.color.name == ui_palette.TEXT_3.lower(),
            f"路径为暗灰：{left.rich_style.color.name}",
        )
        check(
            len(chat.query("#chat-header")) == 0 and len(chat.query("#chat-title")) == 0,
            "聊天界面不再有单独的标题栏",
        )
        check(
            toggle.region.right == app.size.width - 1,
            f"侧栏开关贴在状态栏最右端：右端 {toggle.region.right}，屏幕宽 {app.size.width}",
        )
        check(
            keys.region.right <= toggle.region.x,
            f"快捷键提示排在侧栏开关左边：提示右端 {keys.region.right}，开关左端 {toggle.region.x}",
        )
        check(
            str(keys.render()) == "ctrl+p 命令",
            f"快捷键提示为命令面板快捷键：{keys.render()}",
        )
        usage_text = str(usage.render())
        check(
            len(usage_text.splitlines()) == 1
            and usage_text.strip().endswith("%")
            and "上下文" not in usage_text,
            f"右端只写百分比数字：{usage_text!r}",
        )
        check(usage.region.height == 1, f"占比数字占一行：{usage.region.height}")
        check(
            usage.region.right <= keys.region.x,
            f"占比数字排在快捷键提示左边：数字右端 {usage.region.right}，提示左端 {keys.region.x}",
        )

        # 占比数字可以点开：图从状态栏上方升起，左边是条，右边是类别与 token 数。
        # 注入一份固定的度量，避免测试里那台假服务端的用量数字随脚本变化。
        saved_history = list(chat.loop.context_history)
        chat.loop.context_history.clear()
        chat.loop.context_history.append(
            {
                "window": 1_000_000,
                "input": 20_000,
                "total": 16_000,
                "tools": 4_000,
                "usage": {
                    "prefix": 1_000,
                    "memory": 0,
                    "task": 500,
                    "event": 0,
                    "recent": 14_000,
                    "evidence": 500,
                    "history": 0,
                },
                "degraded": [],
                "dropped": 0,
            }
        )
        bar.update_usage(context_tokens=20_000, context_window=1_000_000)
        await pilot.pause()
        usage_text = str(usage.render())
        check(usage_text.strip() == "2%", f"数字就是当前占比：{usage_text!r}")
        usage.on_click()
        await pilot.pause()
        check(isinstance(app.screen, ContextUsageScreen), "点占比数字打开柱状图")
        shown_usage = " ".join(
            str(getattr(node, "renderable", node.render()))
            for node in app.screen.query(".context-usage-line")
        )
        check(
            "近期对话" in shown_usage
            and "14.0K" in shown_usage
            and "█" in shown_usage,
            f"柱状图右边写着类别与 token 数：{shown_usage[:120]}",
        )
        dialog = app.screen.query_one("#context-usage-dialog")
        usage_center = usage.region.x + usage.region.width // 2
        dialog_center = dialog.region.x + dialog.region.width // 2
        check(
            abs(dialog_center - usage_center) <= 1,
            f"面板中心对准百分比数字：面板中心 {dialog_center}，数字中心 {usage_center}",
        )
        check(
            dialog.region.bottom == app.size.height - 1,
            f"面板下边界紧靠状态栏：底端 {dialog.region.bottom}，状态栏顶 {app.size.height - 1}",
        )
        await pilot.press("escape")
        await pilot.pause()
        chat.loop.context_history.clear()
        chat.loop.context_history.extend(saved_history)
        chat.refresh_status()

        chat._busy = True
        chat.refresh_status()
        check("● 生成中" in str(left.render()), f"生成中时路径后加标记：{left.render()}")
        bar.update_phase("整理检索结果")
        check(
            "● 生成中 · 整理检索结果" in str(left.render()),
            f"检索阶段写在生成中标记后面：{left.render()}",
        )
        bar.update_phase("")
        check("整理检索结果" not in str(left.render()), "阶段结束后文字撤掉")
        chat._busy = False
        chat.refresh_status()
        check("● 生成中" not in str(left.render()), "生成结束后标记撤掉")

        # 刷新状态栏不能在事件循环上同步起 git 子进程：进聊天界面这段路上要刷好几次，
        # 每次同步等 110 到 220 毫秒，这段时间键盘与重绘全部排队。
        branch_calls: list[Path] = []
        real_git_branch = status_bar_module.git_branch

        def counting_git_branch(cwd: Path) -> str:
            branch_calls.append(cwd)
            return real_git_branch(cwd)

        status_bar_module.git_branch = counting_git_branch  # type: ignore[assignment]
        try:
            chat.refresh_status()
            chat.refresh_status()
            chat.refresh_status()
            check(
                branch_calls == [],
                f"刷新状态栏不再同步查 git 分支：刷了 3 次，查了 {len(branch_calls)} 次",
            )
        finally:
            status_bar_module.git_branch = real_git_branch  # type: ignore[assignment]

        # 分支改由后台线程去问，问到了再补进左端；路径本身在第一帧就画出来了。
        for _ in range(40):
            if bar._branch:
                break
            await pilot.pause(0.1)
        expected_branch = real_git_branch(bar._cwd)
        check(
            bar._branch == expected_branch,
            f"后台线程把分支写回了状态栏：{bar._branch!r}，期望 {expected_branch!r}",
        )
        rendered_left = str(left.render())
        check(
            shorten_path(bar._cwd) in rendered_left,
            f"状态栏左端始终保留路径：{rendered_left}",
        )
        if expected_branch == "-":
            # 当前 checkout 可能因所有权保护而不可读；隔离仓库的分支渲染由
            # run_status_bar_branch_checks 单独验证，这里只核对不伪造分支。
            check(
                rendered_left.rstrip().endswith(shorten_path(bar._cwd)),
                f"Git 不可读时只显示路径：{rendered_left}",
            )
        else:
            check(
                expected_branch in rendered_left,
                f"补进分支之后左端同时写着路径与分支：{rendered_left}",
            )

        await pilot.press("enter")
        await pilot.pause()
        check(not chat._busy, "空输入回车不会开始生成")
        check(editor.history == [], f"空输入回车不写进历史：{editor.history}")

        # 流式文本每来一块就把整段 Markdown 重新解析一遍，一段回复下来是平方级的开销。
        # 两次重解析之间隔一个短窗口，窗口里连着来的更新合并成一次。
        script_reply(server)
        parses: list[int] = []
        stream_updates: list[str] = []
        real_text_update = TextPartView.update

        def counting_text_update(self: TextPartView, markdown: object = "", **kwargs: object) -> object:
            parses.append(len(str(markdown)))
            return real_text_update(self, markdown, **kwargs)

        app.event_bus.subscribe(
            "part.update", lambda data: stream_updates.append(str(data.get("part_id")))
        )
        TextPartView.update = counting_text_update  # type: ignore[method-assign]
        try:
            await type_text(pilot, "hello")
            check(editor.mode == "chat", "普通输入处于 chat 模式")
            await pilot.press("enter")
            await pilot.pause()
            check(len(pane._message_views) >= 1, "提交后出现消息")
            check(
                app.session_manager.current.messages[0].role == "user",
                "提交后会话首条消息为 user 消息",
            )

            # 用户消息与回复同左边界，靠一块浅底分开；不画蓝线，也不写"你"这样的角色标签。
            # 先等这一轮跑完再看尺寸：回复还在流的时候消息区的高度正在长，
            # 纵向滚动条出现的那一帧与子视图重新排布的那一帧不是同一帧，
            # 中间读到的宽度会差滚动条的那两列。
            await wait_idle(app, pilot)
            # 新的用户消息一进来，上一个主题就收起了（标题行留在原处），
            # 所以这里量的是刚发出去的那一条，不是会话里的第一条。
            user_view = pane.query(".message-user").last()
            check(
                user_view.styles.background.hex.lower() == ui_palette.LAYER.lower(),
                f"用户消息带浅灰底色：{user_view.styles.background}",
            )
            check(
                user_view.styles.border_left[0] in ("", "none"),
                f"用户消息不再画竖线，蓝线只留给输入框：{user_view.styles.border_left}",
            )
            # 按可滚动内容区的宽度比对：内容够长时消息区会出现纵向滚动条，
            # 滚动条占掉的那两列不算气泡该铺的范围。
            check(
                user_view.region.width == pane.scrollable_content_region.width,
                f"用户消息横贯消息区的整行：气泡 {user_view.region.width} 列，"
                f"可滚动内容区 {pane.scrollable_content_region.width} 列，"
                f"消息区 {pane.region.width} 列",
            )
            check(len(user_view.query(".message-header")) == 0, "用户消息不画角色标签")
            user_text = user_view.query(".part-text").first()
            check(
                user_text.region.y - user_view.region.y == 1,
                f"正文不贴着气泡顶边：气泡 {user_view.region.y} 正文 {user_text.region.y}",
            )
            user_lines = rendered_lines(user_text)
            check(user_lines == ["hello"], f"用户消息只显示提问本身：{user_lines}")

            await wait_idle(app, pilot)
            check(
                bool(stream_updates) and len(parses) <= len(stream_updates) // 2,
                f"流式文本合并之后再解析：{len(stream_updates)} 次更新只解析了 {len(parses)} 次",
            )
        finally:
            TextPartView.update = real_text_update  # type: ignore[method-assign]

        # 合并窗口里最后一份文本必须写出来，否则屏幕上会比会话里少一段。
        pane_by_part = pane._part_views
        stale = [
            part.id
            for message in app.session_manager.current.messages
            for part in message.parts
            if isinstance(pane_by_part.get(part.id), TextPartView)
            and pane_by_part[part.id]._shown_text != part.text
        ]
        check(not stale, f"一轮结束后屏幕上的文本是最新的一份，没有压在窗口里：{stale}")

        session = app.session_manager.current
        assistant = session.messages[-1]
        check(assistant.role == "assistant", "生成结束后追加 assistant 消息")
        # 一步里第二次问模型之前已经写过的正文与它之后新写的那一段是两个 Part，
        # 都挂在这一条消息上。
        text_parts = [part for part in assistant.parts if part.type is PartType.TEXT]
        check(
            [part.text for part in text_parts] == [REPLY_TEXT, SUMMARY_TEXT],
            f"两步的正文各成一段，都挂在同一条消息上：{[part.text for part in text_parts]}",
        )
        tool_parts = [part for part in assistant.parts if part.type is PartType.TOOL]
        check(bool(tool_parts), "assistant 消息包含工具 Part")
        check(
            tool_parts[0].tool_status is ToolStatus.COMPLETED,
            f"工具 Part 最终为 completed：{tool_parts[0].tool_status!r} / "
            f"{tool_parts[0].tool_output!r} / {tool_parts[0].tool_failure!r}",
        )
        check(tool_parts[0].tool_name == "read", f"工具名来自模型：{tool_parts[0].tool_name}")
        check(
            TOOL_OUTPUT in tool_parts[0].tool_output,
            f"工具卡片上写着真实输出：{tool_parts[0].tool_output!r}",
        )
        check(assistant.total_tokens() > 0, "生成结束后写入 token 统计")
        check(
            any(part.type is PartType.STEP_FINISH for part in assistant.parts),
            "一轮结束补上 STEP_FINISH",
        )

        # 回复消息不铺底也不画竖线，只靠左内边距与用户气泡里的正文起始列保持一致。
        reply_view = pane.query(".message-assistant").first()
        check(len(reply_view.query(".message-header")) == 0, "回复消息不画角色标签")
        check(
            reply_view.styles.background.a == 0,
            f"回复消息不铺底色：{reply_view.styles.background}",
        )
        check(
            reply_view.styles.border_left[0] in ("", "none"),
            f"回复消息不画竖线：{reply_view.styles.border_left}",
        )
        user_text = user_view.query(".part-text").first()
        reply_text = reply_view.query(".part-text").first()
        # 比的是真正画出来的文字起始列：`region` 含内边距，而两边的内边距来源
        # 不同（正文是 Markdown 自带的，回复是外层容器给的），组件位置本来就不等。
        check(
            user_text.content_region.x == reply_text.content_region.x,
            f"用户提问与回复正文的文字起始列相同：{user_text.content_region.x}，{reply_text.content_region.x}",
        )
        # 输入框与消息区同宽之后，两边的文字也从同一列起：输入框 3 列内边距 + 竖线 + 1 列，
        # 正文 1 列窗格内边距 + 2 列消息内边距 + 2 列 Markdown 内边距，都是 5 列。
        check(
            editor.input.content_region.x == reply_text.content_region.x,
            f"输入框文字与正文同一列：{editor.input.content_region.x}，"
            f"{reply_text.content_region.x}",
        )
        # 走 SimplePartView 的那几类（引用文件、补丁摘要）自己补上与正文同一档的
        # 两列内边距，否则它们的文字会比同一条消息里别的行左移两列。
        # 步骤分隔线不再画出来：它是内部计数，卡片之间的留白已经把每一步分开。
        positioned = [
            view
            for view in reply_view.query(SimplePartView)
            if view.has_class("part-step_start") or view.has_class("part-step_finish")
        ]
        check(bool(positioned), "这一轮回复里出现了步骤标记，才谈得上比对它的占位")
        check(
            all(view.region.height == 0 for view in positioned),
            f"步骤标记占 0 行，不画在界面上：{[view.region for view in positioned]}",
        )
        check(
            positioned[0].render_part_text(positioned[0].part).startswith("step "),
            f"步骤标记的正文仍在数据里，只是不显示：{positioned[0].render_part_text(positioned[0].part)}",
        )

        # 思考块默认折叠，标题上写着"点击展开"，点一下要真的展开。这条路径由 Textual
        # 按消息名回调，方法签名不带事件参数，能不能被调到只能实测。
        # 这一步趁消息区只有这一条回复、内容还放得下一屏时做，点的是屏幕坐标。
        fold = pane.query(ReasoningPartView).first()
        fold_header = fold.query_one(".fold-header")
        check(not fold._expanded, "思考块默认是折叠的")
        check(fold._body is None, "折叠时还没有建正文组件")
        # 思考块是某一步里的内容，缩进要和步行一致：左边那条竖线落在步行的「▸」那一列，
        # 正文与步行的文字同一列。与回复正文取齐时看不出它属于哪一步。
        from vsagent.widgets.topic_card import StepRow

        step_row = pane.query(StepRow).first()
        check(
            fold.content_region.x == step_row.content_region.x,
            f"思考块与步行的文字起始列相同：思考 {fold.content_region.x}，"
            f"步行 {step_row.content_region.x}",
        )
        # 消息区这时是滚到底的，靠前的标题可能已经在可视区之上。点的是屏幕坐标，
        # 先等画面稳住再把它滚进视野：生成结束时 `_on_turn_done` 排过一次"滚到底并
        # 恢复跟随"（`call_after_refresh`），那次滚动若挤在下面这几步里跑掉，标题就被
        # 推出视口，而 `pilot.click` 是在发事件之前把坐标算好的，点击于是打到别的组件上
        # （实测报出滚动量从 4 变成 20、标题跑到视口上方 16 行）。滚动量连着两次读数
        # 相同就说明排着的那次已经跑完。
        fold.scroll_visible(animate=False)
        await pilot.pause()
        window = pane.region
        for _ in range(10):
            settled = pane.scroll_y
            await pilot.pause()
            if pane.scroll_y == settled:
                break
        for _ in range(5):
            header_region = fold_header.region
            if window.y <= header_region.y and header_region.bottom <= window.y + window.height:
                break
            pane.scroll_relative(y=header_region.y - window.y - 1, animate=False)
            await pilot.pause()
        header_region = fold_header.region
        check(
            header_region.height > 0
            and window.y <= header_region.y
            and header_region.bottom <= window.y + window.height,
            f"思考块标题整行都在可视区里：标题 {header_region}，消息区 {window}",
        )
        # 点的是屏幕坐标：`pilot.click` 取标题左上角那一格的屏幕位置，然后依次发下按、抬起、
        # 单击三个事件。这三个事件之间布局只要挪动一行，点到的就是上一行——折叠状态的标题
        # 只有一行高，上一行是它上面那个 Part。判据于是要分两步：先问点击有没有点到标题上
        # （`pilot.click` 的返回值报的就是这件事），再看展开没有。合成一条的话，点空与
        # "点击没生效"报出来是同一句话，看不出该往哪查。
        check(not chat._busy, "点击之前这一轮已经跑完，画面上不会再往上加内容")
        # 跟随本身在别处单独验，这一步测的是"点一下标题会不会展开"，先把跟随关掉，
        # 免得标题展开之后的高度变化又把画面挪走。
        pane._follow = False
        before_click = (pane.scroll_y, fold_header.region)
        landed = await pilot.click(fold_header)
        await pilot.pause()
        check(
            isinstance(app.screen, ChatScreen),
            f"点击没有打开别的界面（点到补丁摘要上会推出 Diff 覆盖层）：{type(app.screen).__name__}",
        )
        check(
            landed,
            f"点击打在思考块标题上：点击前 scroll_y={before_click[0]} 标题 {before_click[1]}，"
            f"点击后 scroll_y={pane.scroll_y} following={pane.following} "
            f"标题 {fold_header.region}，消息区 {pane.region}",
        )
        check(fold._expanded, "点一下标题之后展开")
        check(
            str(fold._body.styles.display) == "block",
            f"展开之后正文显示出来：display={fold._body.styles.display}",
        )
        # 正文走的是合并窗口，最后一段由 `turn.done` 的 flush 写出来。这条断言盯的
        # 就是那次 flush：漏了它，思考块平时收起着看不出问题，一展开就是空的。
        check(
            "先看一下上下文" in str(fold._body.render()),
            f"展开之后看得到思考正文：{str(fold._body.render())!r}",
        )
        check(
            "点击折叠" in str(fold_header.content),
            f"标题上的提示跟着换：{str(fold_header.content)!r}",
        )
        # 点正文不能把展开的思考收起来：展开之后点它，多半是想读或者选中。
        await pilot.click(fold._body)
        await pilot.pause()
        check(fold._expanded, "点正文不会把展开的思考收起来")
        await pilot.click(fold_header)
        await pilot.pause()
        check(not fold._expanded, "再点一下收回折叠")
        editor.focus_input()
        await pilot.pause()

        # 两张"登记表"必须与画面上真实存在的视图对得上。组件有两条创建路径：
        # 流式追加走 add_part，会话重建时由 MessageView.compose 直接建；
        # 只在一条路里登记，另一条路建出来的视图就进不了表，`/thinking`
        # 只会改数据与提示，画面一动不动。
        reasoning_views = pane.query(ReasoningPartView)
        tool_cards = pane.query(ToolCard)
        check(bool(reasoning_views) and bool(tool_cards), "思考块与工具卡都画出来了才验得了登记表")
        check(
            len(pane._reasoning_views) == len(reasoning_views),
            f"思考块视图与登记表对得上：画面 {len(reasoning_views)}，登记 {len(pane._reasoning_views)}",
        )
        check(
            len(pane._tool_cards) == len(tool_cards),
            f"工具卡与登记表对得上：画面 {len(tool_cards)}，登记 {len(pane._tool_cards)}",
        )

        # 工具输出：短的照原样显示，长的留开头与末尾各几行、中间折成一行，
        # 免得长输出把消息区刷过去，同时不让末尾的报错与退出码被切掉。
        card = tool_cards[0]
        original_output = card._part.tool_output
        card.set_output_visible(True)
        await pilot.pause()
        card._part.tool_output = "只有一行输出"
        card.sync(card._part)
        check(
            str(card._output.render()) == "只有一行输出",
            f"短输出完整显示：{card._output.render()!r}",
        )
        card._part.tool_output = "\n".join(f"第 {index} 行" for index in range(1, 21))
        card.sync(card._part)
        long_shown = str(card._output.render())
        check(
            long_shown.startswith("第 1 行")
            and "第 3 行" in long_shown
            and "第 4 行" not in long_shown,
            f"长输出开头留到上界以内：{long_shown!r}",
        )
        long_tail = str(card._tail.render())
        check(
            long_tail.rstrip().endswith("第 20 行") and "第 18 行" in long_tail,
            f"长输出末尾照原样留到最后一行：{long_tail!r}",
        )
        check(
            "中间省略 14 行" in str(card._more.render()),
            f"中间折成一行写明省略多少行：{card._more.render()!r}",
        )
        card._part.tool_output = original_output
        card.sync(card._part)
        card.set_output_visible(False)
        await pilot.pause()

        # 工具输入输出默认收起：先点开，再点标题行把这一条单独收起、点回来。
        # 点的是屏幕坐标，先把头部滚进视野。这时思考块刚被点过，焦点在消息区里，
        # 点完要把焦点交还输入框。
        check(
            all(not item._show_output for item in tool_cards)
            and all(
                item._output is None or str(item._output.styles.display) == "none"
                for item in tool_cards
            ),
            "工具输入输出默认收起",
        )
        card.set_output_visible(True)
        await pilot.pause()
        window = pane.region
        card.scroll_visible(animate=False)
        await pilot.pause()
        for _ in range(5):
            card_header = card._header.region
            if window.y <= card_header.y and card_header.bottom <= window.y + window.height:
                break
            pane.scroll_relative(y=card_header.y - window.y - 1, animate=False)
            await pilot.pause()
        card_header = card._header.region
        check(
            card_header.height > 0
            and window.y <= card_header.y
            and card_header.bottom <= window.y + window.height,
            f"工具卡头部整行都在可视区里：头部 {card_header}，消息区 {window}",
        )
        await pilot.click(card._header)
        await pilot.pause()
        check(str(card._output.styles.display) == "none", "点卡片把这条输出收起")
        check("▸" in str(card._header.render()), f"收起后头部标记换成 ▸：{card._header.render()!r}")
        await pilot.click(card._header)
        await pilot.pause()
        check(str(card._output.styles.display) == "block", "再点一下把这条输出展开")
        check("▾" in str(card._header.render()), f"展开后头部标记换成 ▾：{card._header.render()!r}")

        # 焦点进出消息区时只该重算消息区自己。Textual 的 `Widget.watch_has_focus` 走
        # `App.update_styles(self)`，把整棵子树都放进重算名单；消息区里每一段正文与每一张卡
        # 各自还有子树，一段会话下来是几千个组件（实测 296 条消息、4435 个组件时一次 2.6 到
        # 3.9 秒），而消息区点一下就获得焦点、点回输入框又失去焦点。样式表里没有一条规则靠
        # 焦点取值，所以只该重算它自己。
        sizes: list[int] = []
        original_update_nodes = Stylesheet.update_nodes

        def recording_update_nodes(stylesheet, nodes, animate=False):
            batch = list(nodes)
            sizes.append(len(batch))
            return original_update_nodes(stylesheet, batch, animate=animate)

        editor.focus_input()
        await pilot.pause()
        sizes.clear()
        Stylesheet.update_nodes = recording_update_nodes
        try:
            pane.focus()
            await pilot.pause()
        finally:
            Stylesheet.update_nodes = original_update_nodes
        check(sizes, "消息区获得焦点时确实重算了一次样式")
        check(
            max(sizes) <= 50,
            f"消息区获得焦点只重算它自己，不重算整棵子树：每次重算的组件数 {sizes}",
        )
        editor.focus_input()
        await pilot.pause()

        # `/thinking` 是唯一一条既接上了处理函数、又没有别处会顺带执行的命令。
        thinking_view = reasoning_views[0]
        check(str(thinking_view.styles.display) == "block", "开关打开时思考块显示在画面上")
        app.execute_command("thinking")
        await pilot.pause()
        check(not app.session_manager.show_thinking, "/thinking 关掉思考块开关")
        check(
            str(thinking_view.styles.display) == "none",
            f"/thinking 之后思考块从画面消失：display={thinking_view.styles.display}",
        )
        app.execute_command("thinking")
        await pilot.pause()
        check(app.session_manager.show_thinking, "/thinking 再执行一次打开开关")
        check(str(thinking_view.styles.display) == "block", "/thinking 之后思考块回到画面")

        await type_text(pilot, "/help")
        check(editor.mode == "command", "/ 开头进入命令模式")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(app.screen, HelpScreen), "/help 打开帮助界面")
        keys_help = str(app.screen.query_one("#help-keys").content)
        check(
            "ctrl+p" in keys_help and "ctrl+c" in keys_help and "escape" in keys_help,
            f"帮助界面列出聊天界面的快捷键：{keys_help.splitlines()[:5]}",
        )
        check(
            "ctrl+x" not in keys_help,
            f"帮助界面不再列出前导键：{keys_help.splitlines()[:5]}",
        )
        check(
            "/sidebar" in str(app.screen.query_one("#help-commands").content),
            "帮助界面列出全部斜杠命令",
        )
        home_help = str(app.screen.query_one("#help-home").content)
        check("ctrl+p" in home_help and "tab" in home_help, "帮助界面单列启动界面的快捷键")
        check("ctrl+c" in home_help, "启动界面的退出键也在这一列")
        check(
            app.screen.query_one("#help-keys").region.y
            < app.screen.query_one("#help-home").region.y,
            "从聊天界面打开帮助时聊天界面那一段排在前",
        )
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "escape 关闭帮助界面")

        # 主控角色没有 bash；直接命令模式改用一个具备 bash 的通用 worker 会话验收，
        # 仍按原断言核对真实命令输出。
        app.session_manager.current.agent_role = "worker"
        await type_text(pilot, "!echo hi")
        check(editor.mode == "bash", "! 开头进入 bash 模式")
        await pilot.press("enter")
        await wait_idle(app, pilot)
        bash_message = app.session_manager.current.messages[-1]
        bash_tools = [part for part in bash_message.parts if part.type is PartType.TOOL]
        check(
            bool(bash_tools) and TOOL_OUTPUT in bash_tools[0].tool_output,
            "bash 模式写入工具输出",
        )

        # 历史翻阅：提交过的内容会进 history，ctrl+up / ctrl+down 在它上面移动。
        editor.text = ""
        check(len(editor.history) >= 2, f"历史里至少两条才验证得了来回翻阅：{len(editor.history)}")
        await pilot.press("ctrl+up")
        await pilot.pause()
        check(editor.text == editor.history[-1], "ctrl+up 取回最近一条输入")
        await pilot.press("ctrl+up")
        await pilot.pause()
        check(editor.text == editor.history[-2], "再按一次取回更早的一条")
        await pilot.press("ctrl+down")
        await pilot.pause()
        check(editor.text == editor.history[-1], "ctrl+down 回到后一条")
        editor.text = ""

        await pilot.press("ctrl+p")
        await pilot.pause()
        check(isinstance(app.screen, CommandPalette), "ctrl+p 打开命令面板")
        await type_text(pilot, "model")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "escape 关闭命令面板")

        # 面板里移动高亮再回车执行：这一段接线（move / execute / 回调）在别处都没走过。
        await pilot.press("ctrl+p")
        await pilot.pause()
        palette = app.screen
        check(isinstance(palette, CommandPalette), "再次打开命令面板")
        total_commands = len(palette.registry.all())
        listed = len(palette._results)
        check(
            listed > 1,
            f"打开时列出多条命令，才验得了高亮移动：列了 {listed} 条（注册表共 {total_commands} 条）",
        )
        first_index = palette.query_one("#palette-list", ListView).index
        await pilot.press("down")
        await pilot.pause()
        moved_index = palette.query_one("#palette-list", ListView).index
        check(
            moved_index == (first_index or 0) + 1,
            f"down 把高亮往后挪一格：{first_index} -> {moved_index}",
        )
        await pilot.press("up")
        await pilot.pause()
        check(
            palette.query_one("#palette-list", ListView).index == first_index,
            "up 把高亮挪回原来那一格",
        )

        await type_text(pilot, "thinking")
        await pilot.pause()
        names = [command.name for command in palette._results]
        check(
            0 < len(names) < total_commands,
            f"输入之后候选被筛过：注册表 {total_commands} 条，筛完 {len(names)} 条 {names}",
        )
        check(
            bool(names) and names[0] == "thinking",
            f"输入 thinking 之后它排在第一条：{names}",
        )
        thinking_before = app.session_manager.show_thinking
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "面板里执行完命令之后回到聊天界面")
        check(
            app.session_manager.show_thinking is not thinking_before,
            f"面板里选中的命令真的执行了：thinking 之后开关从 {thinking_before} 变成 "
            f"{app.session_manager.show_thinking}",
        )
        app.execute_command("thinking")
        await pilot.pause()
        check(
            app.session_manager.show_thinking is thinking_before,
            "把思考块开关恢复成原样，后面几条检查不受影响",
        )

        await type_text(pilot, "/themes")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(app.screen, ThemeSelectorScreen), "/themes 打开主题选择器")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "escape 关闭主题选择器")
        check(editor.text == "", "提交命令之后输入框清空")

        await type_text(pilot, "@app")
        await pilot.pause()
        check(editor.file_popup.is_open, "输入 @ 触发文件补全")
        check(bool(editor.file_popup.visible_items), "文件补全给出候选")
        # 候选按匹配程度排，头一个是谁随仓库里有什么文件而变，这里不假定某一个路径，
        # 记下真的采纳了哪一个，后面按它断言。
        accepted = editor.file_popup.current()
        check(bool(accepted), f"补全弹窗上有高亮候选：{accepted}")
        await pilot.press("enter")
        await pilot.pause()
        check("@" in editor.text, "enter 采纳文件补全候选")
        check(not editor.file_popup.is_open, "采纳后关闭文件补全")
        await pilot.press("enter")
        await wait_idle(app, pilot)
        user_parts = [
            part
            for message in app.session_manager.current.messages
            if message.role == "user"
            for part in message.parts
            if part.type is PartType.FILE
        ]
        check(bool(user_parts), "引用的文件写入 File Part")
        check(
            any(str(part.file_path).endswith(str(accepted)) for part in user_parts),
            f"引用的是采纳的那一个：{accepted}，实际 {[part.file_path for part in user_parts]}",
        )

        await type_text(pilot, "@app")
        await pilot.pause()
        check(editor.file_popup.is_open, "再次输入 @ 重新打开文件补全")
        await pilot.press("escape")
        await pilot.pause()
        check(not editor.file_popup.is_open, "escape 关闭文件补全")
        editor.text = ""

        # 候选多于一屏（弹窗一次只显示 6 行）时要一直能看到高亮在哪一项。
        # 只画前 6 个候选、标记又拿绝对下标去比，下移到第 7 个之后标记会整行消失，
        # 而回车仍然会插入那个看不见的候选。
        await pilot.press("@")
        await pilot.pause()
        popup = editor.file_popup
        popup_items = popup.visible_items
        check(len(popup_items) > 6, f"候选要多于一屏才验证得了高亮跟随：{len(popup_items)}")
        marks = []
        for _ in range(len(popup_items)):
            body = str(popup.query_one(".ac-body").content)
            marked = [
                line.strip() for line in body.splitlines() if line.strip().startswith("▸")
            ]
            marks.append((popup.current() in marked[0]) if len(marked) == 1 else False)
            await pilot.press("down")
            await pilot.pause()
        bad = [position for position, ok in enumerate(marks) if not ok]
        check(not bad, f"每个下标都有一行高亮且与选中项一致，异常下标：{bad}")
        await pilot.press("up")
        await pilot.pause()
        body = str(popup.query_one(".ac-body").content)
        marked = [line.strip() for line in body.splitlines() if line.strip().startswith("▸")]
        check(
            len(marked) == 1 and popup.current() in marked[0],
            "上移一格（会绕到最后一项）后高亮仍然可见",
        )
        await pilot.press("escape")
        await pilot.pause()
        editor.text = ""

        await pilot.press("tab")
        await pilot.pause()
        check(editor.agent_popup.is_open, "tab 打开 Agent 补全")
        await pilot.press("enter")
        await pilot.pause()
        check(app.session_manager.current.agent_name in ("Build", "Plan"), "enter 切换 Agent")

        # 焦点在消息区里时 EditorPane 的 tab 绑定不在按键链上，由屏幕那一条接住再转给编辑器。
        # 两条路都写在代码里，实际走到哪一条只能实测。
        editor.agent_popup.hide()
        await pilot.pause()
        pane.focus()
        await pilot.pause()
        check(app.focused is pane, f"焦点已经移到消息区：{app.focused!r}")
        await pilot.press("tab")
        await pilot.pause()
        check(editor.agent_popup.is_open, "焦点不在编辑器里时 tab 仍然打开 Agent 补全")
        # 焦点在消息区时编辑器不在按键链上，它的 escape 也轮不到，所以先把焦点交回去再关。
        editor.focus_input()
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        check(not editor.agent_popup.is_open, "焦点回到编辑器后 escape 关掉 Agent 补全")

        # 输入区块与消息区之间靠明度差分开，不画上界线：横贯屏幕的一条线拿不到信息，
        # 而它常驻在整屏最显眼的位置上。
        check(
            editor.styles.border_top[0] in ("", "none"),
            f"输入区块不画上界线：{editor.styles.border_top}",
        )

        # 斜杠命令补全：打一个 / 就把全部命令列出来，接着打字按名字筛，上下键挪高亮，
        # 回车采纳。这份清单原先只有 ctrl+p 命令面板与帮助界面里有，输入框里看不到。
        await type_text(pilot, "/")
        await pilot.pause()
        popup = editor.command_popup
        check(popup.is_open, "输入 / 打开命令补全")
        listed = len(popup.commands)
        total = len(app.command_registry.all())
        check(listed == total, f"打一个 / 列出全部命令：列了 {listed} 条，注册表 {total} 条")
        check(
            bool(popup.visible_items) and popup.visible_items[0].startswith("/agents"),
            f"候选按命令名排序，头一条是 /agents：{popup.visible_items[:2]}",
        )
        await type_text(pilot, "hel")
        await pilot.pause()
        names = [command.name for command in popup.commands]
        check(bool(names) and names[0] == "help", f"接着打字只留下匹配的命令：{names}")
        check(len(names) < total, f"筛完之后少于全部：{len(names)} / {total}")
        first_index = popup.index
        await pilot.press("down")
        await pilot.pause()
        check(
            popup.index == (first_index + 1) % len(names),
            f"down 把高亮往后挪一格：{first_index} -> {popup.index}",
        )
        await pilot.press("up")
        await pilot.pause()
        check(popup.index == first_index, "up 把高亮挪回原来那一格")
        await pilot.press("enter")
        await pilot.pause()
        check(editor.text == "/help", f"回车采纳高亮的命令名：{editor.text!r}")
        check(not popup.is_open, "命令名打全之后补全收起（不然回车永远只采纳候选）")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(app.screen, HelpScreen), "再按一次回车执行补出来的命令")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "escape 关闭帮助界面")

        await type_text(pilot, "/")
        await pilot.pause()
        check(popup.is_open, "再次输入 / 重新打开命令补全")
        await pilot.press("escape")
        await pilot.pause()
        check(not popup.is_open, "escape 关闭命令补全")
        editor.text = ""
        await pilot.pause()

        # /details：展开或收起当前（最后一个）主题的全部工具输出。
        # 全局开关没有了：展开范围就是眼前这一段，下次打开会话也不再是全展开。
        check(not any(card._show_output for card in pane.query(ToolCard)), "工具卡默认收起")
        await type_text(pilot, "/details")
        await pilot.press("enter")
        await pilot.pause()
        opened = [card for card in pane.query(ToolCard) if card._show_output]
        check(bool(opened), "/details 展开当前主题的工具卡")
        check(
            str(opened[0].query_one(".tool-output").styles.display) == "block",
            f"展开的卡片把输出画出来：{opened[0].query_one('.tool-output').styles.display}",
        )
        await type_text(pilot, "/details")
        await pilot.press("enter")
        await pilot.pause()
        check(
            not any(card._show_output for card in pane.query(ToolCard)),
            "再执行一次把当前主题的工具卡收回去",
        )

        panel = chat.query_one(SidePanel)
        pane_width = pane.region.width
        check(not panel.has_class("-visible"), "上下文侧栏默认隐藏")
        # 侧栏关着的时候底下两份清单（引用文件、工具调用）要把会话里全部 Part 走一遍，
        # 算出来只会写进一个不显示的组件，所以整块跳过。
        check(
            panel._written == {},
            f"侧栏关着时不计算内容：{sorted(panel._written)}",
        )
        # 侧栏开关在底部状态栏最右端。开关必须能点——
        # /sidebar 是一条要记住的命令，而折叠侧栏是随时会做一下的动作。
        toggle = chat.query_one("#side-toggle")
        check("侧栏" in str(toggle.render()), f"侧栏关着时开关写「侧栏」：{toggle.render()}")
        await pilot.click(toggle)
        await pilot.pause()
        check(panel.has_class("-visible"), "点开关打开侧栏")
        check("收起" in str(toggle.render()), f"侧栏开着时开关写「收起」：{toggle.render()}")
        check(pane.region.width == pane_width - 31, "点开关打开时消息区让出侧栏与界线")
        await pilot.click(toggle)
        await pilot.pause()
        check(not panel.has_class("-visible"), "再点一下把侧栏收起来")
        check("侧栏" in str(toggle.render()), f"收起后开关回到「侧栏」：{toggle.render()}")
        check(pane.region.width == pane_width, "收起后消息区恢复原宽")
        await type_text(pilot, "/sidebar")
        await pilot.press("enter")
        await pilot.pause()
        check(panel.has_class("-visible"), "/sidebar 打开上下文侧栏")
        check(
            "收起" in str(toggle.render()),
            f"/sidebar 打开之后开关的字也跟着变（两条路要一致）：{toggle.render()}",
        )
        check(str(panel.styles.display) == "block", "侧栏打开后参与布局")
        check(panel.region.width == 30, "侧栏宽 30 列")
        check(panel.region.right == app.size.width, "侧栏贴在屏幕右边缘")
        check(pane.region.width == pane_width - 31, "消息区让出侧栏与界线的宽度")
        check(
            len(chat.query("#side-session")) == 0,
            "侧栏不重复显示会话标题（它已经在底部状态栏最左端）",
        )
        check(
            "#side-stats" in panel._written,
            f"打开侧栏时把用量补齐：{sorted(panel._written)}",
        )
        check(
            len(panel.query("#side-meta")) == 0,
            "侧栏不再重复显示模型与 Agent（那一对已经在输入框下方的状态行上）",
        )
        side_lines = rendered_lines(panel)
        check(
            not any(app.current_model_label in line for line in side_lines),
            f"侧栏画出来的文字里没有模型名：{side_lines}",
        )
        session_now = app.session_manager.current
        check(
            f"{len(session_now.messages)} 条消息" in str(chat.query_one("#side-stats").content),
            "侧栏用量行按当前会话的消息条数统计",
        )
        research = session_now.task_state
        research_visible = bool(research.goal or research.constraints or research.done or research.todo or research.blockers or research.hypotheses or research.completed)
        check(panel.query_one("#side-research").display == research_visible, "研究进展按真实任务状态显示")
        # Pure projection: display genuine recorded state, not a model-generated verdict.
        inspector_session = Session.from_dict(session_now.to_dict())
        inspector_session.task_state.hypotheses = [
            Hypothesis(id="hyp#1", claim="old result", status="refuted", result_ref="artifact#8"),
            Hypothesis(
                id="hyp#2",
                claim="active claim",
                mechanism="shared pocket recognition",
                evidence="Prior enrichment in round 2",
                test="compare A and B",
                expected="A outperforms B",
                discriminator="A binds in competition while B does not",
                evidence_refs=["artifact#2"],
                origin_refs=["mechanism_report#1"],
                revision_of="hyp#0",
                created_at=time.time(),
            ),
            Hypothesis(id="hyp#3", claim="new result", status="supported", result_ref="artifact#9"),
        ]
        inspector_text = research_summary(inspector_session, 28)
        inspector_rich = research_rich_text(inspector_session, 28)
        check(inspector_rich.plain == inspector_text and bool(inspector_rich.spans), "科研检查器使用语义着色且保持纯文本内容一致")
        check("hyp#2" in inspector_text and "hyp#3" in inspector_text, "检查器优先未检验假设并保留最新结论")
        check("artifact#2" in inspector_text and "artifact#9" in inspector_text, "检查器显示登记的证据和结果引用")
        check("另有 1 条假设" in inspector_text and "hyp#1" not in inspector_text, "检查器限制摘要条数")
        check(all(cell_len(line) <= 28 for line in inspector_text.splitlines()), "检查器按终端显示格截断")
        inspector_full = research_rich_text(inspector_session, 28, expanded=True)
        check(
            all(token in inspector_full.plain for token in ("已有证据", "判别标准", "来源", "修订自", "创建时间")),
            "展开视图呈现完整假设证据链与来源信息",
        )
        panel.update_context(inspector_session)
        await pilot.pause()
        research_title = panel.query_one("#side-research-title")
        await pilot.click(research_title)
        await pilot.pause()
        check(panel._research_expanded, "点击研究进展标题展开假设详情")
        check(
            "Prior enrichment in round 2" in str(panel.query_one("#side-research").render()),
            "展开后的侧栏显示完整证据描述",
        )
        await pilot.click(research_title)
        await pilot.pause()
        check(not panel._research_expanded, "再次点击研究进展标题收起假设详情")

        stats_now = str(chat.query_one("#side-stats").content)
        check(
            "缓存命中" in stats_now and "未命中" in stats_now and "输出" in stats_now,
            f"侧栏把累计用量分成命中、未命中与输出：{stats_now}",
        )
        # 产物排在第一位：这一栏最常被打开的时刻是「这一段做出了什么」。
        # 这一轮的工具没有登记产物，列表应给一条不能选的提示，而不是空白。
        artifacts = chat.query_one("#side-artifacts", SideOptionList)
        labels = [str(option.prompt) for option in artifacts.options]
        check(labels == ["还没有产物"], f"没有产物时给一行提示：{labels}")
        children = list(panel.children)
        check(
            children.index(artifacts)
            < children.index(panel.query_one("#side-agents-title")),
            "产物排在子 agent 上面",
        )
        await type_text(pilot, "/sidebar")
        await pilot.press("enter")
        await pilot.pause()
        check(not panel.has_class("-visible"), "/sidebar 关闭上下文侧栏")
        check(
            "侧栏" in str(toggle.render()),
            f"/sidebar 关闭之后开关的字也跟着变：{toggle.render()}",
        )
        check(pane.region.width == pane_width, "关闭侧栏后消息区恢复原宽")
        check(
            "上下文侧栏：隐藏" in latest_toast(app),
            f"切换侧栏给出提示：{latest_toast(app)}",
        )

        app.execute_command("compact")
        await pilot.pause()
        check(bool(app.screen.query(".toast")), "压缩命令给出提示")
        check("尚未接入" not in latest_toast(app), f"压缩已经接上：{latest_toast(app)}")

        # 快捷键那一层不再挂着命令：包里不该再有按键去触发某一条命令，
        # 命令全靠 /名字 与 ctrl+p 面板这两条路。
        check(
            not [name for name in dir(ChatScreen) if name.startswith("action_leader_")],
            f"聊天界面上不再有前导键动作：{[name for name in dir(ChatScreen) if name.startswith('action_leader_')]}",
        )
        chat_keys = {entry.key for entry in ChatScreen.BINDINGS}
        check(
            chat_keys == {"ctrl+p", "ctrl+c", "tab"},
            f"聊天界面只留三个快捷键：{sorted(chat_keys)}",
        )

        await type_text(pilot, "/connect")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(app.screen, MessageScreen), "/connect 打开提供商信息弹窗")
        shown = " ".join(
            str(getattr(node, "renderable", node.render()))
            for node in app.screen.query(".message-line")
        )
        check(app.agent.config.base_url in shown, f"弹窗里写着当前接口地址：{shown[:80]}")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "关掉提供商信息弹窗后回到聊天界面")

        log_path = app.trace.current_path()
        app.execute_command("log")
        await pilot.pause()
        check(isinstance(app.screen, MessageScreen), "/log 打开事件日志弹窗")
        shown_log = " ".join(
            str(getattr(node, "renderable", node.render()))
            for node in app.screen.query(".message-line")
        )
        check(str(log_path) in shown_log, f"弹窗里写着日志文件路径：{shown_log[:90]}")
        check(log_path.is_file(), "日志文件已经存在")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "关掉事件日志弹窗后回到聊天界面")

        # 记忆命令：/remember 写、/forget 删、/memory 列。
        # 三条都往项目根下的 .vsmemory 写，这里把记忆目录换到 .probe 下，
        # 免得跑一次测试就把仓库根写脏；跑完删掉。
        mem_fixture = ROOT / ".probe" / "smoke_memory"
        shutil.rmtree(mem_fixture, ignore_errors=True)
        mem_fixture.mkdir(parents=True, exist_ok=True)
        app._memory = MemoryStore(mem_fixture)

        app.execute_command("memory")
        await pilot.pause()
        check(
            "还是空的" in latest_toast(app),
            f"没有记忆时 /memory 给一句提示：{latest_toast(app)}",
        )

        app.execute_command("remember 受体结构在 receptor.pdb")
        await pilot.pause()
        check("已记住" in latest_toast(app), f"/remember 写入一条：{latest_toast(app)}")
        check(app._memory.entries_path.is_file(), "/remember 之后条目文件已写出")
        check(
            app._memory.memory_path.is_file()
            and "受体结构在 receptor.pdb" in app._memory.memory_path.read_text(encoding="utf-8"),
            "给人看的 memory.md 也写出来，正文在里面",
        )

        app.execute_command("remember")
        await pilot.pause()
        check(
            "用法" in latest_toast(app),
            f"/remember 不带参数给用法提示：{latest_toast(app)}",
        )

        app.execute_command("memory")
        await pilot.pause()
        check(isinstance(app.screen, MessageScreen), "/memory 打开记忆弹窗")
        listed = " ".join(
            str(getattr(node, "renderable", node.render()))
            for node in app.screen.query(".message-line")
        )
        check("受体结构在 receptor.pdb" in listed, f"弹窗里列出这条记忆：{listed[:90]}")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "关掉记忆弹窗后回到聊天界面")

        # 关键词只命中一条时直接删掉。
        app.execute_command("remember 配体库在 ligands.sdf")
        await pilot.pause()
        app.execute_command("forget 配体")
        await pilot.pause()
        check("已删除" in latest_toast(app), f"/forget 用关键词删一条：{latest_toast(app)}")

        app.execute_command("forget 查无此物")
        await pilot.pause()
        check(
            "没有匹配" in latest_toast(app),
            f"/forget 没命中时给提示：{latest_toast(app)}",
        )

        app.execute_command("forget")
        await pilot.pause()
        check("用法" in latest_toast(app), f"/forget 不带参数给用法提示：{latest_toast(app)}")

        # 清到零，后面数「多条命中」才数得准。
        for entry_id in list(app._memory.entries):
            app.execute_command(f"forget {entry_id}")
            await pilot.pause()
        app.execute_command("memory")
        await pilot.pause()
        check("还是空的" in latest_toast(app), f"删完 /memory 又空了：{latest_toast(app)}")

        # 关键词命中多条时不猜，列出来让人用编号指定，不擅自删。
        app.execute_command("remember 甲受体在 a.pdb")
        await pilot.pause()
        app.execute_command("remember 乙受体在 b.pdb")
        await pilot.pause()
        before = len(app._memory.entries)
        check(before == 2, f"这时有两条记忆：{before}")
        app.execute_command("forget 受体")
        await pilot.pause()
        check(
            isinstance(app.screen, MessageScreen),
            "关键词命中多条时列出候选，而不是随便删一条",
        )
        check(len(app._memory.entries) == before, "列出候选时一条都没删")
        await pilot.press("escape")
        await pilot.pause()

        # 用编号删：编号就是 /memory 里那一行开头的那个。
        numbered = list(app._memory.entries)
        app.execute_command(f"forget {numbered[0]}")
        await pilot.pause()
        check("已删除" in latest_toast(app), f"/forget 用编号删：{latest_toast(app)}")
        check(
            numbered[0] not in app._memory.entries and len(app._memory.entries) == 1,
            "编号删除只删掉指定的那一条",
        )

        shutil.rmtree(mem_fixture, ignore_errors=True)

        # 任务状态命令：/task 看、/task <字段> <内容> 加、/task clear 清。
        # 写的是当前会话的 task_state，随状态文件写盘，所以这里只看内存与提示。
        state = app.session_manager.current.task_state
        app.execute_command("task")
        await pilot.pause()
        check(
            "还没有任务状态" in latest_toast(app),
            f"没有任务状态时 /task 给一句提示：{latest_toast(app)}",
        )

        app.execute_command("task goal 对 EGFR 做一轮虚拟筛选")
        await pilot.pause()
        check("已更新" in latest_toast(app), f"/task 设目标：{latest_toast(app)}")
        check(state.goal == "对 EGFR 做一轮虚拟筛选", "目标写进了当前会话的任务状态")

        app.execute_command("task constraint 受体必须用 4.2 的晶体结构")
        await pilot.pause()
        app.execute_command("task constraint 打分用 Vina，不要用 Vinardo")
        await pilot.pause()
        check(len(state.constraints) == 2, f"约束逐条追加：{state.constraints}")
        app.execute_command("task constraint 打分用 Vina，不要用 Vinardo")
        await pilot.pause()
        check(
            len(state.constraints) == 2 and "没有变化" in latest_toast(app),
            f"同一条约束不重复加：{state.constraints} / {latest_toast(app)}",
        )

        app.execute_command("task todo 生成配体库并粗筛")
        await pilot.pause()
        check(state.todo == ["生成配体库并粗筛"], "待办也加得进去")

        # 查看：非空时开弹窗，内容在里面。
        app.execute_command("task")
        await pilot.pause()
        check(isinstance(app.screen, MessageScreen), "/task 非空时打开任务状态弹窗")
        shown = " ".join(
            str(getattr(node, "renderable", node.render()))
            for node in app.screen.query(".message-line")
        )
        check("对 EGFR 做一轮虚拟筛选" in shown, f"弹窗里列出目标：{shown[:90]}")
        check("受体必须用 4.2 的晶体结构" in shown, "弹窗里列出约束")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "关掉任务状态弹窗后回到聊天界面")

        # 字段名写错与内容为空都不改东西，只给提示。
        snapshot = state.to_dict()
        app.execute_command("task goalx 随便写点")
        await pilot.pause()
        check("可用字段" in latest_toast(app), f"/task 字段名写错时列出可用字段：{latest_toast(app)}")
        app.execute_command("task goal")
        await pilot.pause()
        check("内容不能为空" in latest_toast(app), f"/task 内容为空时给提示：{latest_toast(app)}")
        check(state.to_dict() == snapshot, "这两种情况都没有改到任务状态")

        app.execute_command("task clear")
        await pilot.pause()
        check("已清空" in latest_toast(app), f"/task clear 清空：{latest_toast(app)}")
        check(state.is_empty(), "清空之后任务状态是空的")
        app.execute_command("task clear")
        await pilot.pause()
        check("本来就是空的" in latest_toast(app), f"再清一次给另一句提示：{latest_toast(app)}")

        unresolved = [
            f"{cls.__name__}.{key} -> action_{action}"
            for cls, key, action in declared_bindings()
            if not action_exists(cls, action)
        ]
        check(not unresolved, f"每条按键绑定都有对应的动作方法，未对应上方法的：{unresolved}")

        # 帮助界面那两列快捷键是手写的表，容易与真实绑定走散：改了绑定，帮助界面还印着旧键。
        # 两边逐个对比，任何一边多了或少了都会当场失败。
        for cls, table, label in [
            (ChatScreen, app.keybind_manager.direct_bindings, "聊天界面"),
            (HomeScreen, app.keybind_manager.home_bindings, "启动界面"),
        ]:
            real = {(entry[0] if isinstance(entry, tuple) else entry.key) for entry in cls.BINDINGS}
            # 上下键与 esc 只在命令补全弹窗开着时才归弹窗，不进帮助界面那张快捷键表；
            # esc 中断同样绑在输入框那一层（`EditorPane`），帮助界面仍要把它列出来，
            # 所以这一边减掉、那一边留着单独断言。
            real -= CONTEXTUAL_KEYS
            listed = set(table) - CONTEXTUAL_KEYS
            check(
                real == listed,
                f"帮助界面为{label}列出的按键与真实绑定一致，差异：{sorted(listed ^ real)}",
            )
            if cls is ChatScreen:
                check("escape" in table, f"帮助界面列出 esc 中断：{sorted(table)}")

        # 每种 Part 都要归入一条渲染路径。多出一种类型而没决定它怎么渲染，界面会把内容整个吞掉。
        routed = set(SIMPLE_PART_TYPES) | {
            PartType.TEXT,
            PartType.REASONING,
            PartType.TOOL,
            PartType.PATCH,
            PartType.ERROR,
            PartType.SAR,
        }
        unrouted = sorted(item.value for item in set(PartType) - routed)
        check(not unrouted, f"每种 Part 都归入了渲染路径，未归入的：{unrouted}")

        blank = [
            part_type.value
            for part_type in SIMPLE_PART_TYPES
            if not SimplePartView.render_part_text(PART_SAMPLES[part_type]).strip()
        ]
        check(not blank, f"每种 Part 都渲染出内容，渲染为空的：{blank}")
        check(
            "vsagent/app.py" in SimplePartView.render_part_text(PART_SAMPLES[PartType.FILE]),
            "文件引用渲染成引用卡",
        )
        # 补丁那行的增删行数必须来自 Part 自己的字段，渲染层不能自己编一个常量：
        # 编出来的数字不会随补丁变化，接上真后端之后还会继续显示同一个错数。
        stat_part = Part(type=PartType.PATCH, text="a.py", patch_added=7, patch_removed=2)
        check("(+7 -2)" in SimplePartView.render_part_text(stat_part), "补丁统计读的是 Part 字段")
        check(
            "(" not in SimplePartView.render_part_text(Part(type=PartType.PATCH, text="a.py")),
            "没有增删行数的补丁不显示统计",
        )
        restored = Part.from_dict(stat_part.to_dict())
        check(
            (restored.patch_added, restored.patch_removed) == (7, 2),
            "补丁统计随会话一起存取",
        )

        # 文件补全要跳过生成目录。造一棵自己的小目录树，免得这条检查随仓库里有什么而变。
        # 这棵树建好就不再删：刚建出来的目录马上删除，会被杀毒软件的实时扫描占住，
        # 删除随机失败，检查就变成看运气了。留在 .probe 下，既在忽略名单里也在 gitignore 里。
        fixture = ROOT / ".probe" / "search_fixture"
        (fixture / "src").mkdir(parents=True, exist_ok=True)
        (fixture / "src" / "keep_me.py").write_text("x", encoding="utf-8")
        for ignored in ("build", ".venv", "dist"):
            (fixture / ignored).mkdir(exist_ok=True)
            (fixture / ignored / "generated.py").write_text("x", encoding="utf-8")
        check({".probe", "build", "dist"} <= set(IGNORED_DIRS), "生成目录在补全的忽略名单里")
        planted = [path.relative_to(fixture).as_posix() for path in fixture.rglob("generated.py")]
        check(len(planted) == 3, f"三个忽略目录里各有一个文件，才有得跳：{sorted(planted)}")
        found = search_files(fixture, "")
        check("src/keep_me.py" in found, "正常目录里的文件出现在候选里")
        skipped = sorted(item for item in found if item.endswith("generated.py"))
        check(not skipped, f"忽略目录里的文件不进候选：{skipped}")
        check(
            search_files(fixture, "keep_me") == ["src/keep_me.py"],
            "按名字能搜到正常目录里的文件",
        )

        before = len(app.session_manager.current.messages)
        check(before > 0, f"要撤销就得先有消息：{before} 条")
        await type_text(pilot, "/undo")
        await pilot.press("enter")
        await pilot.pause()
        undone = len(app.session_manager.current.messages)
        check(
            undone == before - 1,
            f"/undo 撤销最后一条消息：撤销前 {before} 条，撤销后 {undone} 条，"
            f"最近的提示是{latest_toast(app)}",
        )
        # 撤销只改内存里的消息表，要当场写盘，否则退出前磁盘那一份还是旧的。
        # 这一步必须紧接撤销之后：后面那次重做会写盘，把漏掉的写盘盖过去。
        check(
            shape_of(state_on_disk()) == shape_of(app.session_manager),
            f"撤销立刻写进状态文件：磁盘 {shape_of(state_on_disk())}，"
            f"内存 {shape_of(app.session_manager)}",
        )
        await type_text(pilot, "/redo")
        await pilot.press("enter")
        await pilot.pause()
        redone = len(app.session_manager.current.messages)
        check(
            redone == before,
            f"/redo 恢复被撤销的消息：恢复前 {undone} 条，恢复后 {redone} 条，"
            f"最近的提示是{latest_toast(app)}",
        )
        check(
            shape_of(state_on_disk()) == shape_of(app.session_manager),
            f"重做立刻写进状态文件：磁盘 {shape_of(state_on_disk())}，"
            f"内存 {shape_of(app.session_manager)}",
        )

        app.execute_command("sessions")
        await pilot.pause()
        check(isinstance(app.screen, SessionPickerScreen), "/sessions 打开会话选择器")
        check(
            "共" in str(app.screen.query_one("#picker-title").render()),
            f"标题栏写着会话总数：{app.screen.query_one('#picker-title').render()}",
        )
        titles = app.screen.query(".session-row-title")
        check(
            len(titles) == len(app.session_manager.sessions),
            f"列表一行一个会话：{len(titles)} 行 / {len(app.session_manager.sessions)} 个",
        )
        check(
            len(app.screen.query(".session-row-title.-current")) == 1,
            "当前会话那一行带 ▸ 标记",
        )
        metas = [str(item.render()) for item in app.screen.query(".session-row-meta")]
        check(
            bool(metas) and all("条消息" in text for text in metas),
            f"每行元信息写着消息数：{metas[:2]}",
        )
        box = app.screen.query_one("#session-picker").region
        check(
            abs(box.x - (app.size.width - box.right)) <= 1,
            f"会话选择器在屏幕中间：左 {box.x} 右 {app.size.width - box.right}，"
            f"盒子 {box}，屏宽 {app.size.width}",
        )
        # 弹窗与聊天界面共用同一条灰阶：本体取分层底那一档，光标行抬一档灰。
        # 光标行原来是整行铺满主题的主色蓝，与「当前会话」那条蓝色标题撞在一起
        body_style = app.screen.query_one("#session-picker").styles
        check(
            body_style.background.rgb == tuple(bytes.fromhex(ui_palette.LAYER[1:]))
            and round(body_style.background.a, 2) == 0.92,
            f"弹窗本体取分层底：{body_style.background.hex} / {body_style.background.a}",
        )
        picked = app.screen.query("ListItem.-highlight").first()
        check(
            picked.styles.background.hex.lower() == ui_palette.LINE_SOFT.lower(),
            f"光标行取装饰线那一档灰：{picked.styles.background.hex}",
        )

        await pilot.press("r")
        await pilot.pause()
        check(isinstance(app.screen, RenameDialog), "r 打开重命名对话框")
        await type_text(pilot, "重命名测试")
        await pilot.press("enter")
        await pilot.pause()
        titles = [session.title for session in app.session_manager.list_sessions()]
        check(any("重命名测试" in title for title in titles), "重命名写入会话标题")
        disk_titles = [session.title for session in state_on_disk().list_sessions()]
        check(
            disk_titles == titles,
            f"重命名立刻写进状态文件：磁盘 {disk_titles}，内存 {titles}",
        )

        count_before = len(app.session_manager.sessions)
        await pilot.press("d")
        await pilot.pause()
        check(isinstance(app.screen, ConfirmDialog), "d 打开删除确认框")
        await pilot.press("n")
        await pilot.pause()
        check(len(app.session_manager.sessions) == count_before, "取消删除不改变会话数量")

        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "选择会话后回到 ChatScreen")

        # 切换会话会把消息区整个重建，视图是 `MessageView.compose` 里新建的。
        # 重建之后再对一次两张登记表，防止新视图进不了表、旧视图留在表里。
        rebuilt_reasoning = pane.query(ReasoningPartView)
        rebuilt_cards = pane.query(ToolCard)
        check(
            len(pane._reasoning_views) == len(rebuilt_reasoning),
            f"重建后思考块登记表仍然对得上：画面 {len(rebuilt_reasoning)}，登记 {len(pane._reasoning_views)}",
        )
        check(
            len(pane._tool_cards) == len(rebuilt_cards),
            f"重建后工具卡登记表仍然对得上：画面 {len(rebuilt_cards)}，登记 {len(pane._tool_cards)}",
        )
        # 重建出来的思考块没有后续的流式更新送来，正文必须先记在轻量状态里，
        # 展开时再建正文组件写出来。切换后选中哪个会话不一定带思考块，所以不要求
        # 这里非空。
        check(
            all(view._body is None for view in rebuilt_reasoning),
            "重建出来的折叠块也延迟建正文组件",
        )
        rebuilt_bodies = [view._latest_text for view in rebuilt_reasoning]
        check(
            all(body.strip() for body in rebuilt_bodies),
            f"重建出来的思考块展开不会是空白：{rebuilt_bodies[:2]}",
        )

        app.execute_command("model")
        await pilot.pause()
        check(isinstance(app.screen, ConnectionFormScreen), "/model 命令打开接口表单")
        box = app.screen.query_one("#connection-form")
        region = box.region
        check(
            2 * region.x + region.width == app.size.width,
            "接口表单在屏幕内水平居中",
        )
        check(
            abs(2 * region.y + region.height - app.size.height) <= 1,
            "接口表单在屏幕内垂直居中",
        )
        check(app.screen.styles.background.a < 1, "接口表单的遮罩带透明度")
        check(box.styles.background.a < 1, "接口表单弹窗本体带透明度")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "关闭接口表单后回到聊天界面")
        check(
            len(chat.query("#editor-model")) == 0,
            "换完模型之后输入框状态行上仍然没有模型名（只在底部状态栏那一处显示）",
        )

        app.execute_command("themes")
        await pilot.pause()
        theme_before = app.theme
        await pilot.press("down")
        await pilot.press("enter")
        await pilot.pause()
        check(app.theme != theme_before, "选择主题后应用新主题")

        app.show_diff()
        await pilot.pause()
        check(len(app.screen_stack) >= 3, "Diff 覆盖层可以打开")
        await pilot.press("escape")
        await pilot.pause()

        # 自带的样例 diff 只有十几行，放不满一屏，滚动键按下去画面不会动。
        # 换一段超过一屏的再看上下键，这两条断言才说明得了问题。
        long_diff = "\n".join(
            [
                "--- a/vsagent/app.py",
                "+++ b/vsagent/app.py",
                "@@ -1,3 +1,3 @@",
                *[f"+第 {index} 行新增的内容" for index in range(1, 80)],
            ]
        )
        app.show_diff(long_diff)
        await pilot.pause()
        overlay = app.screen.query_one("#diff-overlay")
        check(overlay.max_scroll_y > 0, f"这段 Diff 内容超过一屏：max={overlay.max_scroll_y}")
        await pilot.press("down")
        await pilot.pause()
        check(overlay.scroll_y == 1, f"Diff 覆盖层 down 往下滚一行：scroll_y={overlay.scroll_y}")
        await pilot.press("up")
        await pilot.pause()
        check(overlay.scroll_y == 0, f"Diff 覆盖层 up 滚回顶部：scroll_y={overlay.scroll_y}")
        await pilot.press("escape")
        await pilot.pause()

        app.show_toast("测试通知", "success")
        await pilot.pause()
        top = app.screen
        check(bool(top.query(".toast")), "toast 挂载成功")
        # 容器浮在界面上，宽度必须只到提示条那一块：铺满整行时它虽然看不见，却把底部
        # 那几行的点击全吃了，消息区底部的「有新内容」提示挂在同一个位置。
        rack = next(iter(app.screen.query(ToastRack)), None)
        widest = max(
            (toast.outer_size.width for toast in app.screen.query(ToastNotification)),
            default=0,
        )
        check(
            rack is not None and rack.region.width == widest < app.size.width,
            f"提示条容器只占最宽那条提示的那一块：容器 {rack.region.width if rack else 0} 列，"
            f"最宽一条 {widest} 列，屏幕 {app.size.width} 列",
        )
        await pilot.pause(3.3)
        check(not app.screen.query(".toast"), "toast 在 3 秒后移除")

        app.save_state()
        check(STATE_PATH.exists(), "状态写入 TOML 文件")

        export_target = ROOT / f"vsagent-export-{app.session_manager.current_session_id}.md"
        export_target.unlink(missing_ok=True)
        app.execute_command("export")
        await pilot.pause()
        check(export_target.exists(), "export 生成 Markdown 文件")
        exported = export_target.read_text(encoding="utf-8")
        check("## 你" in exported, "导出内容含 user 消息标题")
        check(REPLY_TEXT in exported, "导出内容含 assistant 正文")
        check("<details>" in exported, "导出内容把思考块折叠起来")
        check("工具 `read`" in exported, "导出内容含工具调用")
        check(READ_PREFIX in exported, "导出内容含工具输出")
        export_target.unlink()

        previous_visual_env = os.environ.get("VISUAL")
        previous_editor_env = os.environ.get("EDITOR")
        os.environ["EDITOR"] = "my-editor"
        os.environ.pop("VISUAL", None)
        check(resolve_editor() == "my-editor", "只有 EDITOR 时用它")
        os.environ["VISUAL"] = "my-visual"
        check(resolve_editor() == "my-visual", "VISUAL 比 EDITOR 优先")
        os.environ["VISUAL"] = "   "
        check(resolve_editor() == "my-editor", "VISUAL 只有空白时退回 EDITOR")
        os.environ.pop("VISUAL", None)
        if previous_visual_env is not None:
            os.environ["VISUAL"] = previous_visual_env
        if previous_editor_env is None:
            del os.environ["EDITOR"]
        else:
            os.environ["EDITOR"] = previous_editor_env

        # 编辑器命令行：编辑器自带的引号要去掉，路径里的空格要保住，两边各来一层。
        split_cases = [
            ("notepad", ["notepad"]),
            ("code --wait", ["code", "--wait"]),
            ("nvim -f", ["nvim", "-f"]),
            (
                '"C:\\Program Files\\Microsoft VS Code\\Code.exe" --wait',
                ["C:\\Program Files\\Microsoft VS Code\\Code.exe", "--wait"],
            ),
            ("'/usr/local/bin/my editor' -w", ["/usr/local/bin/my editor", "-w"]),
            ("  nano  ", ["nano"]),
        ]
        for spec, expected in split_cases:
            actual = split_editor_command(spec)
            check(actual == expected, f"分开 EDITOR={spec!r}：得到 {actual}，期望 {expected}")

        spaced_buffer = Path("C:/Users/me/.vsagent/editor-buffer.md")
        command_cases = [
            ("notepad", f'"notepad" "{spaced_buffer}"'),
            ("code --wait", f'"code" "--wait" "{spaced_buffer}"'),
            (
                '"C:\\Program Files\\Microsoft VS Code\\Code.exe" --wait',
                f'"C:\\Program Files\\Microsoft VS Code\\Code.exe" "--wait" "{spaced_buffer}"',
            ),
        ]
        for spec, expected in command_cases:
            actual = build_command(spec, spaced_buffer)
            check(actual == expected, f"拼 EDITOR={spec!r}：得到 {actual}，期望 {expected}")
            check(
                actual.count('""') == 0,
                f"拼出来的命令行没有贴在一起的两层引号：{actual}",
            )

        buffer_probe = ROOT / ".probe" / "editor_buffer_test.md"
        write_buffer(buffer_probe, "第一行\n第二行\n")
        check(read_buffer(buffer_probe) == "第一行\n第二行\n", "编辑器暂存文件往返一致")
        buffer_probe.write_bytes("第一行\r\n第二行\r".encode("utf-8"))
        check(
            read_buffer(buffer_probe) == "第一行\n第二行\n",
            f"读回暂存文件时换行统一成 \\n：{read_buffer(buffer_probe)!r}",
        )
        buffer_probe.unlink()

        check(
            editor_buffer_path() == Path.home() / ".vsagent" / "editor-buffer.md",
            f"暂存文件路径：{editor_buffer_path()}",
        )
        os.environ.pop("VISUAL", None)
        os.environ.pop("EDITOR", None)
        fallback = resolve_editor()
        expected_fallback = "notepad" if sys.platform == "win32" else None
        if expected_fallback is None:
            check(fallback in ("nano", "vi") or fallback is None, f"两个环境变量都没设时按平台找一个：{fallback}")
        else:
            check(fallback == expected_fallback, f"两个环境变量都没设时按平台找一个：{fallback}")

        # 用固定长度的路径，不用 ROOT：这条断言验的是「没超上界就原样返回」，
        # 拿 ROOT 会让它顺带断言 checkout 路径的长度，换个目录深一点就假失败。
        plain_path = Path("proj")
        check(
            shorten_path(plain_path) == str(plain_path),
            f"路径没超过上界时原样返回：{shorten_path(plain_path)}",
        )
        long_path = Path("D:/1Store/VSAgent/vsagent/widgets/messages_pane.py")
        shortened = shorten_path(long_path)
        check(len(shortened) == 28, f"路径过长时截到 28 个字符：{len(shortened)}")
        check(shortened == "…" + str(long_path)[-27:], f"截出来的样子：{shortened}")

        nowhere = ROOT / "no-such-directory-for-git"
        check(not nowhere.exists(), "拿一个确实不存在的目录去取 git 分支")
        check(git_branch(nowhere) == "-", f"目录不存在时返回 -：{git_branch(nowhere)}")

        check(format_tokens(0) == "0", f"个位数 token 原样显示：{format_tokens(0)}")
        check(format_tokens(999) == "999", f"不到一千时原样显示：{format_tokens(999)}")
        check(format_tokens(1000) == "1.0K", f"一千以上换成 K：{format_tokens(1000)}")
        check(format_tokens(2500) == "2.5K", f"2500 显示成 2.5K：{format_tokens(2500)}")
        check(format_tokens(1_000_000) == "1.0M", f"一百万以上换成 M：{format_tokens(1_000_000)}")
        check(format_tokens(2_500_000) == "2.5M", f"250 万显示成 2.5M：{format_tokens(2_500_000)}")

        registry = CommandRegistry()
        check(registry.get("/help") is not None and registry.get("/help").name == "help", "get 去掉前导斜杠")
        check(registry.get("quit") is not None and registry.get("quit").name == "exit", "get 认别名")
        check(registry.get("no-such-command") is None, "get 查不到时返回 None")
        check(registry.get("clear") is not None and registry.get("clear").name == "new", "get 认另一个别名")
        every_command = registry.all()
        check(
            all(command.display().startswith(f"/{command.name}") for command in every_command),
            "每条命令的展示文本以 /名字 开头（补全弹窗靠它回名字）",
        )
        check(
            len(registry.fuzzy_match("")) == min(12, len(every_command)),
            f"空查询按上限列出全部命令：{len(registry.fuzzy_match(''))}",
        )
        matched = [command.name for command in registry.fuzzy_match("thinking")]
        check(
            0 < len(matched) < len(every_command),
            f"给一个词之后候选被筛过：{len(every_command)} 条里剩 {len(matched)} 条 {matched}",
        )

        bus = EventBus()
        seen: list[dict[str, object]] = []
        bus.subscribe("part.add", lambda data: seen.append(dict(data)))
        wildcard: list[dict[str, object]] = []
        bus.subscribe("*", lambda data: wildcard.append(dict(data)))
        called = bus.publish("part.add", {"part_id": "prt_9999"})
        check(called == 2, f"publish 返回被调用的处理函数个数（含通配订阅者）：{called}")
        check(seen == [{"part_id": "prt_9999"}], f"订阅者收到原始载荷：{seen}")
        check(
            wildcard == [{"type": "part.add", "part_id": "prt_9999"}],
            f"通配订阅者额外收到事件名：{wildcard}",
        )
        check(bus.publish("nobody.listens") == 1, "没有专属订阅者时只有通配那一个被调用")
        bus.clear()
        check(bus.publish("part.add", {"part_id": "prt_9999"}) == 0, "clear 之后没有人再收到事件")

        located = ROOT / "vsagent" / "app.py"
        text, refs = resolve_file_refs(f"看一下 @{located} 与 @ 还有 @no-such-file.txt", ROOT)
        check(
            [part.file_path for part in refs] == [str(located)],
            f"只有真实存在的引用才成为 Part：{[part.file_path for part in refs]}",
        )
        check(refs[0].type is PartType.FILE and refs[0].text, "引用 Part 带上文件内容")
        check(text.startswith("看一下 ") and text.endswith("@no-such-file.txt"), f"原文照常返回：{text}")

        exported_session = SessionManager(state_path=STATE_PATH).new_session()
        sample_message = Message(role="assistant")
        for sample in PART_SAMPLES.values():
            sample_message.add_part(sample)
        sample_message.add_part(Part(type=PartType.TEXT, text="一、这一轮停下了"))
        exported_session.add_message(sample_message)
        check(export_filename(exported_session) == f"vsagent-export-{exported_session.id}.md", "导出文件名用会话编号")
        exported_text = render_session_markdown(exported_session)
        check(exported_text.startswith(f"# {exported_session.title}"), f"导出以会话标题开头：{exported_text.splitlines()[0]}")
        check(exported_text.endswith("\n") and not exported_text.endswith("\n\n"), "导出正文以单个换行收尾")
        # 这些 Part 类型由样本喂给渲染分支，导出里的这几行没走过真实一轮。
        exported_markers = {
            PartType.FILE: "引用文件 `vsagent/app.py`",
            PartType.AGENT: "已派发子 agent「Build」",
            PartType.STEP_START: "── 步骤开始 start",
            PartType.STEP_FINISH: "── 步骤结束 finish",
            PartType.PATCH: "补丁 `vsagent/app.py`",
            PartType.SUBTASK: "子任务 `explore` 找一下入口",
            PartType.RETRY: "重试 第 2 次",
            PartType.COMPACTION: "上下文已压缩 省略了 3 条",
            PartType.ERROR: "请求没有成功：服务暂时不可用",
        }
        for part_type, marker in exported_markers.items():
            check(marker in exported_text, f"{part_type.value} 这一类 Part 也导出了内容：{marker!r}")
        check("一、这一轮停下了" in exported_text, "收尾答复按普通正文导出")

        await pilot.pause()
        app.execute_command("/no-such-command")
        await pilot.pause()
        check(
            "未知命令" in latest_toast(app),
            f"执行一条注册表里没有的命令给出提示：{latest_toast(app)}",
        )

        app.execute_command("help")
        await pilot.pause()
        app.execute_command("editor")
        await pilot.pause()
        check(bool(app.screen.query(".toast")), "非聊天界面执行 editor 给出提示")
        app.execute_command("sidebar")
        await pilot.pause()
        check(
            "请先进入聊天界面" in latest_toast(app),
            f"非聊天界面执行 sidebar 给出提示：{latest_toast(app)}",
        )
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "escape 回到聊天界面")

        # 主题默认只展开最后一个，收起之后整段只剩标题行，内容可能不足一屏。
        # 下面几条验的是滚动本身，先把每个主题都打开。
        for topic in pane._topics:
            if not pane._is_open(topic.key):
                pane.toggle_topic(topic.key)
        await pilot.pause()
        await pilot.pause()

        pane.focus()
        await pilot.pause()
        check(pane.max_scroll_y > 0, "消息列表内容超过一屏")
        await pilot.press("up")
        await pilot.pause()
        check(not pane.following, "向上滚动后停止自动跟随")
        await pilot.press("end")
        await pilot.pause()
        check(pane.scroll_y >= pane.max_scroll_y - 1, "end 跳到消息列表底部")
        check(pane.following, "跳到底部后恢复自动跟随")

        # 窗口维护自己也会改滚动量：裁掉上端之后布局把 scroll_y 夹回一行，
        # 这一下看起来像「用户往上翻」，但用户根本没动。夹回之后跟随必须还开着，
        # 否则用户什么都没做，新消息就再也不跟到底了（实测偶发，跑十次挂三次）。
        pane.scroll_to(y=pane.max_scroll_y - 1, animate=False, immediate=True)
        await pilot.pause()
        check(pane.following, "维护把滚动量夹回一行时跟随不被关掉")

        # 滚轮与拖动滚动条是另外两条入口，都不走 action_scroll_*。
        # 滚轮往上滚一格落点仍在底部（容差内），必须由滚轮自己的处理关掉跟随。
        pane.post_message(events.MouseScrollUp(pane, 0, 0, 0, 0, 0, False, False, False))
        await pilot.pause()
        check(not pane.following, "滚轮往上滚一格就停止跟随")

        # 拖动滚动条：没拖到底就不跟，拖到底就恢复。
        await pilot.press("end")
        await pilot.pause()
        pane.post_message(ScrollTo(x=None, y=pane.max_scroll_y - 2, animate=False))
        await pilot.pause()
        check(not pane.following, "滚动条停在离底部两行处不跟随")
        pane.post_message(ScrollTo(x=None, y=pane.max_scroll_y, animate=False))
        await pilot.pause()
        check(pane.following, "滚动条拖到底恢复跟随")
        await pilot.press("end")
        await pilot.pause()

        # 离开底部之后有新内容进来：底部亮一条提示，点一下回到底部并恢复跟随。
        # 不亮提示的话，长回合里用户在上面翻历史，界面上一点动静都没有。
        await pilot.press("home")
        await pilot.pause()
        check(not pane.following, "回到顶部之后跟随是关着的")
        check(not pane._new_hint.has_class("-visible"), "没有新内容时不亮提示")
        visible_part = pane._messages[pane._mounted_start].parts[-1]
        pane.update_part(visible_part)
        await pilot.pause()
        check(pane._new_hint.has_class("-visible"), "离开底部时新内容进来会亮提示")
        await pilot.click("#new-messages")
        await pilot.pause()
        check(pane.following, "点提示条回到底部并恢复跟随")
        check(not pane._new_hint.has_class("-visible"), "回到底部之后提示收起来")
        await pilot.press("end")
        await pilot.pause()

        # 另外四个滚动键沿用 ScrollableContainer 自带的绑定（本类只覆盖了动作方法），
        # 按下去会不会真的动，只能实测。
        await pilot.press("home")
        await pilot.pause()
        check(pane.scroll_y == 0, f"home 跳到消息列表顶部：scroll_y={pane.scroll_y}")
        check(not pane.following, "跳到顶部后不再自动跟随")
        await pilot.press("down")
        await pilot.pause()
        after_one = pane.scroll_y
        check(after_one == 1, f"down 往下滚一行：scroll_y={after_one}")
        await pilot.press("pagedown")
        await pilot.pause()
        after_page = pane.scroll_y
        check(after_page > after_one, f"pagedown 往下翻一屏：{after_one} -> {after_page}")
        await pilot.press("pageup")
        await pilot.pause()
        check(
            pane.scroll_y < after_page,
            f"pageup 往上翻一屏：{after_page} -> {pane.scroll_y}",
        )
        # 往下翻到最底之后要自己恢复自动跟随，这是 action_page_down / action_scroll_down 里的分支。
        for _ in range(20):
            await pilot.press("pagedown")
            await pilot.pause()
            if pane._at_bottom():
                break
        check(
            pane._at_bottom(),
            f"一路往下翻到底：scroll_y={pane.scroll_y}，max={pane.max_scroll_y}",
        )
        check(pane.following, "翻到最底之后恢复自动跟随")
        # 一行一行往下滚也是同一条分支：回到顶部先把跟随关掉，再滚到底，看它自己恢复没有。
        await pilot.press("home")
        await pilot.pause()
        check(not pane.following, "回到顶部之后跟随是关着的")
        for _ in range(400):
            await pilot.press("down")
            await pilot.pause()
            if pane._at_bottom():
                break
        check(
            pane._at_bottom(),
            f"一路往下滚到底：scroll_y={pane.scroll_y}，max={pane.max_scroll_y}",
        )
        # 一路滚到底之后，恢复跟随排在下一次刷新之后：多等一帧再断言，
        # 否则读到的是「已经贴底、回调还没跑」的中间状态。
        await pilot.pause()
        check(
            pane.following,
            f"一行一行滚到最底之后恢复自动跟随：scroll_y={pane.scroll_y}，"
            f"max={pane.max_scroll_y}，提示条={len(app.screen.query('.toast'))}",
        )
        await pilot.press("end")
        await pilot.pause()

        # shift+enter 换行而不提交：换行之后输入框里应当多一行，消息条数不变。
        # 上一步焦点在消息区，先交回输入框，字符才写得进去。
        editor.focus_input()
        await pilot.pause()
        editor.text = ""
        messages_before_newline = len(app.session_manager.current.messages)
        await type_text(pilot, "第一行")
        await pilot.press("shift+enter")
        await pilot.pause()
        await type_text(pilot, "第二行")
        await pilot.pause()
        check(
            editor.text == "第一行\n第二行",
            f"shift+enter 在输入框里换行：{editor.text!r}",
        )
        check(
            len(app.session_manager.current.messages) == messages_before_newline,
            f"换行不算提交：消息条数 {messages_before_newline} -> "
            f"{len(app.session_manager.current.messages)}",
        )
        check(editor.mode == "chat", f"换行之后仍是 chat 模式：{editor.mode}")
        editor.text = ""
        await pilot.pause()

        # 另外几条命令在别处都没走过。model/sessions 打开各自的界面，export 写出导出文件，
        # compact 与 init 会真改东西，share 是还没接入的命令。
        # editor 走外部编辑器，测试环境不支持挂起，不在这一轮里按。
        for name, screen_type, label in [
            ("model", ConnectionFormScreen, "接口表单"),
            ("sessions", SessionPickerScreen, "会话选择器"),
            ("help", HelpScreen, "帮助界面"),
        ]:
            await type_text(pilot, f"/{name}")
            await pilot.press("enter")
            await pilot.pause()
            check(isinstance(app.screen, screen_type), f"/{name} 打开{label}")
            await pilot.press("escape")
            await pilot.pause()
            check(isinstance(app.screen, ChatScreen), f"关闭{label}后回到聊天界面")

        export_target = ROOT / f"vsagent-export-{app.session_manager.current_session_id}.md"
        export_target.unlink(missing_ok=True)
        await type_text(pilot, "/export")
        await pilot.press("enter")
        await pilot.pause()
        check(export_target.exists(), "/export 导出 Markdown 文件")
        export_target.unlink()

        # /compact：整段封成一个阶段，原文让位给流水，位置记在会话上。
        session = app.session_manager.current
        while len(session.messages) <= KEEP_MESSAGES:
            filler = session.add_message(Message(role="user", session_id=session.id))
            filler.add_part(Part(type=PartType.TEXT, text=f"凑第 {len(session.messages)} 条"))
        await type_text(pilot, "/compact")
        await pilot.press("enter")
        await pilot.pause()
        check(session.compact_upto > 0, f"/compact 把压缩位置往前推：{session.compact_upto}")
        check(
            session.compact_upto == len(session.messages),
            f"/compact 把这一段整段让位给流水：{session.compact_upto}/{len(session.messages)}",
        )
        check(bool(session.events), "/compact 封出了一个阶段")

        # /init：往项目根写一份 AGENTS.md，已有内容一个字都不动。
        # 项目里本来就有一份，先备份再恢复，测试跑完那一个字节也不能变。
        agents_target = ROOT / "AGENTS.md"
        agents_backup = agents_target.read_bytes() if agents_target.is_file() else None
        try:
            if agents_target.is_file():
                agents_target.unlink()
            await type_text(pilot, "/init")
            await pilot.press("enter")
            await pilot.pause()
            check(agents_target.is_file(), "/init 在项目根写出 AGENTS.md")
            written = agents_target.read_text(encoding="utf-8")
            check(BEGIN_MARK in written and END_MARK in written, "写出来的文件里带着那两个标记")
            check("Python" in written, "写出来的文件里认出了项目用的语言")
            await type_text(pilot, "/init")
            await pilot.press("enter")
            await pilot.pause()
            again = agents_target.read_text(encoding="utf-8")
            check(again.count(BEGIN_MARK) == 1, "再按一次不会把这一段写两遍")
        finally:
            if agents_backup is None:
                agents_target.unlink(missing_ok=True)
            else:
                agents_target.write_bytes(agents_backup)

        for name in ("share",):
            await type_text(pilot, f"/{name}")
            await pilot.press("enter")
            await pilot.pause()
            check(
                "尚未接入" in latest_toast(app),
                f"/{name} 是未接入的命令，给出提示：{latest_toast(app)}",
            )
            check(isinstance(app.screen, ChatScreen), f"/{name} 之后仍停在聊天界面")

        # unshare 也只能走斜杠命令。它与上面几条走同一个分支，
        # 但没有任何用例走过它（`.probe/check_command_coverage.py` 点名列出来的）。
        app.execute_command("unshare")
        await pilot.pause()
        check("尚未接入" in latest_toast(app), f"斜杠命令 unshare 给出提示：{latest_toast(app)}")

        # 推理强度：轮换一圈回到原值，输入框状态行跟着换，并写进状态文件。
        check(EFFORTS == ("low", "medium", "high"), f"推理强度按 low → medium → high 排列：{EFFORTS}")
        start_effort = app.session_manager.current.effort
        rotated: list[str] = []
        for _ in range(len(EFFORTS)):
            app.execute_command("effort")
            await pilot.pause()
            rotated.append(app.session_manager.current.effort)
        expected_rotation = [
            EFFORTS[(EFFORTS.index(start_effort) + step) % len(EFFORTS)]
            for step in range(1, len(EFFORTS) + 1)
        ]
        check(
            rotated == expected_rotation,
            f"轮换一圈回到原值：{start_effort} 之后依次 {rotated}，期望 {expected_rotation}",
        )
        check(
            str(editor.query_one("#editor-effort").render()) == app.session_manager.current.effort,
            f"输入框状态行跟着换：{editor.query_one('#editor-effort').render()!r}，"
            f"会话里 {app.session_manager.current.effort}",
        )
        disk_effort = state_on_disk().sessions[app.session_manager.current_session_id].effort
        check(
            disk_effort == app.session_manager.current.effort,
            f"推理强度写进状态文件：磁盘 {disk_effort}，内存 {app.session_manager.current.effort}",
        )
        check("推理强度" in latest_toast(app), f"切换推理强度给出提示：{latest_toast(app)}")

        # 删掉正在看的那个会话。会话管理器会切到另一个会话，而列表当时还盖在上面，
        # 聊天界面得跟着重建，否则画出来的仍是被删掉的那份对话。
        # 先开一个空会话当作待删对象：删掉之后要切回去的那个会话本来有消息，
        # 重建漏掉的话消息区会空着，与切换过去的会话对不上。
        app.execute_command("new")
        await pilot.pause()
        doomed = app.session_manager.current_session_id
        check(len(app.session_manager.current.messages) == 0, "待删的那个新会话没有消息")
        app.execute_command("sessions")
        await pilot.pause()
        check(isinstance(app.screen, SessionPickerScreen), "再次打开会话选择器")
        await pilot.press("d")
        await pilot.pause()
        check(isinstance(app.screen, ConfirmDialog), "d 打开删除确认框")
        await pilot.press("y")
        await pilot.pause()
        check(
            doomed not in {session.id for session in app.session_manager.list_sessions()},
            f"确认删除移除了当前会话 {doomed}",
        )
        check(
            app.session_manager.current_session_id != doomed,
            "删掉当前会话之后切到别的会话",
        )
        disk_after_delete = state_on_disk()
        check(
            doomed not in {session.id for session in disk_after_delete.list_sessions()},
            f"删除立刻写进状态文件：磁盘上还剩 {[s.id for s in disk_after_delete.list_sessions()]}",
        )
        check(
            disk_after_delete.current_session_id == app.session_manager.current_session_id,
            f"切换后的当前会话也写进状态文件：磁盘 {disk_after_delete.current_session_id}，"
            f"内存 {app.session_manager.current_session_id}",
        )
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(app.screen, ChatScreen), "退出会话列表后回到聊天界面")
        await pilot.pause()
        drawn = list(pane._message_views)
        expected_order = [message.id for message in app.session_manager.current.messages]
        check(
            bool(expected_order),
            f"切换过去的会话本来有消息，这条检查才说明得了问题：{len(expected_order)} 条",
        )
        # 更早的主题是收起的：收起的只留提问，过程不建视图。所以画面是当前会话的
        # 一段子序列，顺序不变、末尾对得上，而不是一整段尾巴。
        check(
            drawn == [message_id for message_id in expected_order if message_id in set(drawn)],
            f"画出来的是当前会话里的消息，顺序不变：画面 {len(drawn)} 条，"
            f"当前会话 {len(expected_order)} 条，删掉的是 {doomed}",
        )
        check(
            drawn and drawn[-1] == expected_order[-1],
            f"画面最后一条就是当前会话最后一条：{drawn[-1:]} 对 {expected_order[-1:]}",
        )

        # 聊天界面用 /new 新建会话；启动界面那一次在文件末尾单独开的会话里验。
        # 这一步放在最后：新建会话会清空消息区，前面几条按历史长度断言的检查会受影响。
        session_before_new = app.session_manager.current_session_id
        await type_text(pilot, "/new")
        await pilot.press("enter")
        await pilot.pause()
        check(
            app.session_manager.current_session_id != session_before_new,
            "/new 在聊天界面新建会话",
        )
        check(isinstance(app.screen, ChatScreen), "新建会话后仍停在聊天界面")
        check(len(app.session_manager.current.messages) == 0, "新会话没有历史消息")
        check(
            state_on_disk().current_session_id == app.session_manager.current_session_id,
            f"新建会话立刻写进状态文件：磁盘 {state_on_disk().current_session_id}，"
            f"内存 {app.session_manager.current_session_id}",
        )

        # 空会话上三条命令的提示分支。空手撤销与重做要先被拦住，导出要有东西可导。
        await type_text(pilot, "/undo")
        await pilot.press("enter")
        await pilot.pause()
        check(
            "没有可撤销的消息" in latest_toast(app),
            f"空会话上撤销被拦住：{latest_toast(app)}",
        )
        await type_text(pilot, "/redo")
        await pilot.press("enter")
        await pilot.pause()
        check(
            "没有可重做的消息" in latest_toast(app),
            f"空会话上重做被拦住：{latest_toast(app)}",
        )
        app.execute_command("export")
        await pilot.pause()
        check(
            "还没有消息" in latest_toast(app),
            f"空会话上导出被拦住：{latest_toast(app)}",
        )

        await pilot.press("ctrl+c")
        await pilot.pause()
        check(app.return_code == 0, "ctrl+c 退出应用")

    # 启动界面上那几条命令原先各有各的按键（ctrl+n/l/m/t/h/q），现在统一走 /命令。
    # 单独开一个会话逐个走一遍：焦点在输入框里，按键都被输入框先接住。
    STATE_PATH.unlink(missing_ok=True)
    second = build_app(STATE_PATH)
    async with second.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        check(isinstance(second.screen, HomeScreen), "新会话从启动界面开始")

        # 启动界面上也打 / 列出全部命令，并且能上下选、回车执行。
        await type_text(pilot, "/")
        await pilot.pause()
        home_popup = second.screen.command_popup
        check(home_popup.is_open, "启动界面上输入 / 打开命令补全")
        check(
            len(home_popup.commands) == len(second.command_registry.all()),
            f"启动界面上列出全部命令：{len(home_popup.commands)} 条",
        )
        await type_text(pilot, "the")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        check(second.screen.input.text == "/themes", f"回车采纳命令名：{second.screen.input.text!r}")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(second.screen, ThemeSelectorScreen), "启动界面上 /themes 打开主题选择器")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(second.screen, HomeScreen), "关闭主题选择器后回到启动界面")

        for name, screen_type, opened, closed in [
            ("help", HelpScreen, "/help 打开帮助界面", "帮助界面"),
            ("sessions", SessionPickerScreen, "/sessions 打开会话选择器", "会话选择器"),
            ("model", ConnectionFormScreen, "/model 打开接口表单", "接口表单"),
        ]:
            await type_text(pilot, f"/{name}")
            await pilot.press("enter")
            await pilot.pause()
            check(isinstance(second.screen, screen_type), opened)
            if name == "help":
                check(
                    second.screen.query_one("#help-home").region.y
                    < second.screen.query_one("#help-keys").region.y,
                    "从启动界面打开帮助时启动界面那一段排在前",
                )
            await pilot.press("escape")
            await pilot.pause()
            check(isinstance(second.screen, HomeScreen), f"关闭{closed}后回到启动界面")

        # 启动界面的输入框：shift+enter 换行，回车提交；斜杠开头走命令。
        home_input = second.screen.input
        await pilot.press(*list("第一行"))
        await pilot.pause()
        await pilot.press("shift+enter")
        await pilot.pause()
        await pilot.press(*list("第二行"))
        await pilot.pause()
        check(
            home_input.text == "第一行\n第二行",
            f"启动界面 shift+enter 换行：{home_input.text!r}",
        )
        check(isinstance(second.screen, HomeScreen), "换行不会离开启动界面")

        home_input.text = ""
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(second.screen, HomeScreen), "空输入回车不会跳到聊天界面")

        home_input.text = "/help"
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(second.screen, HelpScreen), "启动界面上输入 /help 打开帮助界面")
        check(home_input.text == "", "提交之后输入框清空")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(second.screen, HomeScreen), "关闭帮助界面后回到启动界面")

        # 启动界面的命令面板：选中并执行这一步走的是面板关掉之后才跑的回调，
        # 前面只验了打开与 esc 关闭。候选为空那一路也要按得下去：高亮移动与回车都靠列表长度取模。
        await pilot.press("ctrl+p")
        await pilot.pause()
        start_palette = second.screen
        check(isinstance(start_palette, CommandPalette), "启动界面上 ctrl+p 打开命令面板")
        await type_text(pilot, "zzzz")
        await pilot.pause()
        check(start_palette._results == [], f"没有匹配时候选为空：{start_palette._results}")
        await pilot.press("down")
        await pilot.pause()
        await pilot.press("up")
        await pilot.pause()
        check(isinstance(second.screen, CommandPalette), "候选为空时按上下键不会把面板弄坏")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(second.screen, HomeScreen), "候选为空时回车只把面板关掉")
        check("未知命令" not in latest_toast(second), f"没有命令被执行：{latest_toast(second)}")

        await pilot.press("ctrl+p")
        await pilot.pause()
        start_palette = second.screen
        await type_text(pilot, "help")
        await pilot.pause()
        start_names = [command.name for command in start_palette._results]
        check(bool(start_names) and start_names[0] == "help", f"输入 help 之后它排在第一条：{start_names}")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(second.screen, HelpScreen), "在启动界面的命令面板里选中 help 真的打开了帮助界面")
        await pilot.press("escape")
        await pilot.pause()
        check(isinstance(second.screen, HomeScreen), "关掉帮助界面回到启动界面")

        session_before = second.session_manager.current_session_id
        await type_text(pilot, "/new")
        await pilot.press("enter")
        await pilot.pause()
        check(isinstance(second.screen, ChatScreen), "启动界面上 /new 进入聊天界面")
        check(
            second.session_manager.current_session_id != session_before,
            "/new 在启动界面新建了会话",
        )

    # 启动界面的 ctrl+c 退出单独跑：按下去应用就结束了，同一会话里后面几步没法再走。
    STATE_PATH.unlink(missing_ok=True)
    fourth = build_app(STATE_PATH)
    async with fourth.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        check(isinstance(fourth.screen, HomeScreen), "又一次从启动界面开始")
        await pilot.press("ctrl+c")
        await pilot.pause()
        check(fourth.return_code == 0, "启动界面 ctrl+c 退出应用")
        STATE_PATH.unlink(missing_ok=True)

    # 界面开始收拾自己的时候要立刻断掉后端事件。Textual 卸载一棵子树时先把消息区摘掉、
    # 再把卸载事件派发给界面本身，中间这一小段里生成任务那个协程可能正好从 await 里醒过来
    # 发一次事件，处理函数按类型去找消息区就抛 NoMatches，被记成 worker 失败（实测生成
    # 中途退出，四十轮里两次）。消息区自己卸载时通知界面断订阅，这件事就断在它离开的那一刻。
    STATE_PATH.unlink(missing_ok=True)
    script_reply(server)
    fifth = build_app(STATE_PATH)
    async with fifth.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press(*list("退出时的事件"))
        await pilot.press("enter")
        for _ in range(80):
            if isinstance(fifth.screen, ChatScreen):
                break
            await pilot.pause(0.1)
        await pilot.pause(0.3)
        bus = fifth.event_bus
        payload = {"message_id": "msg_不存在", "part_id": "prt_不存在"}
        # 事件日志订的是通配事件，每一发都会打到它一次。这里量的是消息区那一份订阅，
        # 先把日志停掉，读到的数字才只反映消息区。
        fifth.trace.stop()
        before = bus.publish("part.update", payload)
        check(before == 1, f"消息区还在的时候，界面接得住后端事件：{before} 个处理函数")
        await fifth.screen.query_one(MessagesPane).remove()
        after = bus.publish("part.update", payload)
        check(after == 0, f"消息区走了之后，事件不再打到它上面：{after} 个处理函数")
        STATE_PATH.unlink(missing_ok=True)

    # 上次选的主题与 Agent 记在状态文件里，启动时要读回来。
    restore_path = ROOT / ".probe" / "state_restore.toml"
    restore_path.unlink(missing_ok=True)
    restored = build_app(restore_path)
    last_theme = sorted(restored.available_themes)[-1]
    last_agent = AGENTS[-1]
    prepared = SessionManager(state_path=restore_path)
    prepared.new_session()
    prepared.theme = last_theme
    prepared.last_agent = last_agent
    prepared.save_to_toml()
    async with restored.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        check(restored.theme == last_theme, f"启动时把上次选的主题读回来：{restored.theme}")
        check(
            restored.current_model_label == restored.agent.config.model,
            f"状态行上的模型取自连接配置：{restored.current_model_label}",
        )
        info_line = str(restored.screen.query_one("#home-status").content)
        check(
            restored.agent.config.model in info_line and last_agent in info_line,
            f"启动界面的状态行显示模型与读回来的 Agent：{info_line}",
        )
        check(
            restored.session_manager.current_session_id in restored.session_manager.sessions,
            f"接着用状态文件里记着的那个会话：{restored.session_manager.current_session_id}",
        )
        check(
            len(restored.session_manager.sessions) == 1,
            f"状态文件里已经有会话时不再新建：{len(restored.session_manager.sessions)} 个会话",
        )
        restore_path.unlink(missing_ok=True)

    # 中断生成要趁这一轮还在跑的时候按下去。等它自己跑完再按 esc，界面早就回到可用状态，
    # 那条断言就变成永远通过。所以先跑完一轮作为对照，再在下一轮的工具执行期间打断。
    # 单独开一个会话：被打断的那一轮会留在消息区，影响前面几条按历史长度断言的检查。
    # 对照那一轮要跑完两步（工具执行完再问一次），打断那一轮要在工具执行期间按下去，
    # 各排一条脚本：打断的那一条只返回工具调用，其后没有第二步。
    STATE_PATH.unlink(missing_ok=True)
    script_reply(server)
    server.script(
        Reply(
            chunks=[
                delta_chunk(
                    tool_calls=[
                        tool_call_delta(
                            0,
                            call_id="c2",
                            name="bash",
                            arguments=json.dumps({"command": "sleep 30"}),
                        )
                    ]
                ),
                usage_chunk(5, 5),
            ]
        )
    )
    third = build_app(STATE_PATH)
    async with third.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        third.session_manager.current.agent_role = "worker"
        await pilot.press(*list("第一轮"))
        await pilot.press("enter")
        for _ in range(80):
            if isinstance(third.screen, ChatScreen):
                break
            await pilot.pause(0.1)
        chat = third.screen
        pane = chat.query_one(MessagesPane)

        def last_parts() -> list[Part]:
            """最后一轮的 Part 清单。"""
            return third.session_manager.current.messages[-1].parts

        for _ in range(200):
            if not chat._busy and any(part.type is PartType.STEP_FINISH for part in last_parts()):
                break
            await pilot.pause(0.1)
        check(
            any(part.type is PartType.STEP_FINISH for part in last_parts()),
            f"作为对照的那一轮跑完了：{[part.type.value for part in last_parts()]}",
        )

        await pilot.press(*list("这一轮要打断"))
        await pilot.press("enter")
        unfinished: list[Part] = []
        # 等的是「工具已经在跑」这个状态，不是它多快出现，所以预算给到 10 秒。
        # 原来按 400×2ms（0.8 秒）算，两台机器上并发跑测试时这台抢不到 CPU，
        # 工具卡片还没建出来就先判失败——那是机器慢，不是回归。
        for _ in range(500):
            unfinished = [
                part
                for part in last_parts()
                if part.type is PartType.TOOL
                and part.tool_status in (ToolStatus.PENDING, ToolStatus.RUNNING)
            ]
            if unfinished:
                break
            await pilot.pause(0.02)
        check(
            bool(unfinished),
            f"打断的时机取在工具执行期间，这条检查才说明得了问题："
            f"{[(part.tool_status or ToolStatus.PENDING).value for part in last_parts() if part.type is PartType.TOOL]}",
        )
        check(chat._busy, "按 esc 之前这一轮还在跑")
        kinds_before = [part.type.value for part in last_parts()]

        await pilot.press("escape")
        await pilot.pause()
        check(not chat._busy, "中断之后界面回到可用状态")
        check("已中断当前生成" in latest_toast(third), f"中断给出提示：{latest_toast(third)}")
        settled = [part for part in last_parts() if part.type is PartType.TOOL]
        check(
            all(part.tool_status is ToolStatus.FAILED for part in settled),
            f"中断把还在执行的工具标成失败：{[part.tool_status.value for part in settled]}",
        )
        check(
            all(part.tool_output == "interrupted" for part in settled),
            f"失败的工具写明是被中断的：{[part.tool_output for part in settled]}",
        )
        cards = [card for card in pane.query(ToolCard) if card.part_id in {part.id for part in settled}]
        check(bool(cards), "被打断的工具卡片在画面上")
        check(
            all("-failed" in card.classes for card in cards),
            f"卡片刷成失败态：{[sorted(card.classes) for card in cards]}",
        )

        await pilot.pause(1.2)
        check(
            [part.type.value for part in last_parts()] == kinds_before,
            f"中断之后没有内容再冒出来：中断时 {kinds_before}，"
            f"等一秒后 {[part.type.value for part in last_parts()]}",
        )
        check(
            shape_of(state_on_disk()) == shape_of(third.session_manager),
            f"中断立刻写进状态文件：磁盘 {shape_of(state_on_disk())}，"
            f"内存 {shape_of(third.session_manager)}",
        )

        # 聊天界面的 /exit 退出：与 ctrl+c 走的是同一条命令，都要真的结束应用。
        await type_text(pilot, "/exit")
        await pilot.press("enter")
        await pilot.pause()
        check(third.return_code == 0, "聊天界面 /exit 退出应用")

    # 一段几百条消息的会话不能在打开时把几千个组件一次建出来：建完还要等布局算完，
    # 这几秒里界面是停住的。打开时只建最后一批，更早的等滚到顶端再补，补的时候
    # 把滚动量加上新内容的行数，画面才不会跳。补进来的消息多了之后，滚出视口太远的
    # 那一端会被裁掉（数据仍在内存），挂载条数有上界，滚动成本于是不随历史长度增长。
    STATE_PATH.unlink(missing_ok=True)
    script_reply(server)
    paging = build_app(STATE_PATH)
    async with paging.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await type_text(pilot, "/new")
        await pilot.press("enter")
        for _ in range(80):
            if isinstance(paging.screen, ChatScreen):
                break
            await pilot.pause(0.1)
        chat = paging.screen
        session = paging.session_manager.current
        total = 5 * HISTORY_PAGE
        for index in range(total):
            message = Message(
                role="user" if index % 2 == 0 else "assistant", session_id=session.id
            )
            for part_index in range(4):
                message.add_part(
                    Part(
                        type=PartType.TEXT,
                        text=f"第 {index} 条消息的第 {part_index} 段正文，占上两行。",
                    )
                )
            session.messages.append(message)
        chat.rebuild_session()
        await pilot.pause(0.3)

        pane = chat.query_one(MessagesPane)
        check(
            len(pane._message_views) == HISTORY_PAGE,
            f"打开时只建最后一批：建了 {len(pane._message_views)} 条，每批 {HISTORY_PAGE} 条",
        )
        check(
            pane._mounted_start == total - HISTORY_PAGE,
            f"其余 {total - HISTORY_PAGE} 条留着没建：_mounted_start={pane._mounted_start}",
        )
        check(pane._mounted_end == total, f"窗口下沿贴着会话末尾：_mounted_end={pane._mounted_end}")
        check(pane._history_hint is not None, "顶端有一条写着还剩多少条的提示")
        check(
            str(pane._history_hint.render()) == f"↑ 上方还有 {total - HISTORY_PAGE} 条更早的消息",
            f"提示里的条数：{str(pane._history_hint.render())!r}",
        )
        check(
            pane.scroll_y >= pane.max_scroll_y - 1,
            f"打开之后停在最新一条：scroll_y={pane.scroll_y}，max={pane.max_scroll_y}",
        )

        def mounted_count() -> int:
            """当前挂载的消息条数。"""
            return pane._mounted_end - pane._mounted_start

        check(mounted_count() == HISTORY_PAGE, f"打开时挂载条数就是一批：{mounted_count()} 条")

        pane.focus()
        await pilot.pause()
        check(paging.focused is pane, f"焦点在消息区上，滚动键才轮得到它处理：{paging.focused!r}")

        async def settle() -> None:
            """等窗口维护（补挂/裁剪）走完。"""
            for _ in range(200):
                if not pane._loading:
                    break
                await pilot.pause(0.05)
            await pilot.pause(0.05)

        # 一路往上滚，直到看到第一条消息。中间窗口要滑动：上端补、下端裁，
        # 挂载条数始终不超过上界，且每补一批之后原来看的那条停在原处。
        rounds = 0
        while pane._mounted_start > 0 and rounds < 40:
            hint = pane._history_hint
            hint_height = hint.region.height if hint is not None else 0
            anchor = pane._message_views[session.messages[pane._mounted_start].id]
            pane.scroll_to(y=0, animate=False, immediate=True)
            await settle()
            check(
                mounted_count() <= MAX_MOUNTED,
                f"第 {rounds + 1} 轮之后挂载条数不超上界：{mounted_count()} 条（上限 {MAX_MOUNTED}）",
            )
            check(
                pane._mounted_units() <= MAX_MOUNTED_UNITS or mounted_count() == 1,
                f"第 {rounds + 1} 轮之后组件预算受控：{pane._mounted_units()} units",
            )
            check(
                abs(anchor.region.y - hint_height) <= 1,
                f"第 {rounds + 1} 轮补批之后原来那条停在原处："
                f"屏幕 y={anchor.region.y}，提示行高 {hint_height}",
            )
            rounds += 1
        check(pane._mounted_start == 0, f"一路往上滚能看到最早的消息：_mounted_start={pane._mounted_start}")
        check(
            pane.query_one("MessageView").message.id == session.messages[0].id,
            "最上面一条就是最早那条消息",
        )
        check(
            mounted_count() <= MAX_MOUNTED,
            f"滚到最顶端时挂载条数仍有上界：{mounted_count()} 条",
        )
        check(
            len(pane._message_views) < total,
            f"滚到顶也没有把全部消息都建出来（远端已裁）：{len(pane._message_views)} 比 {total}",
        )
        check(not pane.following, "往上翻过之后跟随是关着的，新消息不会把画面拽回底部")

        # 往上滚之后恢复跟随：滚到底部应当重新打开跟随，新消息再到达时自动跟到底。
        pane.scroll_to(y=pane.max_scroll_y, animate=False, immediate=True)
        await settle()
        check(pane.following, "滚回底部之后跟随恢复")

        # 滚回底部之后窗口又滑向末尾，最早那几条被裁掉，最新几条挂回来。
        check(
            pane._mounted_end == total,
            f"滚回底部后窗口下沿贴着末尾：_mounted_end={pane._mounted_end}",
        )
        check(
            pane.query("MessageView").last().message.id == session.messages[-1].id,
            "最下面一条就是最新那条消息",
        )

        # 提示条挂着时整段重建窗口：左栏点到窗口之外的主题，`focus_topic` 就把
        # `topic.start[0]` 交给 `_jump_window`。这里直接调后者固定跳转位置，把
        # 「提示条已挂 + 重建到窗口上沿之前」这个组合逼出来。Textual 的摘除是
        # 异步的，若重建时又建一个同名 id 的提示条，注册那一刻会撞上还没摘掉的
        # 旧节点，抛出 DuplicateIds；连跳两次让这个时序必现。
        hint = pane._history_hint
        check(hint is not None, "跳之前提示条已经建出来了")
        for index in (5, 9):
            pane._jump_window(index, pane._topics[0].key)
            await settle()
            check(
                pane._history_hint is hint,
                f"跳到第 {index} 条之后提示条还是原来那个组件",
            )
        check(
            len(pane.query("#history-hint")) == 1,
            f"树上只有一条提示：{len(pane.query('#history-hint'))} 条",
        )
        check(
            bool(hint.display) and str(hint.render()).startswith("↑ 上方还有"),
            f"跳完窗口上沿还有更早的消息，提示条仍写着条数：{str(hint.render())!r}",
        )

        STATE_PATH.unlink(missing_ok=True)

    # 判定层要问一次，所以这几轮各自开一个应用，界面上按不同的键答复。
    await run_permission_checks(server)

    # 循环层与 provider 的断言放在最后：它们会造出不少 Message 与 Part，
    # 把 ID 序号推上去，前面那些按编号断言的检查会跟着变。
    await run_agent_checks()

    print(f"通过 {len(CHECKS) + len(AGENT_CHECKS)} 项检查：")
    for item in CHECKS + AGENT_CHECKS:
        print(f"  - {item}")


if __name__ == "__main__":
    asyncio.run(run())
