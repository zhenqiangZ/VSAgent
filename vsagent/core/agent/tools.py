from __future__ import annotations

import asyncio
import codecs
import hashlib
import os
import re
import signal
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar

from ..file_log import record as log_read
from vsagent.core.agent.planning.context import page_lines, render_turn_text, split_turns, step_at
from vsagent.core.agent.roles.prompt import MODEL_OUTPUT_LIMIT
from vsagent.core.models import PartType

# bash 一次调用的等待上限。
#
# 这个名字与 `provider.DEFAULT_TIMEOUT` 刻意不同：两处原先都叫 DEFAULT_TIMEOUT，
# 都是 120.0，但管的是两件事——这里管一条命令跑多久，那里管一次模型请求等多久。
# 同名让人改了一处以为改了两处（也可能改错了一处），所以分开命名。
#
# 定 600 秒的理由：对接、编译、装包这类命令轻易越过两分钟，而 120 秒截断的结果是
# 一条命令被判超时、模型拿到半截失败又重来一次，比多等几分钟更费事。
BASH_TIMEOUT = 600.0

DEFAULT_TIMEOUT = 120.0

READ_LIMIT = 2000
GREP_LIMIT = 200
GREP_FILE_LIMIT = 40

# 单次读取与单文件扫描的大小上限。
#
# 模型给的路径不可信：`read` 原先不管 offset/limit，先把整份文件读进内存；
# 指向几 GB 的文件或设备节点的符号链接时，程序在给出「太大」之前就先把内存
# 吃完了。`grep` 一样，一次扫整棵目录时每个文件都全文读。超过上限就跳过，
# 让模型换一条更窄的路径。
MAX_READ_BYTES = 16 * 1024 * 1024
MAX_SCAN_BYTES = 4 * 1024 * 1024
# 行差异统计的比较格子数上限。超过就按整段替换计数：几千行全变的文件
# 上做平方级比较会把界面占住好几秒，而那个数字只是一个提示。
MAX_LCS_CELLS = 400_000

# bash 一次调用返回给模型的字符上限，以及超限时头尾各留多少。
#
# `read` 有 offset/limit、`grep` 有条数上限，只有 bash 原样全给。实测一个
# 「看看产物里有什么」的步骤：`python -c` 把整份 meta.json 打印出来，27.8 KB /
# 42 行、6,984 token，占那一步上下文的 36%，而模型要的只是 20 个口袋的中心与
# 残基数。这类输出还会一直留在 RECENT 里（1M 窗口下没有驱逐），所以要在入口处
# 封顶。
#
# 头尾都留：构建与测试的结论在尾巴上，清单和表头在开头；中间那一段重跑一次
# 用 head/tail/grep 取，比整份塞进上下文便宜。12K 字符约 3K token（英文）。
#
# 「会截断」这件事不写进工具定义：定义每一步都要重发，为偶尔一次的截断给
# 每一步加几十 token 不划算；截断发生时结果里那行省略说明就够了。
BASH_OUTPUT_CHARS = 12_000
BASH_OUTPUT_HEAD = 9_000
BASH_OUTPUT_TAIL = 3_000
CODE_EXTENSIONS = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".kt", ".go", ".rs", ".rb", ".php", ".c", ".h", ".cc",
    ".cpp", ".hpp", ".cs", ".swift", ".scala", ".sh", ".bash", ".zsh",
    ".ps1", ".bat", ".sql", ".lua", ".pl", ".r", ".m", ".mm",
    ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".md", ".rst", ".txt", ".html", ".htm", ".css", ".scss", ".less",
    ".vue", ".svelte", ".xml", ".csv", ".tsv", ".env", ".gitignore",
}

LINE_NUMBER_WIDTH = 6


def resolve_path(base: Path | None, raw: str) -> Path:
    """把工具给出的路径归一成绝对路径。

    相对路径按工具自己的基准目录解释，没有基准目录时按当前工作目录解释。
    """
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base or Path.cwd()) / path
    return path.resolve()


def _task_scope(session: Any) -> Any:
    """任务会话的文件范围；根会话的软件维护目录返回 None。"""
    if session is None:
        return None
    from vsagent.core.agent.execution.workspace import is_task_workspace

    if not is_task_workspace(session):
        return None
    from vsagent.core.agent.execution.pocket_scope import scope_for
    from vsagent.core.paths import project_root

    return scope_for(session, project_root())


def _resolve_for_tool(
    session: Any, raw: str, *, write: bool, fallback: Path | None
) -> tuple[Path, Any]:
    scope = _task_scope(session)
    if scope is None:
        return resolve_path(fallback, raw), None
    path = scope.write_path(raw) if write else scope.read_path(raw)
    name = "write" if write else "read"
    permitted, reason = scope.permitted(name, {"path": str(path)})
    if not permitted:
        raise ToolError(reason)
    return path, scope


def count_lines(text: str) -> int:
    """数一段文本里的行数。空文本算 0 行。"""
    if not text:
        return 0
    return len(text.splitlines())


def number_lines(text: str, start: int = 1) -> str:
    """给每一行前面加上行号。

    行号是文件里的绝对行号，模型据它定位后续的改动参数。
    """
    lines = text.split("\n")
    width = max(LINE_NUMBER_WIDTH, len(str(start + len(lines) - 1)))
    return "\n".join(
        f"{start + offset:>{width}} | {line}" for offset, line in enumerate(lines)
    )


def change_counts(old: str, new: str) -> tuple[int, int]:
    """按行比较两段文本，给出新增行数与删除行数。

    两端相同的前后缀先切掉，中间剩下的部分按最长公共子序列对应起来，
    这样只改一行的场景不会把整段算成一次全删全加。
    """
    before = old.splitlines()
    after = new.splitlines()
    head = 0
    while head < len(before) and head < len(after) and before[head] == after[head]:
        head += 1
    tail = 0
    while (
        tail < len(before) - head
        and tail < len(after) - head
        and before[len(before) - 1 - tail] == after[len(after) - 1 - tail]
    ):
        tail += 1
    left = before[head : len(before) - tail]
    right = after[head : len(after) - tail]
    if not left:
        return len(right), 0
    if not right:
        return 0, len(left)
    if len(left) * len(right) > MAX_LCS_CELLS:
        return len(right), len(left)
    common = _lcs_length(left, right)
    return len(right) - common, len(left) - common


def _lcs_length(left: list[str], right: list[str]) -> int:
    """两段行的最长公共子序列长度。只留一行的工作数组。"""
    if len(left) < len(right):
        left, right = right, left
    previous = [0] * (len(right) + 1)
    for row in left:
        current = [0] * (len(right) + 1)
        for index, column in enumerate(right, start=1):
            if row == column:
                current[index] = previous[index - 1] + 1
            else:
                current[index] = max(previous[index], current[index - 1])
        previous = current
    return previous[-1]


