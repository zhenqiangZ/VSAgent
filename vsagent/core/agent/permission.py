from __future__ import annotations

import fnmatch
import os
import re
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterable

from .. import atomic
from ..file_log import record as log_read
from ..paths import CONFIG_DIRECTORY
from .tools import Tool

# 项目配置所在目录，与状态文件的位置惯例一致。
# 定义在 `core/paths.py` 里（`~/.vsagent`），这里重新导出：`hooks.py` 从本模块取它。
PERMISSIONS_FILE = "permissions.toml"
# 工具开关所在的文件。与权限规则分开放：权限管「调用时放不放行」，
# 开关管「装配时装不装进来」——后者决定工具在不在请求体的 tools 数组里。
TOOLS_FILE = "tools.toml"
# 默认策略下要问一次的工具：会改动文件、共享状态或运行命令的那些。
#
# `register_product` 是正式科研对象的登记入口：把已经核验过的文件发布成
# 可复用对象，不执行脚本、不改写原件、不改变其他对象的状态；它与其他工具
# 分开记操作名（publish / register_product），不因为登记获得 Bash 或普通写授权。
# 四个状态工具只由主控在明确授权下调用，变更的是整个研究任务的共享产物状态。
# 任务级授权只覆盖受控的文件/执行操作；网络、费用、安装和共享状态不在里面。
TASK_GRANT_TOOLS = frozenset({"write", "patch", "bash", "register_artifact", "register_product"})

# 正式科研对象登记工具名与共享状态工具名；它们都必须在权限层显式询问。
PRODUCT_TOOLS = frozenset({"register_product"})
STATE_TOOLS = frozenset({
    "invalidate_artifact",
    "supersede_artifact",
    "archive_artifact",
    "revalidate_artifact",
})

# 文件发布与普通文件写入是两类操作；只有这两类工具会落到当前任务的可写
# 目录，登记类工具另按目标核验，不共享前者的路径判定。
WRITE_TOOLS = frozenset({"write", "patch"})
REGISTER_TOOLS = frozenset({"register_artifact", "register_product"})

DEFAULT_ASK = frozenset(
    {
        "write",
        "patch",
        "bash",
        "register_artifact",
        "register_product",
        "dock",
        "score_affinity",
        "fit_affinity",
        "invalidate_artifact",
        "supersede_artifact",
        "archive_artifact",
        "revalidate_artifact",
        # 切换当前受体改的是整个会话家族共享的状态，2026-11-12 的事故就是它。
        # 交给 `pocket` 执行不等于不用问：选哪套结构它说了算，
        # 但「把当前受体换掉」要用户点头（P-83）。
        "switch_receptor",
    }
)
# Plan 方式下一律拒绝的工具。一条命令会不会改动看不出来，所以 bash 也算在里面
#
# 领域工具里进这一档的是「会落新产物、改共享状态或登记条目」的那些：
# 对接、打分、写运行目录、口袋集与候选表、正式登记与状态变更。Plan 方式是「只看不改」，
# 这些不该在它下面跑。**纯读的不进**——`analyze_pose` 要沿血缘取受体坐标，
# 但它一个字节都不写，挡掉它等于让 Plan 方式连「这条为什么排第一」都问不了。
# 其余领域工具都不进：浏览登记表、查 UniProt / ChEMBL、取结构、搜索、开结构页
# 都是读或取；取结构固然会写盘，但那是**把远端的东西拿回来**（下载缓存），
# 与「改动用户的工程」不是一回事；把它们一并挡掉会让 Plan 方式连查资料都做不到。
PLAN_DENY = frozenset(
    {"write", "patch", "bash", "register_artifact", "register_product",
     "invalidate_artifact", "supersede_artifact", "archive_artifact",
     "revalidate_artifact", "dock",
     "score_affinity", "fit_affinity", "write_run", "define_pocket",
     "rank_candidates", "screen",
     "validate_docking", "predict_admet", "sar",
     "record_assay",
     "build_pharmacophore", "align_ligands", "search_pocket_information",
     "submit_dossier", "record_view_page"}
)

