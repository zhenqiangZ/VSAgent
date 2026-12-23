"""角色模板：一个角色一份，记录它支持交付什么、要谁确认、带哪些固定限制。

**这是模板数据的唯一定义处。** 数据类不可变；当前验收与工具校验按属性读取，
模板用于角色支持交付物与确认点校验，只保留不随用户改口变化的资产清单：
交付物、确认点与固定限制。`supported_outputs` 是该角色能交付的类型，
`required_outputs` 是该角色的默认交付物；调研与机制普通咨询不默认要求文档，
只有显式声明、阶段或输入依赖才追加交付物。Pocket 的 Atlas 由 `outputs_for()`
按显式声明或阶段收窄，不在这里固定。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

STRUCTURE_APPROVAL = "受体结构确认"
POCKET_APPROVAL = "结合口袋确认"
PREPARE_APPROVAL = "受体准备确认"
PREPARE_SCOPE_OUTPUTS: dict[str, tuple[str, ...]] = {
    "receptor": ("PreparedReceptor",),
    "ligands": ("PreparedLigandSet",),
    "both": ("PreparedReceptor", "PreparedLigandSet"),
}
"""Prepare 每种范围交什么。任务只要求一半时，不要顺手交另一半。"""
DOCKING_APPROVAL = "对接确认"
AFFINITY_APPROVAL = "亲和力确认"
APPROVAL_ORDER: tuple[str, ...] = (
    STRUCTURE_APPROVAL,
    POCKET_APPROVAL,
    PREPARE_APPROVAL,
    DOCKING_APPROVAL,
    AFFINITY_APPROVAL,
)
# 确认点要对应一个具体工具才能机械核对：验收条件写确认点的名字，
# 收口时看这个工具有没有用户放行记录。没列出的确认点只能人工判断。
APPROVAL_TOOLS: dict[str, tuple[str, ...]] = {
    STRUCTURE_APPROVAL: ("switch_receptor",),
    POCKET_APPROVAL: ("define_pocket",),
    PREPARE_APPROVAL: ("prepare_receptor", "prepare_ligands"),
    DOCKING_APPROVAL: ("dock",),
    AFFINITY_APPROVAL: ("score_affinity", "fit_affinity"),
}


DELEGATION_TEMPLATE = """请解决以下问题。
{goal}

用户原始要求
{user_request}

已确认信息与可用输入
{confirmed_context}

必须遵守的条件与排除项
{constraints}

用户期望的交付
{deliverables}

请在现有权限内自主选择方法。返回主控可直接交付的正式回答及必要依据。未完成时指出具体缺口、原因和影响。"""


def delegation_prompt(
    *,
    goal: str,
    user_request: str = "",
    confirmed_context: str = "",
    constraints: str = "",
    deliverables: str = "",
) -> str:
    """Render the delegation template, omitting blank optional sections."""
    parts = ["请解决以下问题。", goal.strip()]
    for heading, value in (
        ("用户原始要求", user_request),
        ("已确认信息与可用输入", confirmed_context),
        ("必须遵守的条件与排除项", constraints),
        ("用户期望的交付", deliverables),
    ):
        text = value.strip()
        if text:
            parts.extend((heading, text))
    parts.append(
        "请在现有权限内自主选择方法。返回主控可直接交付的正式回答及必要依据。"
        "未完成时指出具体缺口、原因和影响。"
    )
    return "\n\n".join(part for part in parts if part).strip() + "\n"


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
        required_outputs=PREPARE_SCOPE_OUTPUTS["both"],
        supported_outputs=("PreparedReceptor", "PreparedLigandSet"),
        approval_points=(PREPARE_APPROVAL,),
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
    """该角色能交付的类型；旧模板没写这一项时退回默认交付物。"""
    template = template_for(role)
    return template.supported_outputs or template.required_outputs


def outputs_for(
    role: str,
    subgoals: Iterable[Mapping[str, object]] = (),
    declared: Iterable[str] = (),
) -> tuple[str, ...]:
    """这次任务默认要交的交付物，以及显式声明、阶段或输入依赖要求的交付物。

    普通调研与机制咨询默认不强制文档；声明了 LigandDossier 或进入配体分析阶段
    才要求配体档案，机制子目标声明对接输入时才要求 InteractionKnowledge。
    其它角色保留原有默认交付物；Pocket 只在声明或指定阶段要求 Atlas。
    """
    template = template_for(role)
    declared_set = {str(name).strip() for name in declared if str(name).strip()}
    if role == "affinity":
        stages = {
            str(row.get("stage") or "")
            for row in subgoals
            if str(row.get("agent") or "") == role
        }
        wanted = [
            output
            for stage, output in AFFINITY_STAGE_OUTPUTS.items()
            if stage in stages
        ]
        if wanted:
            return tuple(
                name for name in template.required_outputs if name in wanted
            )
        kept = [
            name
            for name in template.required_outputs
            if name in declared_set
        ]
        return tuple(kept) if kept else template.required_outputs
    if role == "research":
        wanted = [
            name
            for name in supported_outputs_for(role)
            if name in declared_set
        ]
        stages = {
            str(row.get("stage") or "")
            for row in subgoals
            if str(row.get("agent") or "") == role
        }
        if RESEARCH_LIGAND_STAGE in stages and "LigandDossier" not in wanted:
            wanted.append("LigandDossier")
        return tuple(
            name for name in supported_outputs_for(role) if name in wanted
        )
    if role == "mechanism":
        names: list[str] = []
        for row in subgoals:
            if str(row.get("agent") or "") != role:
                continue
            inputs = row.get("inputs") or ()
            if isinstance(inputs, str):
                inputs = (inputs,)
            if "docking_result" in {str(item) for item in inputs}:
                if "InteractionKnowledge" not in names:
                    names.append("InteractionKnowledge")
        if "MechanismReport" in declared_set and "MechanismReport" not in names:
            names.append("MechanismReport")
        if "InteractionKnowledge" in declared_set and "InteractionKnowledge" not in names:
            names.append("InteractionKnowledge")
        return tuple(names)
    if role != "pocket":
        return template.required_outputs
    if "PocketAtlas" in declared_set:
        return ("PocketAtlas",)
    for row in subgoals:
        if str(row.get("agent") or "") != role:
            continue
        if str(row.get("stage") or "") == POCKET_ATLAS_STAGE:
            return ("PocketAtlas",)
    return ()