@dataclass(frozen=True)
class ToolSpec:
    """一个工具对模型可见的三样东西：名字、说明、参数模式。"""

    name: str
    description: str
    parameters: dict[str, Any]

    def to_openai(self) -> dict[str, Any]:
        """转成 /chat/completions 请求体里 tools 数组的一项。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class FailureKind(str, Enum):
    """一次工具调用失败的稳定类别。

    类别决定恢复预算，不决定给用户看什么：原文仍是 output 那一段。
    默认的 `TOOL` 是领域计算自己报的失败，模型换条路通常还能走；
    `DEPENDENCY` 与 `INTERNAL` 重试修不好，`PERMISSION` 要等用户决定。
    """

    ARGUMENT = "argument"
    DEPENDENCY = "dependency"
    NETWORK = "network"
    PERMISSION = "permission"
    INTERNAL = "internal"
    TOOL = "tool"


@dataclass
class ToolResult:
    """一次工具执行的结果。失败时 output 里写的是原因。

    added 与 removed 是一次改动带来的行数，只有改动文件的工具会填。
    其余工具保持 0，界面据此决定要不要在工具那一行上显示增删。

    failure_kind 是失败的稳定类别，恢复预算按它分档；成功时保持 None。

    meta 放结构化读数（命中的条数、批量里成功几条这类），供界面与 trace 取用。
    **它是给机器看的**：模型看到的是 output 那一段文字，meta 不参与拼接，
    这样同一份计数不必为了「给模型看」再格式化一遍文字。
    """

    output: str = ""
    failed: bool = False
    added: int = 0
    removed: int = 0
    meta: dict[str, Any] = field(default_factory=dict)
    failure_kind: FailureKind | None = None


class ToolError(Exception):
    """工具内部可以预料到的失败，原文会被回灌给模型。

    默认类别是 `TOOL`：领域计算没跑通。依赖缺失用 `DependencyError`，
    网络瞬时故障用 `RetryableToolError`；内核装配问题不走异常，直接返回结果。
    """

    failure_kind: ClassVar[FailureKind] = FailureKind.TOOL

    def as_result(self) -> ToolResult:
        """转成失败结果，同时保住类别。

        领域工具接住 `ToolError` 再返回结果时用它；手写 `ToolResult(..., failed=True)`
        会把依赖或网络这一类信息丢掉，恢复预算就只能把它当成普通工具失败。
        """
        return ToolResult(
            output=str(self),
            failed=True,
            failure_kind=self.failure_kind,
        )


class RetryableToolError(ToolError):
    """可以重试的瞬时故障（网络抖动、文件一时被占用）。

    与 `ToolError` 分开，是为了让重试逻辑只重试这一类；
    参数写错、依赖没装这些重试多少次都一样，不该白等。
    """

    failure_kind = FailureKind.NETWORK


class DependencyError(ToolError):
    """本机缺程序或库，这次调用做不了。

    它不属于「工具本身坏了」：用户装上依赖之后同一个工具就能用。
    重试不会让依赖出现，所以恢复预算不把它当成可恢复失败。
    """

    failure_kind = FailureKind.DEPENDENCY


class Ctx:
    """标记：这类参数由内核注入，模型看不到、也不许传。

    工具签名里写 `annotated: Annotated[SessionLedger, Ctx]`，
    参数模式（`ToolSpec.parameters`）里**不要**列它——
    列了模型就会试着编一个值填进去。`Tool.run` 收到 context 之后按标记把它塞进参数。
    """

    __slots__ = ()


@dataclass
class BatchFailure:
    """批量操作里一条失败记录。"""

    index: int
    key: str
    reason: str


@dataclass
class BatchOutcome:
    """批量操作的部分成功语义。

    **只要有一条成功，整批就算成功**（`ok=True`），失败的那些按原因分组写回
    结果里。一万个分子总有几条解析不了，整批报失败会逼模型重试整批——
    而重试救不回那几条坏输入，只会把好的一起重跑。

    只有**一条都没成功**时才是失败：那时重试是有意义的（可能整批的输入都错了），
    所以那一侧才给 `ok=False` 并明确说「重试无用」。
    """

    total: int = 0
    succeeded: list[str] = field(default_factory=list)
    failed: list[BatchFailure] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """至少成功一条就算成功；一条都没成功（或者本来就没有输入）才失败。"""
        return bool(self.succeeded)

    @property
    def succeeded_count(self) -> int:
        return len(self.succeeded)

    def grouped_failures(self) -> dict[str, list[str]]:
        """失败按原因归组：同一句原因下挂着哪些条目。"""
        grouped: dict[str, list[str]] = {}
        for item in self.failed:
            grouped.setdefault(item.reason, []).append(item.key)
        return grouped

    def describe(self, *, noun: str = "条目") -> str:
        """给模型看的一段话：成功多少、失败多少、每类原因各是哪些。"""
        lines = [f"共 {self.total} 个{noun}，成功 {self.succeeded_count} 个，失败 {len(self.failed)} 个。"]
        if not self.ok and self.failed:
            lines.append("这次一个都没成功，重试整批没有用，请先看清失败原因再改输入。")
        for reason, keys in self.grouped_failures().items():
            shown = "、".join(keys[:10])
            more = f" 等 {len(keys)} 个" if len(keys) > 10 else ""
            lines.append(f"  失败原因「{reason}」：{shown}{more}")
        return "\n".join(lines)

    def as_meta(self) -> dict[str, Any]:
        """给 `ToolResult.meta` 用的结构化读数。"""
        return {
            "total": self.total,
            "succeeded": self.succeeded_count,
            "failed": len(self.failed),
            "reasons": {reason: len(keys) for reason, keys in self.grouped_failures().items()},
        }


class Tool(ABC):
    """工具的基类。"""

    spec: ToolSpec
    # 判定规则比对的那个参数名。没有单一定位参数的工具留空。
    primary_argument: str = ""
    # 参数错误也计入「正在修同一份提交」的预算。
    #
    # 提交类工具的参数就是整份内容，模型改完再交属于同一次提交的延续；
    # 普通工具的参数错误更像调错了工具或漏了前提，按普通失败累计即可。
    repair_on_argument: ClassVar[bool] = False
    # 复合成引用名时还要一起看的参数名。
    #
    # 只靠 `primary_argument` 有时不够：`dock` 的主参数是受体，但换一份配体库
    # 重跑是两次不同的调用，只按受体命名会让后一条把前一条覆盖掉。
    evidence_key: ClassVar[tuple[str, ...]] = ()
    # 收 context 的参数名（标了 Ctx 的那个）。没有这类参数时留空。
    context_argument: ClassVar[str] = ""
    # 收任务状态的参数名。没有这类参数时留空。
    #
    # 与 context_argument 分开，是因为两者由内核从不同地方取：context 是会话登记表
    # （循环层持有、会话切换时换掉），任务状态挂在会话自己身上、每次调用现取。
    # 挤进同一个口子的话，取登记表的那些工具会收到一个既不是登记表也不是任务状态的东西。
    task_argument: ClassVar[str] = ""
    # 收当前会话的参数名。只有需要知道「这是谁在调用」的工具才声明。
    #
    # 与 task_argument 分开：任务状态是会话上的一小块数据，这里是会话本身。
    # 子 agent 派发要读 `depth`（判断还能不能派）与 `id`（父会话），
    # 读任务状态拿不到这两样。
    session_argument: ClassVar[str] = ""
    # 收本次调用标识的参数名。只有需要把副作用绑定到「这一次调用」的工具声明。
    #
    # 调用标识来自已经写进状态的 Part 编号，恢复同一条扣住的调用时不变；
    # 用户再发一次相同要求会得到新的 Part 编号，因此两次独立请求不会被合并。
    invocation_argument: ClassVar[str] = ""
    # 收证据收集器的参数名。没有这类参数时留空。
    #
    # 与上两个同样分开：收集器是循环层每轮新建的一个小盒子，工具往里放
    # 「这一步值得留住的材料」（检索回来的记忆之类），由装配器放进 EVIDENCE 层。
    # 只调它的 `add` 方法，不认它的类型，所以这一层不必导入上下文模块。
    evidence_argument: ClassVar[str] = ""
    # 收本地结构服务状态的参数名。没有这类参数时留空。
    #
    # 又一个分开的口子：它是**应用级**的东西（整个进程一个），不是会话级的，
    # 也不是每轮重建的。取登记表的那些工具收不到它，收它的只有一个 open_viewer。
    # 只读它的 `port` / `web_port` 属性，不认它的类型，这一层因此不必导入 web 包。
    viewer_argument: ClassVar[str] = ""
    # 收子 agent 运行时的参数名。没有这类参数时留空。
    #
    # 又一个分开的口子：它是**应用级**的（整个进程一个 AgentHost），
    # 由循环层持有、在调用时注入。派发工具用它 `spawn`，查询工具用它
    # `children_of` / `wait`。工具只调这几个方法，不认它的类型，
    # 这一层因此不必导入 host。
    spawn_argument: ClassVar[str] = ""
    # 收本轮读取缓存的参数名。只有历史回读工具声明。
    #
    # 与 context_argument 分开：登记表是共享工作区，读取缓存是**本轮**的
    # 临时账本，轮末就丢；混成一个口子，工具会拿到上一轮的内容。
    cache_argument: ClassVar[str] = ""
    # 收事件运行时的参数名。只有收口事件的那个工具声明。
    #
    # 事件挂在会话上，收口位置要问到「这一轮写到第几条了」，所以它拿的是
    # 会话加一个当前位置，而不是整份上下文。与上面几个口子同理，这里也不认它的类型。
    event_argument: ClassVar[str] = ""
    # 收科研工作区的参数名。只有登记科研对象、加证据、评审假设这几个工具声明。
    #
    # 与登记表那个口子分开，因为两者管的东西不同：登记表回答「这一轮算出来的东西
    # 在哪」，工作区回答「我们在研究什么」。一个结构对象可以引用 `receptor#1`
    # 这个 handle，反过来不成立。混成一个口子，工具就得自己判断手里是哪一个。
    workspace_argument: ClassVar[str] = ""
    # 工作区对有些工具只是「用 pose: 对象时需要」的可选项，不是每次调用都必须有。
    workspace_optional: ClassVar[bool] = False
    # 有些工具允许调用方不提供当前会话；是否允许由具体工具说明。
    session_optional: ClassVar[bool] = False
    # 收工具登记表本身的参数名。
    #
    # 别的工具拿登记表是为了写条目；它拿的是**注册表**，只为读一件事：哪些工具
    # 被 `tools.toml` 关掉了。不读这个的话，它会对着被关掉的工具说「已装入」——
    # 实测模型照着这句话去调，撞上禁用文案后转去用 bash 自己实现了一遍。
    registry_argument: ClassVar[str] = ""
    # 本次工作目录由循环层注入，文件登记不能取进程 cwd 推断权限范围。
    root_argument: ClassVar[str] = ""
    root_optional: ClassVar[bool] = False

    @abstractmethod
    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """执行一次工具调用。"""

    async def execute(
        self,
        arguments: dict[str, Any],
        context: Any = None,
        task_state: Any = None,
        session: Any = None,
        invocation: str = "",
        evidence: Any = None,
        viewer: Any = None,
        spawner: Any = None,
        event_runtime: Any = None,
        cache: Any = None,
        registry: Any = None,
        workspace: Any = None,
        root: Path | None = None,
        on_arguments: Callable[[dict[str, Any]], None] | None = None,
    ) -> ToolResult:
        """内核唯一的调用入口：注入 context、任务状态、证据收集器与结构服务之后再走 `run`。

        **注入放在这一层而不是各工具内部**：注册表里那五个文件工具不需要 context，
        让它们各自记得「有人会传 context 进来」是多余的负担。这里统一按
        `context_argument` / `task_argument` / `evidence_argument` / `viewer_argument`
        决定要不要塞，工具作者只写自己真正用到的东西。

        声明了某一类参数、而这一类又是 None 时**报装配问题**而不是抛参数错：
        这一路只可能是内核漏传，模型改自己的参数救不回来。

        `on_arguments` 是给循环层的一个回执：**注入之前**那份参数（也就是模型
        （或用户）实际给出来的），交给它记下来。界面与网页端看到的必须还是模型
        给的那一份——把登记表这类内核对象塞进 `Part.tool_input`，同一份调用在
        两个入口就会显示成两种样子。
        """
        if on_arguments is not None:
            on_arguments(dict(arguments))
        for name, value, what in (
            (self.context_argument, context, "会话登记表"),
            (self.task_argument, task_state, "任务状态"),
            (self.session_argument, session, "当前会话"),
            (self.invocation_argument, invocation, "调用标识"),
            (self.evidence_argument, evidence, "证据收集器"),
            (self.viewer_argument, viewer, "本地结构服务"),
            (self.spawn_argument, spawner, "子 agent 派发器"),
            (self.event_argument, event_runtime, "事件运行时"),
            (self.cache_argument, cache, "读取缓存"),
            (self.registry_argument, registry, "工具注册表"),
            (self.workspace_argument, workspace, "科研工作区"),
            (self.root_argument, root, "任务工作目录"),
        ):
            if not name:
                continue
            if value is None:
                if (
                    (name == self.workspace_argument and self.workspace_optional)
                    or (name == self.session_argument and self.session_optional)
                    or (name == self.root_argument and self.root_optional)
                    or name == self.cache_argument
                ):
                    continue
                return ToolResult(
                    output=(
                        f"内核装配问题：{self.spec.name} 需要{what}，"
                        "但这次调用没有拿到。这是程序侧的问题，不是参数写错，重试无用。"
                    ),
                    failed=True,
                    failure_kind=FailureKind.INTERNAL,
                )
            arguments = {**arguments, name: value}
        return await self.run(arguments)


class ToolRegistry:
    """工具登记表，按名字查找。

    `disabled` 里的工具**根本不进来**：不装进注册表，也就不在 `specs()` 给出的
    工具清单里，模型看不到它。这与「装进来但调用时拒绝」是两件事——
    后者模型会一直重试，上下文里攒下一串失败记录；前者它连这个工具存在都不知道。

    禁用清单的读法见 `permission.load_disabled`，配置在 `.vsagent/tools.toml`，
    应用里用 `/tools` 面板改（改完由 `app.toggle_tool` 重装注册表，不必重启）。
    这里只负责一件事：把清单里那些名字挡在门外。放在注册表而不是装配处，
    是因为装配处有八次 `register` 调用，逐个加判断会漏；一个入口收口最省事。
    """

    def __init__(self, disabled: frozenset[str] | set[str] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        self.disabled: frozenset[str] = frozenset(disabled or ())

    def register(self, tool: Tool) -> None:
        """登记一个工具；它在禁用清单里时不登记，名字重复时直接抛错。"""
        name = tool.spec.name
        if name in self.disabled:
            return
        if name in self._tools:
            raise ValueError(f"工具名字重复：{name}")
        self._tools[name] = tool

    def get(self, name: str) -> Tool | None:
        """按名字取工具，没有登记时返回 None。"""
        return self._tools.get(name)

    def names(self) -> list[str]:
        """已装工具的名字，按装配顺序。"""
        return list(self._tools)

    def specs(
        self,
        exclude: frozenset[str] | set[str] | None = None,
        *,
        only: frozenset[str] | set[str] | tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """工具的参数模式，直接作为请求体的 tools 字段。

        `only` 是**只发给模型看**的名字：配置里的角色名单靠它落地。`None` 表示
        不过滤（调试与回滚）。`exclude` 留给开关文件关掉的那些。
        过滤按**装配顺序**遍历：顺序影响模型选哪个工具，不能因为调用方传进来
        一个集合就变掉。
        """
        return [
            tool.spec.to_openai()
            for name, tool in self._tools.items()
            if (only is None or name in only) and (not exclude or name not in exclude)
        ]


_TYPE_CHECKS: dict[str, tuple[type, str]] = {
    "string": (str, "字符串"),
    "array": (list, "数组"),
    "object": (dict, "对象"),
    "boolean": (bool, "真假值"),
}


def argument_error(spec: ToolSpec, arguments: dict[str, Any]) -> str:
    """按参数模式检查必填项、类型、取值范围与嵌套结构，返回错误说明，合格时返回空字符串。

    模型给出的参数不合格时，这条说明会被写成工具结果回灌，是它下一轮自我纠正的输入。
    """
    return _check_object(spec.parameters, arguments)


def _check_object(schema: dict[str, Any], arguments: dict[str, Any]) -> str:
    """检查一层对象的必填项、未知键与每个已知键。"""
    properties = schema.get("properties") or {}
    for name in schema.get("required") or []:
        if name not in arguments:
            return f"缺少参数 {name}"
    if schema.get("additionalProperties") is False:
        for name in arguments:
            if name not in properties:
                return f"参数 {name} 不在允许的范围内"
    for name, value in arguments.items():
        declared = properties.get(name)
        if not declared:
            continue
        error = _check_value(name, declared, value)
        if error:
            return error
    return ""


def _check_value(name: str, declared: dict[str, Any], value: Any) -> str:
    """检查一个已知参数的值。没有声明类型的模式不检查这一项。"""
    kinds = declared.get("type")
    types = [kind for kind in (kinds if isinstance(kinds, list) else [kinds]) if kind]
    if types:
        expected = _expected_type(types, value)
        if expected:
            return f"参数 {name} 应当是{expected}"
    choices = declared.get("enum")
    if choices and value not in choices:
        return f"参数 {name} 只能是 {choices} 之一"
    if declared.get("type") == "object" and isinstance(value, dict):
        return _check_object(declared, value)
    if declared.get("type") == "array" and isinstance(value, list):
        items = declared.get("items") or {}
        for index, item in enumerate(value):
            error = _check_value(f"{name}[{index}]", items, item)
            if error:
                return error
    return ""


def _expected_type(types: list[Any], value: Any) -> str:
    """值不符合声明的类型时返回类型的说法，符合时返回空字符串。"""
    if "null" in types and value is None:
        return ""
    for type_name in types:
        if type_name != "null" and _match(type_name, value):
            return ""
    return _describe(types[0])


def _match(type_name: Any, value: Any) -> bool:
    """一个值是否属于声明的那一种类型。"""
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_name == "boolean":
        return isinstance(value, bool)
    check = _TYPE_CHECKS.get(type_name)
    if check is None:
        return True
    expected, _ = check
    return isinstance(value, expected)


def _describe(type_name: Any) -> str:
    """把一种声明类型说成一句话里的说法。"""
    if type_name == "integer":
        return "整数"
    if type_name == "number":
        return "数字"
    check = _TYPE_CHECKS.get(type_name)
    return check[1] if check else str(type_name)


def terminate_tree(process: asyncio.subprocess.Process) -> None:
    """终止一条命令以及它自己再起的那些子进程。

    shell 会再起一层子进程，只结束 shell 那一个进程的话，真正干活的那个会留下来。
    Windows 有 `taskkill /T` 能把整棵树带走；POSIX 没有等价的单条命令，所以
    **起进程时就把它放进自己的会话**（`start_new_session=True`，见 `BashTool.run`），
    这里按进程组杀。不建会话的话 `kill()` 只杀掉 shell，孙子进程会被 init 收养、
    继续跑完并写出它那一步的产物——取消看上去生效了，实际上没有。
    """
    if process.returncode is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
        return
    try:
        # 建会话之后 pgid 等于 pid，所以拿 pid 当进程组号。
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        # 没有以 pid 命名的进程组：这条进程不是按 `start_new_session` 起的
        # （外部调用方漏了那个开关）。退回只杀它自己，至少不让它占着管道继续跑。
        process.kill()
    except OSError:
        process.kill()


def release_pipes(process: asyncio.subprocess.Process) -> None:
    """把子进程那一侧的管道收掉。

    命令是被终止的时候，读不一定走到结尾，管道会留到事件循环关掉之后才被回收，
    那一刻由析构函数报出"没有关闭的传输"。
    """
    transport = process._transport
    if transport is not None:
        transport.close()


# 解码子进程输出时按顺序试的编码。
#
# 为什么不是一个 UTF-8 了事：Windows 上命令解释器的输出走的是**活动代码页**，
# 简体中文环境里是 936（GBK）。`certutil`、`dir /T:W`、`ping`、`where` 这些
# 自带中文提示的命令吐出来的是 GBK 字节，按 UTF-8 解会得到一串 U+FFFD
# （现场：`.probe` 里 `ses_0031` 的 `certutil -hashfile` 那一条，
# 「哈希:」「命令成功完成。」整段变成 ``）。
#
# 顺序是「先严后宽」：UTF-8 严格解码不轻易成功，只有真 UTF-8 才走得通；
# 失败再试 GBK。这样纯 ASCII 输出两种都过（等价），而含中文的输出各归各位。
# 最后仍然失败时用 UTF-8 + replace 兜底，保证这一层不会因为编码把命令结果整个丢掉。
OUTPUT_ENCODINGS = ("utf-8", "gbk", "cp936", "big5")


def decode_output(raw: bytes) -> str:
    """把子进程输出的字节解成文本。

    逐种编码**严格**试一遍，第一种解得通的就用。全试不通时退回
    UTF-8 + `replace`：宁可留几个替换字符，也不能让调用方拿不到任何输出——
    工具输出是模型下一步的依据，抛异常等于把这条命令的结果整条抹掉。
    """
    for encoding in OUTPUT_ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# 字节序标记与它对应的编码。顺序**从长到短**：UTF-32 的标记前两个字节与 UTF-16 一样，
# 短的排在前面会把 UTF-32 认成 UTF-16，解出来满屏 NUL。
_BOMS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def decode_text(raw: bytes) -> str | None:
    """把文件字节解成文本；确实不是文本时返回 None。

    为什么要先看字节序标记：Windows 上 `cmd` 的 `>` 重定向写出的是**带标记的 UTF-16**，
    按 UTF-8 解必然失败——而那种文件恰恰是模型自己刚重定向出来的，于是它拿到
    「不是文本文件」之后只好改用 bash 一段段打印，白花好几步
    （现场：`ses_0037` 第 16~22 步，七步里六步耗在这上面）。

    标记认不出来时，再按 `OUTPUT_ENCODINGS` 逐种**严格**试。试之前先挡掉二进制：
    没有标记又夹着 NUL 字节的直接判成不是文本，免得 GBK 那种宽松编码把二进制
    解成一片乱码交出去——那比说一句「读不出来」更误导。

    **换行要归一成 `\\n`**：这是 `Path.read_text` 的通用换行语义，改用 `read_bytes`
    之后必须自己补回来。Windows 上 `write_text` 会把 `\\n` 写成 `\\r\\n`，不归一的话
    `\\r` 就留在每行末尾——`endswith("丙")` 这类判断会莫名其妙地失配
    （改这一处时踩到过：`check_file_tools` 里「文件里的三行都读出来」当场报出来）。
    """
    for mark, encoding in _BOMS:
        if raw.startswith(mark):
            try:
                return _normalize_newlines(raw.decode(encoding))
            except UnicodeDecodeError:
                return None
    if b"\x00" in raw[:8192]:
        return None
    for encoding in OUTPUT_ENCODINGS:
        try:
            return _normalize_newlines(raw.decode(encoding))
        except UnicodeDecodeError:
            continue
    return None


def _normalize_newlines(text: str) -> str:
    """三种换行都归一成 `\\n`，与 `Path.read_text` 的通用换行一致。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def clip_bash_output(
    text: str,
    limit: int = BASH_OUTPUT_CHARS,
    head: int = BASH_OUTPUT_HEAD,
    tail: int = BASH_OUTPUT_TAIL,
) -> str:
    """把超长输出压成「开头 + 省略说明 + 结尾」，没超限就原样返回。

    说明里必须写清三件事：省掉了多少、完整输出有多大、怎么只看中间那段。
    少写一句，模型就会把「看见的」当成「全部的」——本仓的领域工具纪律里
    「返回要有预算」说的就是这一条。
    """
    if len(text) <= limit:
        return text
    kept = head + tail
    if kept >= len(text):
        return text
    omitted = len(text) - kept
    total_lines = text.count("\n") + 1
    omitted_lines = text[head : len(text) - tail].count("\n")
    # 单行输出（压缩过的 JSON、minified 脚本）省掉的是「行内的一段」，
    # 写成「约 0 行」会让人以为什么都没省。
    dropped = f"{omitted:,} 字符" + (f" / 约 {omitted_lines:,} 行" if omitted_lines else "")
    return (
        f"{text[:head]}\n"
        f"…（中间省略 {dropped}；"
        f"完整输出 {len(text):,} 字符 / {total_lines:,} 行。"
        f"要中间那段就重跑一次，接 `| head -n 200`、`| tail -n 200` 或 "
        f"`| grep 关键词`，别整段打印）\n"
        f"{text[-tail:]}"
    )