# 子 agent 与主 agent 的权限差别，现在只剩工具名单与 `PLAN_DENY`。
#
# 共享状态由主控在明确授权下变更：四个状态工具只在 orchestrator 档位里，
# 调用时按 `DEFAULT_ASK` 询问；`switch_receptor` 在 pocket 角色的名单里，
# 同样按默认询问确认。共享登记表仍是会话家族共享的，变的是「谁有权改」有据可依。

# 按次计费的联网工具：5 元 / 1000 次成功请求（`docs/reference.md` 第三节）。
# 单次约 0.005 元，为这个价钱每一步都弹一次窗只会把人逼成条件反射按 y，
# 所以给一个**本会话配额**：前 BILLED_ASK_AFTER 次直接放行，之后每次都问。
BILLED_TOOLS = frozenset({"web", "search_web", "fetch_webpage"})
BILLED_ASK_AFTER = 10

# 收「路径类」参数的工具。这几个工具的调用会指向磁盘的某个具体位置，
# 因此可以拿它的参数去判「这一步是不是踩到了工作目录之外」。
# 参数名参照各工具的 `primary_argument`，一个工具可能有多个可选参数。
PATH_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "read": ("path",),
    "write": ("path",),
    "patch": ("path",),
    "register_artifact": ("path",),
    "register_product": ("path",),
    "grep": ("path", "pattern"),
    "load_structure": ("path",),
    "corpus": ("path",),
}

# 从 bash 命令里挑绝对路径用的模式。
#
# 只认「明确的绝对路径」：盘符开头（`C:\`、`D:/`）、UNC（`\\主机\共享`）、
# 家目录（`~/...`）、以及 POSIX 的 `/...`。**不认域名与 URL**——
# `https://www.ebi.ac.uk/...` 里的 `//` 会被误当成 UNC，所以先把 URL 剔掉再找。
#
# 左边界（`_PATH_START`）是这套判定的前提，不是优化。少了它，正则会在一条相对
# 路径的中间找到一个「斜杠开头」的片段：`./scripts/run.sh` 摘成 `/scripts/run.sh`、
# `ls a/b/c` 摘成 `/b/c`，于是每一条带目录的相对路径都被判成越界。误报比漏判更伤
# ——用户被无意义地拦几次之后，就会对越界询问条件反射地按 y。
_PATH_START = r"""(?<![\w.~/\\*?\-}])"""
# 一级名字。`:` 与 `/` 都排除：前者会把 `http:` 这种协议头卷进来，后者是层级分隔。
_SEGMENT = r"""[^\s"'|&;<>():/]+"""
_TAIL = r"""[^\s"'|&;<>():]*"""

# POSIX 上单级绝对路径也是路径：`rm -rf /usr`、`cat /etc`、`ls /` 都是要拦的动作。
# Windows 不能这么放宽——`dir /T:W` 里的 `/T`、`/S` 是开关，不是目录。
#
# 量词写成 `(?:seg/)*seg/?` 而不是 `(?:seg/?)+`：后者每一级都可以自己吃掉后面的
# 斜杠、也可以不吃，两条路都通向「匹配成功」，失败时要把这些组合全试一遍。
# 前者没有这个歧义——`seg` 里不含 `/`，每一级吃掉的字符是唯一确定的。
_SHALLOW = "" if os.name == "nt" else rf"""
        | {_PATH_START}/(?:{_SEGMENT}/)*{_SEGMENT}/?              # /usr、/etc/passwd
        | {_PATH_START}/(?=$|[\s"'|&;<>()])                      # 根目录本身"""

