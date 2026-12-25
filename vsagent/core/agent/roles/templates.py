"""角色模板：一个角色一份，记录它支持交付什么、要谁确认、带哪些固定限制。

**这是模板数据的唯一定义处。** 数据类不可变；当前验收与工具校验按属性读取，
模板用于角色支持交付物与确认点校验，只保留不随用户改口变化的资产清单：
交付物、确认点与固定限制。`supported_outputs` 是该角色能交付的类型，
`required_outputs` 是该角色的默认交付物；调研与机制普通咨询不默认要求文档，
只有显式声明、阶段或输入依赖才追加交付物。Pocket 的 Atlas 由 `outputs_for()`
按显式声明或阶段收窄，不在这里固定。Prepare 不再有固定必交与固定确认点：
`required_outputs` 与 `approval_points` 都置空，只交被明确声明的受支持交付物。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

STRUCTURE_APPROVAL = "受体结构确认"
POCKET_APPROVAL = "结合口袋确认"
DOCKING_APPROVAL = "对接确认"
AFFINITY_APPROVAL = "亲和力确认"
APPROVAL_ORDER: tuple[str, ...] = (
    STRUCTURE_APPROVAL,
    POCKET_APPROVAL,
    DOCKING_APPROVAL,
    AFFINITY_APPROVAL,
)
# 确认点要对应一个具体工具才能机械核对：验收条件写确认点的名字，
# 收口时看这个工具有没有用户放行记录。没列出的确认点只能人工判断。
# Prepare 不再有固定确认点（也不再固定交 PreparedReceptor/PreparedLigandSet）：
# 旧「受体准备确认」映射只服务旧范围模板，已随本单移除。
APPROVAL_TOOLS: dict[str, tuple[str, ...]] = {
    STRUCTURE_APPROVAL: ("switch_receptor",),
    POCKET_APPROVAL: ("define_pocket",),
    DOCKING_APPROVAL: ("dock",),
    AFFINITY_APPROVAL: ("score_affinity", "fit_affinity"),
}


DELEGATION_TEMPLATE = """请解决以下问题
{goal}

用户原话
{user_request}

背景
{background}

用户明确要求
{explicit_requirements}

必要前提
{necessary_preconditions}

可推断要求
{inferred_requirements}

可选扩展（仅在影响主问题时考虑）
{optional_extensions}

已确认的事实
{confirmed_context}

指定方法、限制和排除项
{constraints}

需要交付的结果
{required_outputs}

{scope_note}