class BashTool(Tool):
    """执行一条 shell 命令，把标准输出与标准错误合并作为结果。

    中断生成时协程会在等待子进程的那一处被取消，两个出口都把整棵进程树收掉。
    """

    spec = ToolSpec(
        name="bash",
        description=(
            "执行当前任务需要的命令、Python 脚本或专业计算程序。可按任务直接选择获准的方法，"
            "无需先尝试专用工具。每次调用使用独立进程，工作目录和环境变量不会自动延续。"
            "执行前核对输入、输出位置及授权范围。文件读取、搜索、编写和修改可使用对应文件工具。"
            "返回程序输出与执行状态，必要时检查实际产物。不得借命令访问未授权目录、"
            "绕过审批或修改共享登记表。默认 600 秒超时，超时会杀掉整棵进程树；"
            "非零退出码不算异常，按输出判断。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": (
                        "要执行的命令。换目录写 `cd 目录 && 命令`，不要拆成两次调用；"
                        "只读命令也走这里。示例：`ls -la runs | head`"
                    ),
                }
            },
            "required": ["command"],
        },
    )
    primary_argument = "command"
    session_argument = "session"
    session_optional = True
    cache_argument = "cache"

    def __init__(self, cwd: Path | None = None, timeout: float = BASH_TIMEOUT) -> None:
        self.cwd = cwd
        self.timeout = timeout

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """执行命令。非零退出码不算异常，它和输出一起交给模型判断。"""
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ToolError("缺少参数 command")
        started = time.monotonic()
        digest = hashlib.sha256(command.encode("utf-8")).hexdigest()
        session = arguments.get("session")
        cache = arguments.get("cache")
        task = None
        if session is not None:
            from vsagent.core.agent.execution.workspace import workspace_for

            task = workspace_for(session)
        isolated = False
        sandbox_meta: dict[str, Any] = {"backend": "none", "directory": False}
        runtime_meta: dict[str, Any] = {}
        argv = ["/bin/bash", "-c", command]
        cwd = Path(task.work) if task is not None else self.cwd
        if task is not None:
            from vsagent.core.agent.execution import scientific_runtime
            from vsagent.core.agent.execution.sandbox import Sandbox

            runtime = scientific_runtime.runtime_state(task)
            runtime_meta = runtime.public_dict()
            argv, isolated, sandbox_meta = Sandbox(
                task, manifest=runtime.manifest
            ).wrap(command)
            cwd = None if isolated else task.work
        # POSIX 上让子进程自成会话，`terminate_tree` 才能按进程组把孙子进程一起收掉。
        # Windows 不支持这个开关，那边靠 taskkill /T。
        extra: dict[str, Any] = {} if sys.platform == "win32" else {"start_new_session": True}
        if sys.platform == "win32":
            process = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(cwd) if cwd else None,
                **extra,
            )
        else:
            # 工具名叫 bash，就用 bash 解释：`/bin/sh` 不认 `[[ ]]`、数组与 `pipefail`，
            # 模型按 bash 写出来的命令会在无关处失败。
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(cwd) if cwd else None,
                **extra,
            )
        if cache is not None:
            cache.invalidate(reason="bash")
        stdout = await self._collect(process)
        # 封顶放在这里而不是交给装配器：工具结果是「这一步看见了什么」的原文，
        # 之后每一步都要重发，进来多少就留多少。
        raw_output = decode_output(stdout).strip()
        output = clip_bash_output(raw_output)
        clipped = output != raw_output
        return ToolResult(
            output=output or "（命令没有输出）",
            failed=process.returncode != 0,
            meta={
                "command_sha256": digest,
                "duration_ms": round((time.monotonic() - started) * 1000),
                "exit_code": process.returncode,
                "cancelled": False,
                "truncated": clipped,
                # 截断前可观测量：只记数字，不保留被截掉的正文。
                "observed_chars": len(raw_output),
                "observed_lines": raw_output.count("\n") + 1 if raw_output else 0,
                "returned_chars": len(output),
                "truncation_reason": "bash_output_limit" if clipped else "",
                # 生成端截掉的正文没有另存；只能按提示缩小范围重跑定位。
                "original_locatable": not clipped,
                "isolated": isolated,
                "sandbox": sandbox_meta,
                "runtime": runtime_meta,
            },
        )

    async def _collect(self, process: asyncio.subprocess.Process) -> bytes:
        """等命令结束并收下它的输出。超时与被取消都把整棵进程树收掉，再原样报出去。

        收输出这一步单独放在一个任务里，外面那层等它时被取消不会连带取消它：它被取消的话
        读不到进程结束，管道要留到事件循环关闭之后才回收，那时由析构函数报出没关的传输。
        """
        collect = asyncio.ensure_future(process.communicate())
        try:
            stdout, _ = await asyncio.wait_for(asyncio.shield(collect), self.timeout)
        except TimeoutError as error:
            terminate_tree(process)
            await collect
            raise ToolError(
                f"命令超过 {self.timeout:g} 秒没有结束，已经终止；"
                "长任务请分小段跑或放到后台，再回来查结果"
            ) from error
        except asyncio.CancelledError:
            terminate_tree(process)
            await collect
            raise
        finally:
            release_pipes(process)
        return stdout