_ABSOLUTE_PATH = re.compile(
    rf"""(?P<path>
          [A-Za-z]:[\\/][^\s"'|&;<>()]*                     # C:\... 或 C:/
        | \\\\[^\s"'|&;<>()]+                               # \\主机\共享
        | {_PATH_START}~(?:/[^\s"'|&;<>()]*)?(?=$|[\s"'|&;<>()])   # ~ 与 ~/...
        | {_PATH_START}/(?:{_SEGMENT}/)+{_TAIL}{_SHALLOW}
    )""",
    re.VERBOSE,
)
# URL 先剔掉：这套工具面向的领域（UniProt / ChEMBL / PDB）几乎每一步都在打 URL，
# 不剔的话每一条命令都会被判成越界。
_URL = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.\-]*://\S+")

# 密钥文件的名字。模型读到自己那份 config 时不需要用户点头：`~/.vsagent`
# 整个目录在放行前缀里，仓根的 `.env` 也在工作目录内。读到之后内容会进
# 会话记录与状态文件，再随下一次请求发出去，所以这几样单独拦一道。
_SENSITIVE_NAMES = re.compile(
    r"(?<![\w.\-])"
    r"(connection\.toml|state\.toml|\.env|id_rsa|id_ed25519|\.netrc)"
    r"(?![\w.\-])"
)

# 判「在工作目录之外」时要放过的前缀。
#
# 这些是「本来就不属于用户工程」的位置：临时目录、系统目录、程序自己的
# 数据目录、用户的个人配置目录。模型经常要往临时目录写中间文件，
# 也要读自己下载到 `~/.vsagent` 下的结构与靶点，这些都算正常动作。
# 不放过它们的话，越界询问会响得太频繁，用户很快就会条件反射地一直按 y。
_ESCAPE_PREFIXES: tuple[str, ...] = (
    os.environ.get("TEMP", ""),
    os.environ.get("TMP", ""),
)

# POSIX 上的设备节点。**只列这两个**，理由有两条：
# 一是不整个 `/dev`——那会把 `/dev/sda` 一起放行；
# 二是不列 `/dev/stdin|stdout|stderr`——它们是符号链接，`resolve()` 之后指向真正的
# 终端（`/dev/pts/N`），放进放行表等于放行那个终端，而原样的字符串又匹配不上。
# 少了 `/dev/null` 这一条，`cmd 2>/dev/null` 这种每天都在写的命令会次次弹越界询问。
_DEV_PATHS: tuple[str, ...] = ("/dev/null", "/dev/tty")


def _escape_prefixes() -> list[Path]:
    """要放过的工作目录之外的前缀，都是绝对路径。"""
    home = Path.home()
    candidates = [
        *_ESCAPE_PREFIXES,
        # 平台自己的临时目录：POSIX 认 TMPDIR 再退 /tmp，Windows 就是 %TEMP%。
        # 只读 TEMP/TMP 两个环境变量是不够的——它们在 POSIX 上通常根本没设，
        # 于是 /tmp 被当成越界，正是这条清单想避免的「条件反射按 y」。
        tempfile.gettempdir(),
        str(home / CONFIG_DIRECTORY),
        str(home / "AppData" / "Local" / "Temp"),
    ]
    if os.name == "nt":
        candidates += [
            os.environ.get("WINDIR", "C:\\Windows"),
            os.environ.get("SystemRoot", ""),
        ]
    else:
        candidates += _DEV_PATHS
    out: list[Path] = []
    for item in candidates:
        if not item:
            continue
        try:
            out.append(Path(item).resolve())
        except (OSError, ValueError):
            continue
    return out


def sensitive_name(tool_name: str, arguments: dict[str, object]) -> str:
    """路径参数里提到的密钥文件名，没有时返回空串。

    只看 `PATH_ARGUMENTS` 列出的路径键与 bash 的命令。`write` 的正文里写
    一句「放进 `.env`」不该被问一次：要读写的文件写在 `path` 里。
    """
    keys = ("command",) if tool_name == "bash" else PATH_ARGUMENTS.get(tool_name, ())
    for key in keys:
        value = arguments.get(key)
        if not isinstance(value, str):
            continue
        matched = _SENSITIVE_NAMES.search(value)
        if matched is not None:
            return matched.group(1)
    return ""


