"""假设：这个 agent 的产出单位。

没有这个工具的时候，模型交上来的是一张排名表——「前 10 个分子、各自的分数」。
那种产出有两个毛病：**没法被证伪**（分数高低不是一个可以被推翻的判断），
**没法指导下一步**（不知道该合哪个分子、该换哪条路线）。假设把它变成一件可查的事：
主张是什么、靠什么机制、怎么检验、预期什么结果、什么情况下算被否掉。

数据在 `core/models.py`（`Hypothesis` / `TaskState.hypotheses`）——那里是数据层，
这里是模型能调用的那一层，两者分开的理由与 `task.py` 相同：`models.py` 不该反过来
依赖工具层。

三条边界，都是刻意的：

- **`test` 与 `expected` 是硬门槛。** 缺了它们的「假设」只是印象，而印象最容易被
  当成结论。`expected` 还要求含数值、阈值或对照——「活性会更好」不算预期，
  「IC50 < 100 nM」才算。
- **状态不由 `update` 改。** 只有 `close` 与实验数据回填（`record_assay`）能改，
  否则模型可以绕过证据把一条假设标成 supported。
- **编号不复用。** 删过也不回到旧号，否则 trace 与实验数据里那些 `hyp#3` 会指向
  两条不同的假设。
"""

from __future__ import annotations

import re
import time
from typing import Any

from vsagent.core.agent.research import references
from vsagent.core.agent.research.evidence_registry import EXPERIMENTAL, LABELS
from vsagent.core.models import (
    HYPOTHESIS_KINDS,
    HYPOTHESIS_MODES,
    HYPOTHESIS_STATUSES,
    Hypothesis,
    TaskState,
)
from vsagent.core.agent.tools import Tool, ToolError, ToolResult, ToolSpec
from .hypothesis_rules import (
    discriminator_problem,
    expected_problem,
    rivals_problem,
)

# `update` 只能改措辞与说明。`test` / `expected` / `mode` / `rivals` /
# `discriminator` 的变化属于实质修订，必须用 propose 加 revision_of 新建；
# `status` / `result_ref` 只能由 `close` 或实验回填写，见模块说明。
_EDITABLE = ("claim", "mechanism", "evidence")
_REVISION_ONLY = ("test", "expected", "mode", "rivals", "discriminator")
_CLOSE_CLASSES = frozenset(EXPERIMENTAL | {"user_data"})
_CLOSE_REF = re.compile(r"^[^\s，,；;（(]+")


def _close_token(text: str) -> str:
    """取 result 开头的引用，后面可以跟一句说明。"""
    match = _CLOSE_REF.match(str(text or "").strip())
    return re.sub(r"\s*#\s*", "#", match.group(0)) if match else ""


def _close_available(ledger: Any, workspace: Any, limit: int = 6) -> str:
    """报错时列出可结案的实验引用，避免模型猜编号。"""
    refs: list[str] = []
    for obj in workspace.find("evidence"):
        if obj.evidence_class in _CLOSE_CLASSES:
            refs.append(f"{obj.id}（{LABELS.get(obj.evidence_class, obj.evidence_class)}）")
    for entry in ledger.entries():
        if str((entry.meta or {}).get("kind") or "") == "assay":
            refs.append(f"{entry.handle}（实验数据）")
    if not refs:
        return (
            "还没有可用的实验证据：先用 add_evidence 登记 experimental_activity、"
            "experimental_structure 或 user_data，或用 record_assay 记录实验数据。"
        )
    tail = " 等" if len(refs) > limit else ""
    return "可用：" + "、".join(refs[:limit]) + tail