def _read_suffix(total: int, end: int) -> str:
    if end >= total:
        return ""
    return f"\n（后面还有 {total - end} 行，接着读用 offset={end + 1}）"


def _read_page(lines: list[str], offset: int, total: int) -> tuple[str, int, int]:
    """按模型单次输出上限装下连续的完整行，返回正文、末行号与下一段的 offset。"""
    chosen: list[str] = []
    for line in lines:
        candidate = [*chosen, line]
        end = offset + len(candidate) - 1
        body = number_lines("\n".join(candidate), start=offset)
        if len(body) + len(_read_suffix(total, end)) <= MODEL_OUTPUT_LIMIT:
            chosen = candidate
            continue
        if chosen:
            break
        # 单行本身就超过上限时只能截短这一行并说明原因，否则模型会在同一行上反复重读。
        tail = f"；继续下一行用 offset={offset + 1}" if offset < total else ""
        note = (
            f"\n（第 {offset} 行本身超过 {MODEL_OUTPUT_LIMIT} 字符上限，"
            f"已截断显示；请用 grep 或 bash 取其中一段{tail}）"
        )
        prefix = f"{offset:>{max(LINE_NUMBER_WIDTH, len(str(offset)))}} | "
        room = max(MODEL_OUTPUT_LIMIT - len(prefix) - len(note), 0)
        end = offset
        next_offset = offset + 1 if offset < total else 0
        return prefix + line[:room] + note, end, next_offset
    if not chosen:
        return "", offset - 1, 0
    end = offset + len(chosen) - 1
    body = number_lines("\n".join(chosen), start=offset)
    if end < total:
        return body + _read_suffix(total, end), end, end + 1
    return body, end, 0