def paths_outside(command_or_path: str, root: Path) -> list[str]:
    """挑出这段文本或这条命令里位于工作目录之外的路径。

    返回的是原样摘出来的路径片段（给弹窗展示），没有越界时返回空表。
    判定只做到「这一段里出现过工作目录之外的绝对路径」，
    不去解析命令要在哪个目录里跑——`cd` 之后再操作相对路径这种情形
    交给 bash 自己的行为去暴露，这里管的是最直白也最危险的那一类：
    路径本身就写着要动哪。
    """
    try:
        base = root.resolve()
    except (OSError, ValueError):
        return []
    allowed = [base, *_escape_prefixes()]
    stripped = _URL.sub(" ", command_or_path)
    found: list[str] = []
    seen: set[str] = set()
    for match in _ABSOLUTE_PATH.finditer(stripped):
        raw = match.group("path").rstrip("\\,.")
        # 结尾的斜杠是命令行里的写法，不是路径的一部分。但**根 `/` 不能剥**：
        # 剥完就成了空串，`rm -rf /` 会被当成「没有越界」直接放过去。
        if len(raw) > 1:
            raw = raw.rstrip("/")
        if not raw or raw in seen:
            continue
        seen.add(raw)
        try:
            # `~` 是 shell 展开的写法，判定要按展开后的位置算，否则
            # `rm -rf ~` 和 `~/x` 都落不到任何放行前缀上、也判不出越界。
            target = Path(raw).expanduser().resolve()
        except (OSError, ValueError):
            continue
        # 按 parts 前缀比，不遍历父目录：`item in target.parents`（以及它在 3.12 里
        # 的等价物 `is_relative_to`）会为这条路径的每一级都造一个父 Path，
        # 深度两万时是平方级——实测 9 秒。命令内容由模型给，那等于一个卡死判定
        # 的入口。`target.parts` 只取一次，切给每个前缀比的就是两三个元素。
        target_parts = target.parts
        if any(target_parts[: len(item.parts)] == item.parts for item in allowed):
            continue
        found.append(raw)
    return found


def reference_topics(
    role: str = "",
    root: Path | None = None,
) -> tuple[tuple[str, str], ...]:
    """按角色选择的只读参考主题映射，是实际文件、工具权限与展示的唯一来源。

    - 角色名取会话的真实 `agent_role`；空串不发布任何参考；
    - 只返回磁盘上真实存在、非符号链接、正文非空的主题；
    - 返回的是（文件名，说明）对，不含路径；实际文件由
      `execution.workspace.reference_files_for` 按同一映射解析。
    """
    from .roles.prompt import all_reference_topics, read_rule, rules_home
    from .. import paths as _paths

    allowed = set(role_reference_map().get(str(role or "").strip(), ()))
    if not allowed:
        return ()
    try:
        base = rules_home(root if root is not None else _paths.project_root())
    except (AttributeError, OSError, ValueError):
        return ()
    home = base / "references"
    if not home.is_dir():
        return ()
    out: list[tuple[str, str]] = []
    for name, description in all_reference_topics():
        if name not in allowed:
            continue
        path = home / name
        if path.is_symlink() or not path.is_file():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(home.resolve()):
            continue
        if not read_rule(resolved):
            continue
        out.append((name, description))
    return tuple(out)


def role_reference_map() -> dict[str, tuple[str, ...]]:
    """按角色选择的只读参考映射：角色 -> 主题名。没有列出的角色不发布参考。"""
    from .roles.prompt import POCKET_REFERENCE_TOPICS, PREPARE_REFERENCE_TOPICS

    return {
        "pocket": tuple(name for name, _description in POCKET_REFERENCE_TOPICS),
        "prepare": tuple(name for name, _description in PREPARE_REFERENCE_TOPICS),
    }


def role_reference_names(role: str, root: Path | None = None) -> tuple[str, ...]:
    """本角色获准的参考主题名（按映射顺序），只保留真实存在且正文非空的文件。"""
    return tuple(name for name, _description in reference_topics(role, root))