def _close_reference(
    text: str, ledger: Any, workspace: Any
) -> tuple[str, str]:
    """解析结案引用；返回（规范化引用, 问题）。问题为空表示通过。"""
    token = _close_token(text)
    if not token:
        return "", "close 的 result 要引用已登记的 experimental 或 user_data 证据对象或 assay 产物。"
    resolved = references.resolve(token, ledger, workspace)
    if isinstance(resolved, str):
        looks_like_ref = bool(
            re.match(r"^(receptor|ligandset|artifact)#\d+$|^[a-z_]+:.+$", token)
        )
        if not looks_like_ref:
            return "", (
                f"result 开头的「{token}」不是已登记引用；supported / refuted 需要引用 "
                "experimental 或 user_data 证据对象或 assay 产物，纯文本说明不能直接结案。"
                f"{_close_available(ledger, workspace)}"
            )
        return "", f"{resolved}。{_close_available(ledger, workspace)}"
    if resolved.kind == "evidence":
        obj = workspace.get(resolved.ref)
        evidence_class = str(getattr(obj, "evidence_class", "") or "")
        if evidence_class in _CLOSE_CLASSES:
            return resolved.ref, ""
        label = LABELS.get(evidence_class, evidence_class or "未知类别")
        return "", (
            f"{token} 是{label}，不能用来结案；supported / refuted 只认 "
            "experimental_activity、experimental_structure 或 user_data 证据对象，"
            f"或 assay 产物。{_close_available(ledger, workspace)}"
        )
    if resolved.kind == "artifact":
        entry = ledger.get(resolved.ref)
        if str((entry.meta or {}).get("kind") or "") == "assay":
            return str(entry.handle), ""
        return "", (
            f"{token} 不是 assay 产物，不能用来结案；supported / refuted 只认 "
            "experimental_activity、experimental_structure 或 user_data 证据对象，"
            f"或 assay 产物。{_close_available(ledger, workspace)}"
        )
    return "", (
        f"{token} 是{resolved.kind}，不是实验或用户数据证据对象，也不是 assay 产物；"
        f"纯文本说明不能直接结案。{_close_available(ledger, workspace)}"
    )


def _rivals(
    state: TaskState, arguments: dict[str, Any], *, self_id: str = ""
) -> list[str] | None:
    """解析 `rivals` 并确认编号存在。没给这个参数时返回 `None`。

    `None` 与空数组是两件事：前者是「这次不动竞争关系」，后者是「清空」。
    两者混成一个值，`update` 只改 claim 时会把已有的竞争关系抹掉。
    """
    raw = arguments.get("rivals")
    if raw is None:
        return None
    known = {other.id for other in state.hypotheses}
    values, problem = rivals_problem(raw, known, self_id=self_id)
    if problem:
        raise ToolError(problem)
    return values


def _check_discriminator(discriminator: str, rivals: list[str], test: str) -> None:
    problem = discriminator_problem(discriminator, rivals, test)
    if problem:
        raise ToolError(problem)