def _session_step(session: Any) -> int:
    """当前会话正在执行的步号；取不到时返回 0，调用方会省略步号。"""
    if session is None:
        return 0
    for message in reversed(getattr(session, "messages", ()) or ()):
        for part in reversed(getattr(message, "parts", ()) or ()):
            if getattr(part, "type", None) is not PartType.STEP_START:
                continue
            raw = str(getattr(part, "text", "") or "").strip()
            head = raw.split("·", 1)[0].strip()
            if head.isdigit():
                return int(head)
    return 0


class _ReadProblem(Exception):
    """读取给不出内容：路径不存在、不是文本、超出上限等。"""


class ReadTool(Tool):
    """读一个文本文件，输出带绝对行号。

    目录、二进制文件、不存在的路径都返回说清楚原因的失败，而不是抛异常：
    模型看到原因之后会自己换个路径再试。
    """

    spec = ToolSpec(
        name="read",
        description=(
            "当你要看一个文件的内容时用它。要看已经移出上下文的会话某一步，用 `read_turn`；"
            "要读已保存的工具结果（折叠占位或省略提示里的 result_id）时，传 result_id，"
            "可用 selector 按行区间、字符区间、记录或 JSON 字段取回片段；"
            "要读本地语料原文用 `corpus action=read`；要读论文正文用 `literature action=read`。"
            "读取文件时每行带文件里的绝对行号，默认最多 2000 行；用 offset 与 limit 读其中一段。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径，相对路径按工作目录；按 result_id 读结果时不填"},
                "result_id": {
                    "type": "string",
                    "description": "已保存结果的引用编号（如 result_xxxxxxxx）；与 path 二选一",
                },
                "version": {
                    "type": "string",
                    "description": "可选：要求读取的结果版本；不匹配会拒绝",
                },
                "selector": {
                    "type": "object",
                    "description": (
                        "按 result_id 读取时的范围选择器：kind=lines（start/end 行号，1 起）、"
                        "chars（start/end 字符，0 起）、records/record（index 从 1 起）、"
                        "field（JSON path 或 column+record）、full；默认 full"
                    ),
                },
                "kind": {
                    "type": "string",
                    "description": "等价于 selector.kind：lines / chars / records / record / field / full",
                },
                "lines": {
                    "type": ["string", "integer"],
                    "description": "行范围简写，如 1 或 1-20；等价于 selector={kind:lines,start/end}",
                },
                "chars": {
                    "type": "string",
                    "description": "字符范围简写，如 0-4000 或 4000-；等价于 selector={kind:chars,...}",
                },
                "record": {
                    "type": ["string", "integer"],
                    "description": "记录序号（从 1 起）的简写；与 column 同用时按字段读取",
                },
                "field": {
                    "type": "string",
                    "description": "JSON 字段路径的简写，如 field=obj.distance",
                },
                "column": {
                    "type": "string",
                    "description": "CSV/表格列名的简写",
                },
                "index": {
                    "type": ["string", "integer"],
                    "description": "记录序号的别名（从 1 起）",
                },
                "start": {
                    "type": ["string", "integer"],
                    "description": "范围起点，与 kind/lines/chars 同用",
                },
                "end": {
                    "type": ["string", "integer"],
                    "description": "范围终点，与 kind/lines/chars 同用",
                },
                "offset": {
                    "type": "integer",
                    "description": "起始行号，从 1 数起；默认 1",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多行数，默认 2000",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "用户明确要求刷新时重新读取，默认 false",
                },
            },
            "additionalProperties": False,
        },
    )
    primary_argument = "path"
    session_argument = "session"

    cache_argument = "cache"
    invocation_argument = "invocation"

    def __init__(self, cwd: Path | None = None, limit: int = READ_LIMIT) -> None:
        self.cwd = cwd
        self.limit = limit

    @staticmethod
    def _scope(session: Any) -> Any:
        if session is None:
            return None
        from vsagent.core.agent.execution.workspace import is_task_workspace

        if not is_task_workspace(session):
            return None
        from vsagent.core.agent.execution.pocket_scope import scope_for
        from vsagent.core.paths import project_root

        return scope_for(session, project_root())

    def _resolve(self, session: Any, raw: str) -> tuple[Path, Any]:
        scope = self._scope(session)
        if scope is None:
            return resolve_path(self.cwd, raw), None
        try:
            path = scope.read_path(raw)
        except ToolError as error:
            raise _ReadProblem(str(error)) from error
        permitted, reason = scope.permitted("read", {"path": str(path)})
        if not permitted:
            raise _ReadProblem(reason)
        return path, scope

    async def _read_output(self, path: Path, offset: int, limit: int) -> tuple[str, dict[str, Any]]:
        if not path.exists():
            log_read(path, purpose="tool.read", ok=False, detail="文件不存在")
            raise _ReadProblem(f"文件不存在：{path}")
        if path.is_dir():
            log_read(path, purpose="tool.read", ok=False, detail="是目录")
            raise _ReadProblem(f"{path} 是目录，读它需要给出具体的文件名")
        if not path.is_file():
            log_read(path, purpose="tool.read", ok=False, detail="不是普通文件")
            raise _ReadProblem(f"{path} 不是普通文件，读不出来")
        size = path.stat().st_size
        if size > MAX_READ_BYTES:
            log_read(path, purpose="tool.read", ok=False, size=size, detail="超过读取上限")
            raise _ReadProblem(
                f"{path} 有 {size / 1024 / 1024:.1f} MB，超过 "
                f"{MAX_READ_BYTES // 1024 // 1024} MB 上限；"
                "先用 grep 定位，或换一个更小的文件"
            )
        try:
            blob = await asyncio.to_thread(path.read_bytes)
        except OSError as error:
            log_read(path, purpose="tool.read", ok=False, detail=f"{type(error).__name__}：{error}")
            raise _ReadProblem(f"读 {path} 出错：{error}") from error
        text = decode_text(blob)
        if text is None:
            log_read(path, purpose="tool.read", ok=False, size=len(blob), detail="不是文本文件")
            raise _ReadProblem(f"{path} 不是文本文件，读不出来")
        log_read(path, purpose="tool.read", size=len(blob))
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        total = len(lines)
        if offset > total and total:
            raise _ReadProblem(f"{path} 只有 {total} 行，读不到第 {offset} 行")
        window = lines[offset - 1 : offset - 1 + limit]
        if not window:
            return "", {"offset": offset, "end": offset - 1, "next_offset": 0}
        output, end, next_offset = _read_page(window, offset, total)
        return output, {"offset": offset, "end": end, "next_offset": next_offset}

    @staticmethod
    def _as_int(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value.strip())
        return None

    @classmethod
    def _range_selector(cls, kind: str, raw: Any) -> dict[str, Any]:
        """把 `lines=1` / `chars=0-4000` 这类提示简写转成选择器。"""
        if isinstance(raw, int) and not isinstance(raw, bool):
            return {"kind": kind, "start": raw}
        text = str(raw or "").strip()
        if "-" in text:
            left, _, right = text.partition("-")
            start = cls._as_int(left)
            end = cls._as_int(right)
            selector: dict[str, Any] = {"kind": kind, "start": start if start is not None else 0}
            if end is not None:
                selector["end"] = end
            return selector
        value = cls._as_int(text)
        if value is None:
            return {"kind": "full"}
        return {"kind": kind, "start": value}

    @classmethod
    def _selector_from_flat(cls, arguments: dict[str, Any]) -> dict[str, Any]:
        for key, kind in (("lines", "lines"), ("chars", "chars")):
            if arguments.get(key) is not None:
                return cls._range_selector(kind, arguments.get(key))
        record = arguments.get("record", arguments.get("index"))
        column = arguments.get("column")
        field = arguments.get("field")
        if field:
            selector: dict[str, Any] = {"kind": "field", "path": str(field)}
            record_value = cls._as_int(record)
            if record_value is not None:
                selector["record"] = record_value
            if column:
                selector["column"] = str(column)
            return selector
        if record is not None and not column:
            value = cls._as_int(record)
            return {"kind": "record", "index": value} if value is not None else {"kind": "full"}
        if record is not None and column:
            selector = {"kind": "field", "column": str(column)}
            value = cls._as_int(record)
            if value is not None:
                selector["record"] = value
            return selector
        kind = str(arguments.get("kind") or "").strip()
        if kind:
            selector = {"kind": kind}
            for key in ("start", "end", "index", "record"):
                value = cls._as_int(arguments.get(key))
                if value is not None:
                    selector["index" if key == "record" else key] = value
            if kind == "field":
                selector["path"] = str(arguments.get("field") or "")
                if arguments.get("column"):
                    selector["column"] = str(arguments.get("column"))
            return selector
        return {"kind": "full"}

    async def _read_result(self, arguments: dict[str, Any]) -> ToolResult:
        """按 C3 result_id 读取已保存结果的指定片段。"""
        result_id = str(arguments.get("result_id") or "").strip()
        selector = arguments.get("selector")
        if selector is None:
            selector = self._selector_from_flat(arguments)
        if not isinstance(selector, dict):
            return ToolResult(output="参数 selector 应当是对象，例如 {kind: lines, start: 1, end: 20}", failed=True)
        session = arguments.get("session")
        cache = arguments.get("cache")
        store = getattr(cache, "result_store", None) if cache is not None else None
        if store is None:
            return ToolResult(
                output="当前会话没有装配结果存储，不能按 result_id 读取；请改用 read_turn。",
                failed=True,
            )
        from vsagent.core.agent.execution.read_cache import ResultReadService, tool_allowed

        authorized = tool_allowed(session, "read") if session is not None else True
        service = ResultReadService(store, cache, read_entry="read")
        caller_session = str(getattr(session, "id", "") or "") or None
        caller_task = str(getattr(session, "task_id", "") or "") or None
        attempt = int(getattr(session, "task_attempt", 0) or 0)
        try:
            payload = await service.read(
                result_id,
                dict(selector),
                caller_session_id=caller_session,
                caller_task_id=caller_task,
                attempt=attempt,
                expected_version=str(arguments.get("version") or ""),
                authorized=authorized,
                refresh=arguments.get("refresh") is True,
            )
        except Exception as error:  # noqa: BLE001 - 读取失败要给模型可读原因
            return ToolResult(output=f"读取结果 {result_id} 出错：{error}", failed=True)
        status = str(payload.get("status") or "")
        result_version = str(payload.get("version") or "")
        if status != "ok":
            reason = str(payload.get("reason") or status or "denied")
            try:
                log_read(
                    result_id,
                    purpose="tool.read_result",
                    ok=False,
                    detail=reason,
                )
            except Exception:  # noqa: BLE001
                pass
            return ToolResult(
                output=f"结果 {result_id} 不可读取：{reason}",
                failed=True,
                meta={
                    "read_result": True,
                    "read_result_id": result_id,
                    "read_version": result_version,
                    "read_status": status or "denied",
                    "reason": reason,
                },
            )
        content = str(payload.get("content") or "")
        notice = str(payload.get("notice") or "").strip()
        if notice and notice not in content:
            content = f"{content}\n{notice}" if content else notice
        return ToolResult(
            output=content,
            meta={
                "read_result": True,
                "read_result_id": result_id,
                "read_version": result_version,
                "read_status": "ok",
                "replay": str(payload.get("replay") or "full"),
                "cache_hit": bool(payload.get("cache_hit")),
                "complete": bool(payload.get("complete")),
                "content_suppressed": bool(payload.get("content_suppressed")),
                "visible_ranges": payload.get("visible_ranges") or [],
                "omitted_ranges": payload.get("omitted_ranges") or [],
            },
        )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """读出文件内容；arguments 带 result_id 时改从结果存储按片段读取。"""
        result_ref = arguments.get("result_id")
        if isinstance(result_ref, str) and result_ref.strip():
            return await self._read_result(arguments)
        raw = arguments.get("path")
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("缺少参数 path 或 result_id")
        session = arguments.get("session")
        offset = arguments.get("offset")
        if offset is None:
            offset = 1
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 1:
            raise ToolError("参数 offset 应当是大于 0 的整数")
        limit = arguments.get("limit")
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
        ):
            raise ToolError("参数 limit 应当是大于 0 的整数")
        if limit is None:
            limit = self.limit
        try:
            path, scope = self._resolve(session, raw)
        except _ReadProblem as error:
            return ToolResult(output=str(error), failed=True)
        cache = arguments.get("cache")
        invocation = str(arguments.get("invocation") or "")
        refresh = arguments.get("refresh") is True
        if cache is None:
            try:
                output, meta = await self._read_output(path, offset, limit)
            except _ReadProblem as error:
                return ToolResult(output=str(error), failed=True)
            return ToolResult(output=output, meta=meta)

        from vsagent.core.agent.execution.read_cache import (
            file_version,
            request_key,
            tool_allowed,
            tool_scope,
        )

        version = file_version(path)
        where = f"read {path} 第 {offset} 行起"
        summary = f"{path.name} 第 {offset} 行起"
        key = request_key(
            caller_id=str(getattr(session, "id", "") or ""),
            target_id=str(getattr(session, "id", "") or ""),
            task_id=str(getattr(session, "task_id", "") or ""),
            attempt=int(getattr(session, "task_attempt", 0) or 0),
            auth=tool_scope(session, "read") if session is not None else (),
            tool="read",
            params={"path": str(path), "offset": offset, "limit": limit},
        )

        def valid() -> bool:
            if session is None:
                return True
            if not tool_allowed(session, "read"):
                return False
            if scope is None:
                return True
            permitted, _reason = scope.permitted("read", {"path": str(path)})
            return permitted

        async def loader() -> str:
            output, _meta = await self._read_output(path, offset, limit)
            return output

        try:
            answer = await cache.fetch(
                key,
                version=version,
                loader=loader,
                valid=valid,
                version_now=lambda: file_version(path),
                where=where,
                summary=summary,
                invocation=invocation,
                refresh=refresh,
            )
        except _ReadProblem as error:
            return ToolResult(output=str(error), failed=True)
        except Exception as error:  # noqa: BLE001 - 读取失败要给模型可读原因
            return ToolResult(output=f"读 {path} 出错：{error}", failed=True)
        if answer.denied:
            return ToolResult(output="权限已撤回或路径已不在本次任务范围，不能读取。", failed=True)
        if answer.stale:
            return ToolResult(
                output="读取期间文件发生变化，这次结果没有采用；请重新读取。",
                failed=True,
            )
        return ToolResult(
            output=answer.output,
            meta={
                "path": str(path),
                "offset": offset,
                "cache": "hit" if answer.hit else "miss",
                "replay": answer.replay or "full",
            },
        )