class Verdict(Enum):
    """一次判定的结论。"""

    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class PermissionRule:
    """一条判定规则：工具名、参数模式与判定。"""

    tool: str
    pattern: str
    verdict: Verdict
    source: str

    def matches(self, tool: str, value: str) -> bool:
        """这条规则管不管这一次调用。"""
        return self.tool == tool and fnmatch.fnmatchcase(value, self.pattern)

    def describe(self) -> str:
        """给界面与状态文件看的一句话。"""
        return f"{self.source}：{self.tool} {self.pattern}"


@dataclass(frozen=True)
class PermissionDecision:
    """一次判定的结论，以及得出它的依据。

    `family` 与 `hold` 是用户在询问弹窗上给出的两种答复范围：前者表示
    「同一任务家族里这一类调用都放行」，后者表示「这次先扣住，等用户回来
    再决定」。判定层只把它们带出来，记录与挂起由循环层处理。
    """

    verdict: Verdict
    rule: str = ""
    reason: str = ""
    family: bool = False
    hold: bool = False
    # The allow came from an in-memory task-scoped grant (not family/persistent).
    task: bool = False

    def note(self) -> str:
        """记进 Part 的那一句话。"""
        return self.rule or self.reason


class PermissionPolicy:
    """按几级来源判定一次工具调用能不能执行。

    顺序从高到低：已中断、用户直接敲的命令、本会话全部放行、Plan 方式、
    项目配置里的规则、工作目录之外的访问、联网计费配额、本会话放行的工具、
    用户配置里的规则、默认策略。命中一级就出结论。

    `explicit` 为用户直接敲出来的命令，那一类只查是否已中断：命令是他自己打的，
    再让他确认一遍自己刚打的东西是噪音。

    两级「本会话记住」的粒度不同：

    - `allow_all`（弹窗上的 a）＝**这个会话里所有工具调用都放行**，之后什么都不问。
      它排在 Plan 方式与全部配置规则之前，所以按过 a 之后，Plan 限制、越界路径、
      计费配额与配置里的 deny 都不再拦；唯一还排在它前面的是用户中断。
    - `remember`（按工具记）＝只放行这一个工具，越界与计费照旧判定。

    这两种粒度在顺序上的位置不同是有意的：a 是用户当场给出的、覆盖本会话的
    总开关，按工具记住只说明「这一类工具不必再问」，管不到边界与账单。
    """

    def __init__(
        self,
        project_rules: list[PermissionRule] | None = None,
        user_rules: list[PermissionRule] | None = None,
        default_ask: frozenset[str] = DEFAULT_ASK,
        workspace_root: Path | None = None,
    ) -> None:
        self.project_rules = list(project_rules or [])
        self.user_rules = list(user_rules or [])
        self.default_ask = default_ask
        self.workspace_root = workspace_root
        # 本会话放行的工具名。用集合而不是规则表：粒度就是工具名，没有参数要匹配。
        self._session_tools: set[str] = set()
        # 本会话是否对所有工具放行（弹窗上按了 a）。
        self._allow_all = False
        # 本会话真正执行了几次计费类工具（`BILLED_TOOLS`）。只增不减，换会话清零。
        self._billed_runs = 0

    def allow_all(self) -> None:
        """本会话对所有工具调用放行。弹窗上按 a 走这一条。

        除了用户中断，之后不再有任何一条判定会把调用拦住：Plan 方式、
        工作目录之外的路径、联网计费配额、配置里的 deny 都跳过。
        工具本身不可用（没登记、被开关关掉、参数校验不过）仍由别的层处理，
        这一层只管权限询问。
        """
        self._allow_all = True

    @property
    def allows_all(self) -> bool:
        """本会话是不是已经全放行。界面据此换个提示。"""
        return self._allow_all

    def check(
        self,
        tool: Tool,
        arguments: dict[str, object],
        agent_name: str,
        explicit: bool = False,
        cancelled: bool = False,
        worker: bool = False,
        budget: Any = None,
    ) -> PermissionDecision:
        """判定一次调用。

        `worker` 是子 agent 的标记，由循环层按会话深度给出。**它不再单独拦动作**：
        2026-11-13 起准备受体/配体与切换受体按角色开放，只按 `DEFAULT_ASK` 问一次。
        参数保留是因为调用方与判据都在传它，将来要加回按档位的判定不必改签名。
        """
        if cancelled:
            return PermissionDecision(Verdict.DENY, reason="已经中断")
        if explicit:
            return PermissionDecision(Verdict.ALLOW, reason="用户直接给出的命令")
        # 本会话全部放行排在其余各级之前：用户在弹窗上按了 a，就是要求之后
        # 不再被权限层打断。中断仍然排在最前面，用户随时可以停下这一轮。
        if self._allow_all:
            return PermissionDecision(Verdict.ALLOW)
        name = tool.spec.name
        if agent_name == "Plan" and name in PLAN_DENY:
            return PermissionDecision(
                Verdict.DENY,
                reason="当前是 Plan 方式，只能读文件与搜索，改动请交给 Build 方式执行",
            )
        value = argument_value(tool, arguments)
        for verdict in (Verdict.DENY, Verdict.ASK):
            hit = _first(self.project_rules, verdict, name, value)
            if hit is not None:
                return PermissionDecision(hit.verdict, rule=hit.describe())
        outside = self.outside_paths(tool, arguments)
        if outside:
            return PermissionDecision(
                Verdict.ASK,
                reason=f"这一步会动到工作目录之外：{outside[0]}",
            )
        # 计费配额排在本会话「按工具记住」之前：「记住这个工具」放行的是调用，
        # 不是让搜索无限花钱；按过 a 之后整条判定不再走到这里。
        if name in BILLED_TOOLS:
            billed_count = (
                budget.used("billed_calls") + budget.reserved("billed_calls")
                if budget is not None
                else self._billed_runs
            )
            if billed_count >= BILLED_ASK_AFTER:
                return PermissionDecision(
                    Verdict.ASK,
                    reason=(
                        f"本会话已经联网调用 {billed_count} 次"
                        f"（每次约 0.005 元；同一 query 命中本地档案时不额外计费），"
                        "再调会继续计费"
                    ),
                )
        if name in self._session_tools:
            return PermissionDecision(Verdict.ALLOW, rule=f"本会话不再问：{name}")
        for verdict in (Verdict.DENY, Verdict.ASK):
            hit = _first(self.user_rules, verdict, name, value)
            if hit is not None:
                return PermissionDecision(hit.verdict, rule=hit.describe())
        secret = sensitive_name(name, arguments)
        if secret:
            return PermissionDecision(
                Verdict.ASK,
                reason=f"这一步会读写密钥文件：{secret}",
            )
        if name in self.default_ask:
            return PermissionDecision(Verdict.ASK, reason=f"{name} 会改动文件或运行命令")
        return PermissionDecision(Verdict.ALLOW)

    def outside_paths(self, tool: Tool, arguments: dict[str, object]) -> list[str]:
        """这次调用里位于工作目录之外的路径，没有越界时返回空表。

        没配工作目录时一律返回空表：那表示这一层管不着边界，
        不能让「没配置」变成「所有路径都算越界」而把每一步都拦下来。
        """
        if self.workspace_root is None:
            return []
        name = tool.spec.name
        if name == "bash":
            command = arguments.get("command")
            if not isinstance(command, str):
                return []
            return paths_outside(command, self.workspace_root)
        found: list[str] = []
        for key in PATH_ARGUMENTS.get(name, ()):
            raw = arguments.get(key)
            if not isinstance(raw, str) or not raw.strip():
                continue
            # 文件类工具的相对路径是相对**工作目录**解释的（装配时 cwd 就是它），
            # 所以这里先补成绝对路径再判：`..\..\Windows\win.ini` 这种写法
            # 光看字符串是相对的，补全之后才知道跑到了外面。
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = self.workspace_root / candidate
            found.extend(paths_outside(str(candidate), self.workspace_root))
        return found

    def remember(self, tool: Tool, arguments: dict[str, object]) -> PermissionRule:
        """把整个工具记进本会话的放行表，之后这个工具的任何调用都不再问。

        `arguments` 留着不用，但调用方仍要传：判定按哪个参数比对这件事曾经是
        `argument_value` 决定的，保留这个形状，将来若要回到按参数记不必改签名。
        弹窗展示的仍是**这一次的参数**（用户要看清自己放行的是哪条命令），
        记下的却是整个工具——这处不一致由弹窗文案交代。
        """
        del arguments
        name = tool.spec.name
        self._session_tools.add(name)
        return PermissionRule(name, "*", Verdict.ALLOW, "本会话记住")

    def note_tool_run(self, name: str) -> None:
        """记一次**真正执行**的调用。循环层在放行之后、执行之前调它。

        只在放行之后记：询问被拒的那一次不是一次调用，不该让配额往前走。
        计的是「执行了几次」，不是「模型想调几次」——钱是按执行花的。
        """
        if name in BILLED_TOOLS:
            self._billed_runs += 1

    @property
    def billed_runs(self) -> int:
        """本会话联网调用了几次。界面与判据读它。"""
        return self._billed_runs

    def clear_session(self) -> None:
        """清掉本会话放行的工具与全放行标记。切换会话时调用。"""
        self._session_tools.clear()
        self._allow_all = False
        self._billed_runs = 0