在当前范围内自主选择方法。返回主控可以直接采用的正式答复与必要证据。部分完成时说明缺口、原因和实际影响。"""

DELEGATION_SCOPE_NOTE = (
    "本次委派分为用户明确要求、必要前提、可推断要求和可选扩展。"
    "只有用户明确要求或保证结果正确所必需的条件才作为必交项；"
    "可选扩展标注为“仅在影响主问题时考虑”，不得写成完成门槛。"
    "专业角色可以根据实际输入选择方法；"
    "不要为了展示能力而执行额外计算或生成额外文件。"
)


def delegation_prompt(
    *,
    goal: str,
    user_request: str = "",
    background: str = "",
    confirmed_context: str = "",
    explicit_requirements: str = "",
    necessary_preconditions: str = "",
    inferred_requirements: str = "",
    optional_extensions: str = "",
    constraints: str = "",
    required_outputs: str = "",
) -> str:
    """Render the delegation template, omitting blank optional sections.

    The template text is the single source: every rendered block comes from
    ``DELEGATION_TEMPLATE`` without a second copy of the wording.
    """
    import re

    scoped = any(
        str(value or "").strip()
        for value in (
            user_request,
            explicit_requirements,
            necessary_preconditions,
            inferred_requirements,
            optional_extensions,
            required_outputs,
        )
    )
    values = {
        "goal": goal,
        "user_request": user_request,
        "background": background,
        "confirmed_context": confirmed_context,
        "explicit_requirements": explicit_requirements,
        "necessary_preconditions": necessary_preconditions,
        "inferred_requirements": inferred_requirements,
        "optional_extensions": optional_extensions,
        "constraints": constraints,
        "required_outputs": required_outputs,
        "scope_note": DELEGATION_SCOPE_NOTE if scoped else "",
    }
    blocks: list[str] = []
    for block in DELEGATION_TEMPLATE.strip().split("\n\n"):
        names = re.findall(r"\{([a-z_]+)\}", block)
        if names and not all(str(values.get(name) or "").strip() for name in names):
            continue
        rendered = block
        for name in names:
            rendered = rendered.replace("{" + name + "}", str(values[name]).strip())
        blocks.append(rendered)
    return "\n\n".join(blocks).strip() + "\n"


@dataclass(frozen=True)
class RoleTemplate:
    """一个角色的模板：能力、交付物与限制。"""

    required_outputs: tuple[str, ...] = ()
    supported_outputs: tuple[str, ...] = ()
    approval_points: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()


TEMPLATES: dict[str, RoleTemplate] = {
    "research": RoleTemplate(
        supported_outputs=("ResearchDossier", "LigandDossier"),
    ),
    "pocket": RoleTemplate(
        required_outputs=("PocketAtlas",),
        supported_outputs=("PocketAtlas",),
        approval_points=(STRUCTURE_APPROVAL, POCKET_APPROVAL),
    ),
    "prepare": RoleTemplate(
        required_outputs=(),
        supported_outputs=("PreparedReceptor", "PreparedLigandSet"),
        approval_points=(),
    ),
    "docking": RoleTemplate(
        required_outputs=("DockingRun",),
        supported_outputs=("DockingRun",),
        approval_points=(DOCKING_APPROVAL,),
    ),
    "affinity": RoleTemplate(
        required_outputs=("AffinityModel", "AffinityPrediction"),
        supported_outputs=("AffinityModel", "AffinityPrediction"),
        approval_points=(AFFINITY_APPROVAL,),
    ),
    "analysis": RoleTemplate(
        required_outputs=("ScoringReport",),
        supported_outputs=("ScoringReport",),
    ),
    "mechanism": RoleTemplate(
        supported_outputs=("MechanismReport", "InteractionKnowledge"),
    ),
    "visualization": RoleTemplate(
        required_outputs=("ViewPage",),
        supported_outputs=("ViewPage",),
    ),
}
"""角色到模板的映射。每个角色一份。"""

GENERIC_TEMPLATE = RoleTemplate(
    required_outputs=("TaskReport",),
    supported_outputs=("TaskReport",),
)
"""没有专用模板的角色用这一份。"""


POCKET_ATLAS_STAGE = "pocket_analysis"
"""Pocket 只在这一阶段交 PocketAtlas；其余任务按需返回工具产物与报告。"""

AFFINITY_TRAINING_STAGE = "affinity_training"
AFFINITY_SCORING_STAGE = "affinity_scoring"
AFFINITY_STAGE_OUTPUTS: dict[str, str] = {
    AFFINITY_TRAINING_STAGE: "AffinityModel",
    AFFINITY_SCORING_STAGE: "AffinityPrediction",
}
"""训练只交模型、预测只交预测表；两段都做时两条子目标各写一个阶段。"""

RESEARCH_LIGAND_STAGE = "ligand_analysis"
"""Research 检索活性配体或类似物时挂这个阶段；交付物据此追加 LigandDossier。"""


def template_for(role: str) -> RoleTemplate:
    """认得的角色给它的模板，认不得的给通用模板。模板的唯一读取入口。"""
    return TEMPLATES.get(role, GENERIC_TEMPLATE)


def supported_outputs_for(role: str) -> tuple[str, ...]:
    """该角色能交付的类型（按模板声明的稳定顺序）。"""
    template = template_for(role)
    return template.supported_outputs or template.required_outputs


def outputs_for(
    role: str,
    subgoals: Iterable[Mapping[str, object]] = (),
    declared: Iterable[str] = (),
) -> tuple[str, ...]:
    """这次任务要交的交付物：默认交付物 + 明确声明 + 阶段/输入依赖要求的交付物。

    规则：
    - `declared` 里出现未知交付物名时直接报错（不静默丢掉）；本角色不支持的名字
      也不算「能交」，但会先按模板声明核对，避免把名字拼错当成空交付。
    - 声明集合与角色支持的交付物取交集，结果按 `supported_outputs_for` 的稳定顺序。
    - 调研、机制、Pocket 普通咨询不默认要求文档；声明或阶段才追加。
    - Prepare 没有默认必交：只交被明确声明且该角色支持的交付物。
    """
    template = template_for(role)
    supported = supported_outputs_for(role)
    declared_raw = [str(name).strip() for name in declared if str(name).strip()]
    unknown = [name for name in declared_raw if name not in supported]
    if unknown:
        raise ValueError(
            f"{role} 不支持的交付物：{'、'.join(unknown)}；"
            f"它支持的只有：{'、'.join(supported) or '无'}"
        )
    declared_set = set(declared_raw)
    stages = {
        str(row.get("stage") or "")
        for row in subgoals
        if str(row.get("agent") or "") == role
    }
    wanted: list[str] = []
    if role == "affinity":
        for stage, output in AFFINITY_STAGE_OUTPUTS.items():
            if stage in stages and output not in wanted:
                wanted.append(output)
        if not wanted:
            wanted = [
                name for name in template.required_outputs if name in declared_set
            ] or list(template.required_outputs)
        return tuple(name for name in supported if name in wanted)
    if role == "research":
        for name in supported:
            if name in declared_set and name not in wanted:
                wanted.append(name)
        if RESEARCH_LIGAND_STAGE in stages and "LigandDossier" not in wanted:
            wanted.append("LigandDossier")
        return tuple(name for name in supported if name in wanted)
    if role == "mechanism":
        for row in subgoals:
            if str(row.get("agent") or "") != role:
                continue
            inputs = row.get("inputs") or ()
            if isinstance(inputs, str):
                inputs = (inputs,)
            if "docking_result" in {str(item) for item in inputs}:
                if "InteractionKnowledge" not in wanted:
                    wanted.append("InteractionKnowledge")
        if "MechanismReport" in declared_set and "MechanismReport" not in wanted:
            wanted.append("MechanismReport")
        if "InteractionKnowledge" in declared_set and "InteractionKnowledge" not in wanted:
            wanted.append("InteractionKnowledge")
        return tuple(wanted)
    if role == "pocket":
        if "PocketAtlas" in declared_set or POCKET_ATLAS_STAGE in stages:
            wanted.append("PocketAtlas")
        return tuple(name for name in supported if name in wanted)
    if role == "prepare":
        wanted = [name for name in supported if name in declared_set]
        return tuple(wanted)
    wanted = list(template.required_outputs) + [
        name for name in supported if name in declared_set
    ]
    return tuple(name for name in supported if name in wanted)