class WriteTool(Tool):
    """把内容写进一个文件，父目录不存在时一并建出来。

    整份覆盖。只想改一处时用 patch。
    """

    spec = ToolSpec(
        name="write",
        description=(
            "新建文件、或整份重写一个文件时用它：原有的内容会被整份替换掉，覆盖之后"
            "不可撤销。父目录不存在时会自动建出来。只改其中一处时用 `patch` 更安全。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径，相对路径按工作目录"},
                "content": {"type": "string", "description": "写入的完整内容"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    )
    primary_argument = "path"
    session_argument = "session"
    session_optional = True
    cache_argument = "cache"

    def __init__(self, cwd: Path | None = None) -> None:
        self.cwd = cwd

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """写入文件。"""
        raw = arguments.get("path")
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("缺少参数 path")
        content = arguments.get("content")
        if not isinstance(content, str):
            raise ToolError("缺少参数 content")
        try:
            path, _scope = _resolve_for_tool(
                arguments.get("session"), raw, write=True, fallback=self.cwd
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        cache = arguments.get("cache")
        if cache is not None:
            cache.invalidate(reason="write")
        if path.is_dir():
            return ToolResult(output=f"{path} 是目录，写不进去", failed=True)
        before = ""
        existed = path.exists()
        if existed:
            try:
                before = await asyncio.to_thread(path.read_text, encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                before = ""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_text, content, encoding="utf-8")
        except OSError as error:
            return ToolResult(output=f"写 {path} 出错：{error}", failed=True)
        added, removed = change_counts(before, content)
        rows = count_lines(content)
        action = "改写" if existed else "新建"
        return ToolResult(
            output=f"已{action} {path}，现在有 {rows} 行",
            added=added,
            removed=removed,
        )


class PatchTool(Tool):
    """把文件里唯一出现的一段文字换成另一段。

    命中零处或多处都算失败：改错地方比不改更麻烦，模型应当给出更长的一段把位置定下来。
    """

    spec = ToolSpec(
        name="patch",
        description=(
            "改文件里的一处时用它，不要整份重写（那是 `write`，覆盖后不可撤销）。"
            "old 必须在文件里唯一出现，出现零次或多次都会失败；"
            "失败时把 old 写长一些，带上前后几行把位置定下来。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径，相对路径按工作目录"},
                "old": {"type": "string", "description": "被替换的文字，须在文件里唯一出现"},
                "new": {"type": "string", "description": "替换文字；空串表示删除"},
            },
            "required": ["path", "old", "new"],
            "additionalProperties": False,
        },
    )
    primary_argument = "path"
    session_argument = "session"
    session_optional = True
    cache_argument = "cache"

    def __init__(self, cwd: Path | None = None) -> None:
        self.cwd = cwd

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """替换文件里的一段文字。"""
        raw = arguments.get("path")
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("缺少参数 path")
        old = arguments.get("old")
        if not isinstance(old, str) or not old:
            raise ToolError("缺少参数 old")
        new = arguments.get("new")
        if not isinstance(new, str):
            raise ToolError("缺少参数 new")
        try:
            path, _scope = _resolve_for_tool(
                arguments.get("session"), raw, write=True, fallback=self.cwd
            )
        except ToolError as error:
            return ToolResult(output=str(error), failed=True)
        cache = arguments.get("cache")
        if cache is not None:
            cache.invalidate(reason="patch")
        if not path.exists():
            return ToolResult(output=f"文件不存在：{path}", failed=True)
        if path.is_dir():
            return ToolResult(output=f"{path} 是目录，改不了", failed=True)
        try:
            blob = await asyncio.to_thread(path.read_bytes)
        except OSError as error:
            return ToolResult(output=f"读 {path} 出错：{error}", failed=True)
        before = decode_text(blob)
        if before is None:
            return ToolResult(output=f"{path} 不是文本文件，改不了", failed=True)
        occurrences = before.count(old)
        if occurrences == 0:
            return ToolResult(
                output=f"在 {path} 里没有找到 old 那段文字，用 read 看清原文再改",
                failed=True,
            )
        if occurrences > 1:
            return ToolResult(
                output=f"old 在 {path} 里出现了 {occurrences} 处，把 old 写长一些只命中一处",
                failed=True,
            )
        after = before.replace(old, new, 1)
        try:
            await asyncio.to_thread(path.write_text, after, encoding="utf-8")
        except OSError as error:
            return ToolResult(output=f"写 {path} 出错：{error}", failed=True)
        added, removed = change_counts(old, new)
        rows = count_lines(after)
        return ToolResult(
            output=f"已改 {path}，这次 +{added} -{removed}，现在有 {rows} 行",
            added=added,
            removed=removed,
        )