def argument_value(tool: Tool, arguments: dict[str, object]) -> str:
    """取出这条规则要比对的那个参数值。

    它同时也是询问弹窗上要展示的那一段：判定按哪个参数比对，
    用户就该看到哪个参数，两者必须是同一个。
    """
    if not tool.primary_argument:
        return ""
    raw = arguments.get(tool.primary_argument)
    return raw if isinstance(raw, str) else ""


def _first(
    rules: list[PermissionRule],
    verdict: Verdict,
    tool: str,
    value: str,
) -> PermissionRule | None:
    """按顺序找出第一条命中且判定相符的规则。"""
    for rule in rules:
        if rule.verdict is verdict and rule.matches(tool, value):
            return rule
    return None


def load_permissions(path: Path, source: str) -> list[PermissionRule]:
    """从一份配置里读规则，文件不存在时返回空表。

    认不出来的键直接抛错：把 deny 写错一个字母的话，这条规则会静默失效，
    那比启动时报错难查得多。
    """
    if not path.is_file():
        return []
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    rules: list[PermissionRule] = []
    for tool, table in data.items():
        if not isinstance(table, dict):
            raise ValueError(f"{path} 里 {tool} 这一段应当是一张表")
        for key, patterns in table.items():
            verdict = _verdict_of(key)
            if verdict is None:
                raise ValueError(f"{path} 里 {tool}.{key} 不是认得的判定，只认 deny、ask、allow")
            for pattern in patterns if isinstance(patterns, list) else [patterns]:
                rules.append(PermissionRule(tool, str(pattern), verdict, source))
    return rules