class HypothesisTool(Tool):
    """提出、修订、关闭一条假设。"""

    spec = ToolSpec(
        name="hypothesis",
        description=(
            "**产出单位是假设，不是排名。** 一条假设要能判真假：主张、机制、证据、"
            "检验、预期与否证条件。\n"
            "一个完整结合模式对应一条机制假设，局部相互作用作为模式特征写入报告；"
            "新构象先评价已有假设，整体模式或预期变化才用 propose 加 revision_of 新建。\n"
            "`test` 与 `expected` 是硬门槛；`expected` 要有数、阈值或对照，"
            "没有实验阈值时写相对对照（例如「较母体下降 ≥10 倍」），不编造阈值。\n"
            "`kind` 按问题选：`strategy` 是这一轮怎么筛，`mechanism` 是这批分子为什么活；"
            "只解释结合模式不必建假设。\n"
            "机制假设要带 `evidence_refs`，创建后不能改，后来结果用 add_evidence 挂上；"
            "`update` 只改 claim、mechanism、evidence。\n"
            "两条假设预期不同时写 `rivals` 与 `discriminator`；同一批竞争假设用 "
            "`action=group` 一次提出。\n"
            "`close` 必须写 result；supported / refuted 要引用已登记的 experimental 或 "
            "user_data 证据对象或 assay 产物。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["propose", "group", "update", "close", "list"],
                    "description": (
                        "propose 新建 / group 一次新建 2–4 条互指假设 / "
                        "update 改 claim、mechanism、evidence / close 结案 / list 查看"
                    ),
                },
                "id": {"type": "string", "description": "假设编号，如 hyp#1；update / close 必填"},
                "kind": {
                    "type": "string",
                    "enum": list(HYPOTHESIS_KINDS),
                    "description": "strategy（这一轮怎么筛）/ mechanism（为什么活）",
                },
                "mode": {
                    "type": "string",
                    "enum": list(HYPOTHESIS_MODES),
                    "description": "策略假设必填：expand 组外找新骨架 / narrow 组内优化",
                },
                "claim": {"type": "string", "description": "主张，一句话，可判真假"},
                "mechanism": {"type": "string", "description": "机制：为什么成立"},
                "evidence": {
                    "type": "string",
                    "description": "引用为何支持判断；引用写进 evidence_refs",
                },
                "evidence_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "创建时的已登记证据：artifact#N、receptor#N、ligandset#N "
                        "或 target:/pocket:/ligand:/evidence: 对象；机制假设至少一项，创建后不能改"
                    ),
                },
                "revision_of": {
                    "type": "string",
                    "description": (
                        "propose 修订已有假设时填 hyp#N；主张、机制、检验或预期"
                        "有实质变化才新建，只改措辞用 update"
                    ),
                },
                "test": {"type": "string", "description": "怎么检验：做什么、看哪个量"},
                "expected": {
                    "type": "string",
                    "description": "预期结果，含数值、阈值或对照；没有实验阈值时写相对对照",
                },
                "rivals": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "竞争的假设编号；只在预期不同时填，并写 discriminator",
                },
                "discriminator": {
                    "type": "string",
                    "description": "与对手靠什么结果区分；写了 rivals 就必填",
                },
                "items": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 4,
                    "description": (
                        "action=group 时的一组假设，2–4 条，一次写入；组内用 key 互指"
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string", "description": "组内临时名"},
                            "kind": {
                                "type": "string",
                                "enum": list(HYPOTHESIS_KINDS),
                                "description": "strategy / mechanism",
                            },
                            "mode": {
                                "type": "string",
                                "enum": list(HYPOTHESIS_MODES),
                                "description": "expand / narrow",
                            },
                            "claim": {"type": "string", "description": "主张"},
                            "mechanism": {"type": "string", "description": "机制"},
                            "evidence": {"type": "string", "description": "证据与出处"},
                            "evidence_refs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "已登记的引用；机制假设必填",
                            },
                            "test": {"type": "string", "description": "怎么检验"},
                            "expected": {"type": "string", "description": "要含数值或对照"},
                            "rivals": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "组内 key",
                            },
                            "discriminator": {
                                "type": "string",
                                "description": "什么结果支持本条、什么支持对手",
                            },
                        },
                        "required": ["key", "kind", "claim", "test", "expected"],
                        "additionalProperties": False,
                    },
                },
                "status": {
                    "type": "string",
                    "enum": [item for item in HYPOTHESIS_STATUSES if item != "open"],
                    "description": "close 的结论：supported / refuted / inconclusive",
                },
                "result": {
                    "type": "string",
                    "description": (
                        "close 的依据：实验证据对象 ID 或 assay 产物 handle；"
                        "supported / refuted 必须引用，纯文本不能结案"
                    ),
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    )
    task_argument = "state"
    context_argument = "ledger"
    workspace_argument = "workspace"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        state: TaskState = arguments["state"]
        action = str(arguments.get("action") or "").strip()
        if action != "propose" and str(arguments.get("revision_of") or "").strip():
            raise ToolError(
                "revision_of 只用于 propose：实质性修订要新建一条假设，"
                "原假设保留原状态；只改措辞用 update。"
            )
        if action == "propose":
            return self._propose(state, arguments)
        if action == "group":
            return self._group(state, arguments)
        if action == "update":
            return self._update(state, arguments)
        if action == "close":
            return self._close(state, arguments)
        if action == "list":
            return self._list(state)
        raise ToolError(
            f"action 只能是 propose / group / update / close / list，收到 {action!r}。"
        )

    # ------------------------------------------------------------------
    def _propose(self, state: TaskState, arguments: dict[str, Any]) -> ToolResult:
        kind = str(arguments.get("kind") or "").strip()
        if kind not in HYPOTHESIS_KINDS:
            raise ToolError(
                "propose 需要 kind：strategy（这一轮怎么筛）或 mechanism（这批为什么活）。"
            )
        mode = str(arguments.get("mode") or "").strip()
        if kind == "strategy":
            if mode not in HYPOTHESIS_MODES:
                raise ToolError(
                    "策略假设要说明方向：mode=expand（组外找新骨架）或 "
                    "mode=narrow（组内做同系物优化）。"
                    "没有方向就没有筛选策略，只有一句愿望。"
                )
        elif mode:
            raise ToolError("mode 只用于 kind=strategy；机制假设不需要方向。")

        claim = str(arguments.get("claim") or "").strip()
        if not claim:
            raise ToolError("propose 需要 claim：一句话说清你主张什么。")
        revision_of = str(arguments.get("revision_of") or "").strip()
        target: Hypothesis | None = None
        if revision_of:
            target = state.find_hypothesis(revision_of)
            if target is None:
                raise ToolError(
                    f"revision_of 指向的假设不存在：{revision_of}。"
                    "先用 hypothesis(action=\"list\") 看现有编号。"
                )
            if target.kind != kind:
                raise ToolError(
                    f"修订假设的 kind 要与原假设一致：{revision_of} 是 {target.kind}。"
                )
        # 同一条主张重复提交时不再新建：编号一变，之前引用了旧编号的实验数据就断了。
        # 修订允许主张不变，由后面的实质变化检查兜住。
        if not revision_of:
            for item in state.hypotheses:
                if item.claim == claim:
                    return ToolResult(
                        output=(
                            f"这条主张已经有了：{item.id}（{item.label()}，状态 {item.status}）。"
                            "要改内容用 hypothesis(action=\"update\", id=...)；"
                            "实质变化用 propose 加 revision_of 新建一条。"
                        )
                    )

        test = str(arguments.get("test") or "").strip()
        if not test:
            raise ToolError(
                "propose 需要 test：说清怎么检验。"
                "「跑一遍对接看看」不算——要写出做什么、看哪个量。"
            )
        expected = str(arguments.get("expected") or "").strip()
        problem = expected_problem(expected)
        if problem:
            raise ToolError("propose 需要 expected：" + problem)

        rivals = _rivals(state, arguments) or []
        discriminator = str(arguments.get("discriminator") or "").strip()
        if rivals:
            _check_discriminator(discriminator, rivals, test)

        problems, resolved = references.check(
            arguments.get("evidence_refs"),
            arguments["ledger"],
            arguments["workspace"],
            required=(kind == "mechanism"),
        )
        if problems:
            raise ToolError(
                "；".join(problems)
                + "。可引用："
                + references.available(arguments["ledger"], arguments["workspace"])
            )

        mechanism = str(arguments.get("mechanism") or "").strip()
        evidence = str(arguments.get("evidence") or "").strip()
        if target is not None:
            unchanged = (
                target.claim == claim
                and target.mechanism == mechanism
                and target.evidence == evidence
                and target.test == test
                and target.expected == expected
                and target.mode == mode
                and target.discriminator == discriminator
                and target.rivals == rivals
            )
            if unchanged:
                raise ToolError(
                    f"这次修订与 {revision_of} 没有实质变化。"
                    "只改措辞用 update；要新建修订，至少改主张、机制、检验或预期中的一项。"
                )

        item = Hypothesis(
            id=state.next_hypothesis_id(),
            kind=kind,
            mode=mode,
            claim=claim,
            mechanism=mechanism,
            evidence=evidence,
            evidence_refs=[entry.ref for entry in resolved],
            revision_of=revision_of,
            created_at=time.time(),
            test=test,
            expected=expected,
            rivals=rivals,
            discriminator=discriminator,
        )
        state.hypotheses.append(item)
        state.version += 1
        opened = sum(1 for other in state.hypotheses if other.is_open())
        revised = f"修订自 {revision_of}，原假设保留；" if revision_of else ""
        return ToolResult(
            output=(
                f"已记录 {item.id}（{item.label()}）：{item.claim}\n"
                f"{revised}检验：{item.test}；预期：{item.expected}\n"
                f"当前有 {opened} 条未结假设。拿到证据后 close，或用 record_assay(hypothesis=...) 回填。"
            ),
            meta={"id": item.id, "open": opened, "revision_of": revision_of},
        )

    # ------------------------------------------------------------------
    def _group(self, state: TaskState, arguments: dict[str, Any]) -> ToolResult:
        """一次新建 2–4 条互指的假设。

        组内 `rivals` 只写 `key`：编号要等整组校验通过才分配，先写 `hyp#N`
        必然撞上「编号不存在」，`ses_0028` 就是这样连失败两次。整组任何一条
        不合法都一条不写，避免半组假设指着不存在的对手。
        """
        raw = arguments.get("items")
        if not isinstance(raw, list) or not 2 <= len(raw) <= 4:
            raise ToolError("group 需要 items：一次 2–4 条假设。")

        parsed: list[dict[str, Any]] = []
        keys: set[str] = set()
        claims: set[str] = set()
        for index, entry in enumerate(raw, 1):
            if not isinstance(entry, dict):
                raise ToolError(f"items 第 {index} 条不是对象。")
            key = str(entry.get("key") or "").strip()
            if not re.fullmatch(r"[a-z0-9_-]{1,12}", key):
                raise ToolError(
                    f"items 第 {index} 条的 key 不合法（{key!r}）："
                    "用 1–12 位小写字母、数字、下划线或连字符。"
                )
            if key in keys:
                raise ToolError(f"items 里的 key 重复：{key}。")
            keys.add(key)

            kind = str(entry.get("kind") or "").strip()
            if kind not in HYPOTHESIS_KINDS:
                raise ToolError(
                    f"{key} 需要 kind：strategy（这一轮怎么筛）或 mechanism（这批为什么活）。"
                )
            mode = str(entry.get("mode") or "").strip()
            if kind == "strategy":
                if mode not in HYPOTHESIS_MODES:
                    raise ToolError(
                        f"{key} 是策略假设，要说明方向：mode=expand 或 mode=narrow。"
                    )
            elif mode:
                raise ToolError(f"{key} 是机制假设，不需要 mode。")

            claim = str(entry.get("claim") or "").strip()
            if not claim:
                raise ToolError(f"{key} 需要 claim：一句话说清主张什么。")
            if claim in claims:
                raise ToolError(f"items 里有两条主张一样：{claim!r}。")
            claims.add(claim)

            test = str(entry.get("test") or "").strip()
            if not test:
                raise ToolError(f"{key} 需要 test：说清怎么检验。")
            expected = str(entry.get("expected") or "").strip()
            problem = expected_problem(expected, label=f"{key} 的 expected")
            if problem:
                raise ToolError(problem)

            problems, resolved = references.check(
                entry.get("evidence_refs"),
                arguments["ledger"],
                arguments["workspace"],
                required=(kind == "mechanism"),
                label=key,
            )
            if problems:
                raise ToolError(
                    "；".join(problems)
                    + "。可引用："
                    + references.available(arguments["ledger"], arguments["workspace"])
                )

            raw_rivals = entry.get("rivals") or []
            if not isinstance(raw_rivals, list):
                raise ToolError(f"{key} 的 rivals 要写成数组，元素是本组 key。")
            rivals: list[str] = []
            for value in raw_rivals:
                rival = str(value or "").strip()
                if rival and rival not in rivals:
                    rivals.append(rival)

            parsed.append(
                {
                    "key": key,
                    "kind": kind,
                    "mode": mode,
                    "claim": claim,
                    "mechanism": str(entry.get("mechanism") or "").strip(),
                    "evidence": str(entry.get("evidence") or "").strip(),
                    "evidence_refs": [item.ref for item in resolved],
                    "test": test,
                    "expected": expected,
                    "rivals": rivals,
                    "discriminator": str(entry.get("discriminator") or "").strip(),
                }
            )

        # 与已有假设重复的主张不再新建：编号一变，引用了旧编号的实验数据就断了。
        for entry in parsed:
            for existing in state.hypotheses:
                if existing.claim == entry["claim"]:
                    raise ToolError(
                        f"{entry['key']} 的主张已经有了：{existing.id}"
                        f"（{existing.label()}，状态 {existing.status}）。"
                        "要改内容用 update，不要重复提出。"
                    )

        # 对手必须是本组的 key；discriminator 要提到每一个对手。
        for entry in parsed:
            for rival in entry["rivals"]:
                if rival == entry["key"]:
                    raise ToolError(f"{entry['key']} 不能把自己写成对手。")
                if rival not in keys:
                    raise ToolError(
                        f"{entry['key']} 的对手 {rival!r} 不在本组 key 里："
                        f"{'、'.join(sorted(keys))}。组内互指只写 key，不要写 hyp#N。"
                    )
            if entry["rivals"]:
                _check_discriminator(
                    entry["discriminator"], entry["rivals"], entry["test"]
                )

        # 全部校验通过后才分配编号并写入。`next_hypothesis_id` 看得见刚追加的，
        # 所以连续取号不会重复。
        created: list[Hypothesis] = []
        for entry in parsed:
            item = Hypothesis(
                id=state.next_hypothesis_id(),
                kind=entry["kind"],
                mode=entry["mode"],
                claim=entry["claim"],
                mechanism=entry["mechanism"],
                evidence=entry["evidence"],
                evidence_refs=list(entry["evidence_refs"]),
                created_at=time.time(),
                test=entry["test"],
                expected=entry["expected"],
                discriminator=entry["discriminator"],
            )
            state.hypotheses.append(item)
            created.append(item)

        by_key = {entry["key"]: item for entry, item in zip(parsed, created)}
        for entry, item in zip(parsed, created):
            item.rivals = [by_key[rival].id for rival in entry["rivals"]]
        state.version += 1

        opened = sum(1 for other in state.hypotheses if other.is_open())
        lines = [f"已记录 {len(created)} 条假设（一次写入）："]
        for item in created:
            compete = "；竞争：" + "、".join(item.rivals) if item.rivals else ""
            lines.append(f"- {item.id}（{item.label()}）：{item.claim}{compete}")
        lines.append(
            f"当前有 {opened} 条未结假设。拿到证据后 close，"
            "或用 record_assay(hypothesis=...) 回填。"
        )
        return ToolResult(
            output="\n".join(lines),
            meta={"ids": [item.id for item in created], "open": opened},
        )

    # ------------------------------------------------------------------
    def _update(self, state: TaskState, arguments: dict[str, Any]) -> ToolResult:
        if "evidence_refs" in arguments:
            raise ToolError(
                "evidence_refs 只在创建时写。对接、亲和力、结构分析等后来产生的证据，"
                "用 add_evidence(supports=... 或 refutes=...) 挂到假设上；"
                "回填成创建依据会让假设看起来在结果之前就已经成立。"
            )
        blocked = [
            name for name in _REVISION_ONLY
            if arguments.get(name) is not None
        ]
        if blocked:
            raise ToolError(
                f"update 只改 claim / mechanism / evidence；{'、'.join(blocked)} "
                "的变化要用 propose 加 revision_of 新建修订假设，原假设保留原状态。"
            )
        item = self._require(state, arguments)
        if not item.is_open():
            raise ToolError(
                f"{item.id} 已经结案（{item.status}），不再改内容。"
                "它现在是证据的一部分；要提新判断就 propose 一条新的。"
            )
        changed: list[str] = []
        for name in _EDITABLE:
            if arguments.get(name) is None:
                continue
            value = str(arguments.get(name) or "").strip()
            if getattr(item, name) != value:
                setattr(item, name, value)
                changed.append(name)
        if not changed:
            return ToolResult(output=f"{item.id} 与这次给的一样，没有变化。")
        state.version += 1
        return ToolResult(
            output=f"{item.id} 已更新（{', '.join(changed)}）：{item.render()}",
            meta={"id": item.id, "changed": changed},
        )

    # ------------------------------------------------------------------
    def _close(self, state: TaskState, arguments: dict[str, Any]) -> ToolResult:
        item = self._require(state, arguments)
        status = str(arguments.get("status") or "").strip()
        if status not in HYPOTHESIS_STATUSES or status == "open":
            raise ToolError(
                "close 需要 status：supported（被证实）/ refuted（被否掉）/ inconclusive（判不了）。"
            )
        result = str(arguments.get("result") or "").strip()
        if not result:
            raise ToolError(
                "close 需要 result：写明结案依据；supported / refuted 要引用已登记的 "
                "experimental 或 user_data 证据对象或 assay 产物。"
            )
        if status in ("supported", "refuted"):
            ref, problem = _close_reference(
                result, arguments["ledger"], arguments["workspace"]
            )
            if problem:
                raise ToolError(problem)
        else:
            ref = result
        if item.status == status:
            return ToolResult(output=f"{item.id} 已经是 {status}，没有变化。")
        item.status = status
        item.result_ref = ref
        state.version += 1
        tail = f"（依据：{item.result_ref}）"
        return ToolResult(
            output=f"{item.id} 记为 {status}{tail}：{item.claim}",
            meta={"id": item.id, "status": status},
        )

    # ------------------------------------------------------------------
    def _list(self, state: TaskState) -> ToolResult:
        if not state.hypotheses:
            return ToolResult(output="还没有提出任何假设。")
        lines = [f"共 {len(state.hypotheses)} 条假设："]
        for item in state.hypotheses:
            lines.append(f"- {item.render()}")
            if item.discriminator:
                lines.append(f"  区分：{item.discriminator}")
        opened = sum(1 for item in state.hypotheses if item.is_open())
        lines.append(f"其中未结 {opened} 条。")
        return ToolResult(output="\n".join(lines), meta={"total": len(state.hypotheses)})

    def _require(self, state: TaskState, arguments: dict[str, Any]) -> Hypothesis:
        hypothesis_id = str(arguments.get("id") or "").strip()
        if not hypothesis_id:
            raise ToolError("需要 id（例如 hyp#1）。先用 hypothesis(action=\"list\") 看编号。")
        item = state.find_hypothesis(hypothesis_id)
        if item is None:
            known = "、".join(other.id for other in state.hypotheses) or "（还没有任何假设）"
            raise ToolError(f"没有 {hypothesis_id} 这条假设。现有：{known}。")
        return item