class GrepTool(Tool):
    """按正则在一棵目录里找内容，只列出命中的行。

    默认只看代码与常见文本后缀，跳过 .git 之类的目录；
    glob 参数给出时以它为准，那时不再按后缀过滤。
    """

    spec = ToolSpec(
        name="grep",
        description=(
            "当你要在一段代码或文本里找某个标识符或模式时用它；"
            "要看命中处的上下文，再用 `read` 按行号读。"
            "按正则表达式搜索文件内容，输出命中的文件、行号与那一行。"
            "path 可以是目录也可以是单个文件；glob 用来限定文件名，"
            "不给出时只搜代码与常见文本后缀。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "正则表达式"},
                "path": {"type": "string", "description": "搜索目录或文件，默认工作目录"},
                "glob": {"type": "string", "description": "文件名通配，如 *.py"},
                "ignore_case": {"type": "boolean", "description": "不分大小写，默认否"},
                "offset": {
                    "type": "integer",
                    "description": "从第几条命中开始，默认 0；翻页用上一次的 next_offset",
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    )
    primary_argument = "pattern"
    session_argument = "session"
    session_optional = True

    def __init__(
        self,
        cwd: Path | None = None,
        limit: int = GREP_LIMIT,
        file_limit: int = GREP_FILE_LIMIT,
    ) -> None:
        self.cwd = cwd
        self.limit = limit
        self.file_limit = file_limit

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """搜一趟目录。"""
        pattern = arguments.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ToolError("缺少参数 pattern")
        flags = re.IGNORECASE if arguments.get("ignore_case") else 0
        try:
            matcher = re.compile(pattern, flags)
        except re.error as error:
            return ToolResult(output=f"正则表达式写错了：{error}", failed=True)
        offset = arguments.get("offset") or 0
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return ToolResult(output="参数 offset 应当是非负整数", failed=True)
        scope = _task_scope(arguments.get("session"))
        raw = arguments.get("path")
        if raw is None:
            root = scope.writable if scope is not None else (self.cwd or Path.cwd())
        elif not isinstance(raw, str) or not raw.strip():
            raise ToolError("参数 path 应当是字符串")
        else:
            if scope is not None:
                try:
                    root = scope.read_path(raw)
                except ToolError as error:
                    return ToolResult(output=str(error), failed=True)
                permitted, reason = scope.permitted("grep", {"path": str(root), "pattern": pattern})
                if not permitted:
                    return ToolResult(output=reason, failed=True)
            else:
                root = resolve_path(self.cwd, raw)
        if not root.exists():
            return ToolResult(output=f"路径不存在：{root}", failed=True)
        glob = arguments.get("glob")
        if glob is not None and (not isinstance(glob, str) or not glob.strip()):
            raise ToolError("参数 glob 应当是非空的字符串")
        files = (
            [root]
            if root.is_file()
            else await asyncio.to_thread(self._walk, root, glob)
        )
        page, hit_files, scanned, more, next_offset = await asyncio.to_thread(
            self._collect, files, matcher, offset, self.limit
        )
        log_read(
            root,
            purpose="tool.grep",
            detail=f"扫描 {scanned} 个文件，命中 {hit_files} 个，从第 {offset} 条起",
        )
        if scope is not None:
            summary = f"命中 {hit_files} 个文件，扫描 {scanned} 个文件。"
        else:
            summary = ""
        if not page:
            text = f"{summary}没有找到匹配 {pattern} 的行" if summary else f"没有找到匹配 {pattern} 的行"
            return ToolResult(output=text, meta={"offset": offset, "next_offset": 0})
        text = "\n".join(page)
        if more or offset:
            text += (
                f"\n（显示第 {offset + 1}–{offset + len(page)} 条；"
                f"继续用 offset={next_offset}）"
            )
        if summary:
            text = f"{summary}\n{text}"
        return ToolResult(
            output=text,
            meta={"offset": offset, "next_offset": next_offset if more else 0, "more": more},
        )

    def _walk(self, root: Path, glob: str | None) -> list[Path]:
        """列出一棵目录里该搜的文件。"""
        pattern = glob or "*"
        if glob:
            candidates = sorted(root.rglob(pattern))
        else:
            candidates = sorted(
                path
                for path in root.rglob("*")
                if path.is_file() and path.suffix.lower() in CODE_EXTENSIONS
            )
        base = root.resolve()
        return [
            path
            for path in candidates
            if path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(base)
            and not _skip_path(path, root)
        ]

    def _collect(
        self,
        files: list[Path],
        matcher: re.Pattern[str],
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[str], int, int, bool, int]:
        """扫这批文件，返回（这一页, 命中文件数, 扫描文件数, 是否还有, 下一页 offset）。

        翻页按命中条数算：先跳过 offset 条，再取 limit 条；多取一条判断还有没有。
        """
        limit = self.limit if limit is None else max(1, limit)
        page: list[str] = []
        hit_files = 0
        scanned = 0
        seen = 0
        more = False
        for path in files:
            if more:
                break
            scanned += 1
            found = self._scan(path, matcher)
            if not found:
                continue
            hit_files += 1
            for line in found:
                if seen < offset:
                    seen += 1
                    continue
                if len(page) >= limit:
                    more = True
                    break
                page.append(line)
                seen += 1
        return page, hit_files, scanned, more, offset + len(page)

    def _scan(self, path: Path, matcher: re.Pattern[str]) -> list[str]:
        """扫一个文件，给出 `路径:行号:内容` 形式的命中行。"""
        try:
            if path.stat().st_size > MAX_SCAN_BYTES:
                return []
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return []
        found: list[str] = []
        for number, line in enumerate(text.split("\n"), start=1):
            if matcher.search(line):
                found.append(f"{path}:{number}:{line.strip()}")
        return found


SKIP_DIRECTORIES = {
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "dist", "build", ".idea", ".vscode",
}


def _skip_path(path: Path, root: Path) -> bool:
    """路径里只要有一层是会被跳过的目录名，就跳过它。"""
    try:
        parts = path.relative_to(root if root.is_dir() else root.parent).parts
    except ValueError:
        parts = path.parts
    return any(part in SKIP_DIRECTORIES for part in parts[:-1])



READ_TURN_LIMIT = 200
"""一次最多返回多少行原文。与小工具的输出量级对齐，不必让模型翻页翻很多次。"""

READ_TURN_MAX = 400
"""模型自己指定 limit 时的行数上限：一次读回几千行会把窗口一次吃满。"""

READ_TURN_MAX_TOKENS = 4000
"""一次返回的 token 预算。行数只是分页手段，真正的额度按 token 算：
中文一行几十个字，400 行能有上万 token，按行限制挡不住。"""


class _ReadProblem(Exception):
    """这一步给不出可读内容：空步或 offset 越界。"""


class ReadTurnTool(Tool):
    """按步号取回会话里某一步的原文。

    两处会让原文离开上下文：旧工具结果的正文被换成了「输出已归档」占位，
    整步被挤出 RECENT。两者都留了步号，这一个工具就是那条回程路。

    它读的是**会话本身**（`Session.messages` 里的原 Part），不受 `compact_upto`
    影响：已经移出上下文的内容照样取得回来。没有这条回程路的话，
    「更早的内容已省略」就只是一句没法兑现的提示。

    返回的是**一步**：一次模型往返加它调用的工具。默认不给思考过程，
    需要当时的推演才传 `reasoning=true`。
    """

    spec = ToolSpec(
        name="read_turn",
        description=(
            "按步号取回会话里某一步的原文（那一步的助手正文与工具输出）。"
            "工具输出被归档成一行占位、或整步已经移出上下文时，"
            "用占位行与省略清单里的 step 序号读回。"
            "默认不含思考过程，要当时的推演传 reasoning=true。"
            f"offset / limit 按行分页，默认 {READ_TURN_LIMIT} 行；"
            f"每次最多返回 {READ_TURN_MAX_TOKENS} token。"
            "要看文件当前内容用 `read`，按主题找历史用 `recall_event`。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "step": {"type": "integer", "description": "步号，省略清单 step N 的 N"},
                "offset": {"type": "integer", "description": "起始行，默认 0"},
                "limit": {
                    "type": "integer",
                    "description": f"最多行数，默认 {READ_TURN_LIMIT}，上限 {READ_TURN_MAX}",
                },
                "reasoning": {
                    "type": "boolean",
                    "description": "带思考过程，默认 false",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "用户明确要求刷新时重新取数，默认 false",
                },
            },
            "required": ["step"],
            "additionalProperties": False,
        },
    )
    session_argument = "session"
    cache_argument = "cache"
    invocation_argument = "invocation"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """按步号取一段原文。"""
        session = arguments.get("session")
        index = arguments.get("step")
        if isinstance(index, bool) or not isinstance(index, int):
            return ToolResult(output="参数 step 应当是整数步号", failed=True)
        turn = step_at(session, index)
        if turn is None:
            turns = split_turns(session.messages)
            highest = max((item.step_no for item in turns), default=0)
            return ToolResult(
                output=f"没有 step {index}。这份会话现在有 1–{highest} 步。",
                failed=True,
            )
        offset = arguments.get("offset") or 0
        limit = arguments.get("limit") or READ_TURN_LIMIT
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return ToolResult(output="参数 offset 应当是非负整数", failed=True)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return ToolResult(output="参数 limit 应当是正整数", failed=True)
        limit = min(limit, READ_TURN_MAX)
        with_reasoning = arguments.get("reasoning") is True
        refresh = arguments.get("refresh") is True
        cache = arguments.get("cache")
        invocation = str(arguments.get("invocation") or "")
        head = f"step {turn.step_no}（会话第 {turn.message_index + 1} 条消息）"

        def render() -> str:
            text = render_turn_text(session, turn, with_reasoning)
            if not text:
                raise _ReadProblem(f"step {index} 没有可读内容。")
            rows = text.splitlines()
            page, next_offset, remaining = page_lines(
                rows, offset, limit, READ_TURN_MAX_TOKENS
            )
            if not page:
                raise _ReadProblem(
                    f"{head}：offset {offset} 超出范围，共 {len(rows)} 行。"
                )
            note = (
                f"\n（还有 {remaining} 行，用 offset={next_offset} 继续）"
                if remaining > 0
                else ""
            )
            return f"{head}\n" + "\n".join(page) + note

        if cache is None:
            try:
                return ToolResult(output=render())
            except _ReadProblem as error:
                return ToolResult(output=str(error), failed=True)

        from vsagent.core.agent.execution.read_cache import (
            range_part_ids,
            request_key,
            step_version,
            tool_allowed,
            tool_scope,
        )

        start = (turn.message_index, turn.part_start)
        end = (turn.message_index, turn.part_end)
        version = step_version(
            session, turn.message_index, turn.part_start, turn.part_end
        )
        source = range_part_ids(session, start, end)
        names: list[str] = []
        for item in turn.messages:
            for call in item.get("tool_calls") or ():
                name = str(call.get("function", {}).get("name") or "")
                if name and name not in names:
                    names.append(name)
        summary = "、".join(names) or "对话原文"
        where = f"read_turn step {turn.step_no}（第 {offset} 行起）"
        key = request_key(
            caller_id=str(getattr(session, "id", "") or ""),
            target_id=str(getattr(session, "id", "") or ""),
            task_id=str(getattr(session, "task_id", "") or ""),
            attempt=int(getattr(session, "task_attempt", 0) or 0),
            auth=tool_scope(session, "read_turn"),
            tool="read_turn",
            params={
                "step": turn.step_no,
                "offset": offset,
                "limit": limit,
                "reasoning": with_reasoning,
            },
        )

        def valid() -> bool:
            return tool_allowed(session, "read_turn")

        def version_now() -> str:
            current = step_at(session, index)
            if current is None:
                return "missing"
            return step_version(
                session, current.message_index, current.part_start, current.part_end
            )

        async def loader() -> str:
            return render()

        try:
            answer = await cache.fetch(
                key,
                version=version,
                loader=loader,
                valid=valid,
                version_now=version_now,
                where=where,
                summary=summary,
                source_parts=source,
                invocation=invocation,
                refresh=refresh,
            )
        except _ReadProblem as error:
            return ToolResult(output=str(error), failed=True)
        except Exception as error:  # noqa: BLE001 - 回读失败要给模型可读原因
            return ToolResult(output=f"读取步骤失败：{error}", failed=True)
        if answer.denied:
            return ToolResult(output="权限已撤回，不能读取这段步骤。", failed=True)
        if answer.stale:
            return ToolResult(
                output="读取期间步骤内容发生变化，这次结果没有采用；请重新读取。",
                failed=True,
            )
        return ToolResult(
            output=answer.output,
            meta={
                "step": turn.step_no,
                "cache": "hit" if answer.hit else "miss",
                "replay": answer.replay or "full",
            },
        )