def _verdict_of(key: str) -> Verdict | None:
    """把配置里的一个键认成判定，认不出来的返回 None。"""
    for verdict in Verdict:
        if verdict.value == key:
            return verdict
    return None


def default_permission_paths(root: Path) -> tuple[Path, Path]:
    """项目配置与用户配置的位置。"""
    return (
        project_config_directory(root) / PERMISSIONS_FILE,
        Path.home() / CONFIG_DIRECTORY / PERMISSIONS_FILE,
    )


def project_config_directory(root: Path) -> Path:
    """项目侧配置目录：打包后跟着可执行文件走，否则跟着启动目录走。

    与 `env.env_file()` 同一套判断。不这样处理的话，配置只在「从仓库根目录启动」
    时才找得到——换个目录、或者把 exe 挪到别处双击，禁用清单就读不到了。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / CONFIG_DIRECTORY
    return root / CONFIG_DIRECTORY


def tools_config_path(root: Path) -> Path:
    """项目侧工具开关文件的位置。`/tools` 面板写的就是这一份。"""
    return project_config_directory(root) / TOOLS_FILE


def load_tool_switches(root: Path) -> tuple[frozenset[str], dict[str, Path]]:
    """读工具开关，返回「装配时不要装进来的工具名」与「每个名字来自哪一份文件」。

    返回值比 `load_disabled` 多一层来源信息，是为了 `/tools` 面板：它要能说清
    「这一条是项目配置关的，面板改得动」还是「这条来自用户目录那份，面板改了也不算」。
    """
    sources: dict[str, Path] = {}
    for path in (
        tools_config_path(root),
        Path.home() / CONFIG_DIRECTORY / TOOLS_FILE,
    ):
        if not path.is_file():
            log_read(path, purpose="tools.load", ok=False, detail="文件不存在")
            continue
        try:
            with path.open("rb") as handle:
                data = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as error:
            # 配置文件坏了不应连累启动：当作没读到，继续走。
            log_read(path, purpose="tools.load", ok=False, detail=f"{type(error).__name__}：{error}")
            continue
        log_read(path, purpose="tools.load", size=path.stat().st_size)
        table = data.get("tools")
        if not isinstance(table, dict):
            continue
        for name, value in table.items():
            if value is False:
                # 后读的覆盖先读的：用户目录那份写得更「远」，报来源时报它更有用。
                sources[name] = path
    return frozenset(sources), sources


def load_disabled(root: Path) -> tuple[frozenset[str], Path | None]:
    """读工具开关，返回「装配时不要装进来的工具名」与它的来源文件。

    与权限规则是两件事，这是本函数存在的全部理由：

    - **权限规则管调用**：工具照旧装进注册表、照旧出现在模型看到的工具清单里，
      只是模型真去调的时候被拦下来。模型会一直重试，上下文里会攒下一串失败记录。
    - **开关管装配**：工具根本不进注册表，也就不在请求体的 `tools` 数组里。
      模型看不到它，不会去想它，连失败的机会都没有。

    要彻底不让模型用某个工具时用这个，不要用 `permissions.toml` 里的 `deny`。

    读法（TOML 里一张 `[tools]` 表，键是工具名、值是真假值）：

        [tools]
        bash = false        # 不装 bash
        registry = false

    值为真或键写错都不报错——**这份文件的语义是「关」，不是「配」**：
    没有把握的键按「没关」处理，比让整个应用起不来强。这与 `load_permissions`
    刻意相反，那边写错一个字母会让规则静默失效、更难查，所以选择启动即报错。

    项目配置与用户配置都读，按 set 收：**任一处说了关就关**。
    项目侧那份跟着可执行文件走（见 `project_config_directory`），
    所以 exe 挪到哪、从哪个目录启动都一样生效。
    返回的来源文件用于启动时打一行日志，让用户知道这条是哪儿来的。
    """
    names, sources = load_tool_switches(root)
    return names, next(iter(sources.values()), None)


def save_disabled(root: Path, names: Iterable[str]) -> Path:
    """把「关掉的工具名」写进项目侧的 `tools.toml`，返回写入路径。

    只写 `false` 的条目：这份文件的语义是「关」，写出 `true` 既没用处，还会在
    用户目录那份也写了 `false` 时给出「本文件能打开它」的错觉。

    与状态文件一样先写临时文件再换名：中途断电不会留下半截 TOML，
    而那半截会让下一次启动静默地少装几个工具。
    """
    path = tools_config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# 工具开关，由 /tools 面板写入；手改也认。",
        "#",
        "# 值为 false 的工具不装进注册表：不在请求体的 tools 数组里，模型看不到它。",
        "# 与 permissions.toml 是两件事——那一份管调用时放不放行，工具照旧可见。",
        "",
        "[tools]",
    ]
    lines.extend(f"{name} = false" for name in sorted(names))
    atomic.write_text(path, "\n".join(lines) + "\n", newline="\n")
    return path
