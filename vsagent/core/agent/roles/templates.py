"""角色模板：一个角色一份，写明它交什么、要谁确认、带哪些固定限制。

**这是模板数据的唯一定义处。** 字段名与 `TaskSpec` 一致，形状是冻结数据类：
编译器与投影都按属性读，按字典键读的那一套已经删掉。

子目标与验收条件由意图模型写，模板只保留不随用户改口变化的资产清单：
交付物、确认点与固定限制。`required_outputs` 是认领交付物的默认依据；
Pocket 的 Atlas 与 Research 的 LigandDossier 由 `outputs_for()` 按子目标阶段
收窄，不在这里固定。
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


@dataclass(frozen=True)
class RoleTemplate:
    """一个角色的模板。字段名与 `TaskSpec` 同名同类型。"""

    required_outputs: tuple[str, ...] = ()
    approval_points: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()


TEMPLATES: dict[str, RoleTemplate] = {
    "research": RoleTemplate(required_outputs=("ResearchDossier", "LigandDossier")),
    "pocket": RoleTemplate(
        required_outputs=("PocketAtlas",),
        approval_points=(STRUCTURE_APPROVAL, POCKET_APPROVAL),
    ),
    "prepare": RoleTemplate(
        required_outputs=PREPARE_SCOPE_OUTPUTS["both"],
        approval_points=(PREPARE_APPROVAL,),
    ),
    "docking": RoleTemplate(
        required_outputs=("DockingRun",),
        approval_points=(DOCKING_APPROVAL,),
    ),
    "affinity": RoleTemplate(
        required_outputs=("AffinityModel", "AffinityPrediction"),
        approval_points=(AFFINITY_APPROVAL,),
    ),
    "analysis": RoleTemplate(required_outputs=("ScoringReport",)),
    "mechanism": RoleTemplate(required_outputs=("MechanismReport",)),
    "visualization": RoleTemplate(required_outputs=("ViewPage",)),
}
"""角色到模板的映射。每个角色一份。"""

GENERIC_TEMPLATE = RoleTemplate(required_outputs=("TaskReport",))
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


def outputs_for(
    role: str,
    subgoals: Iterable[Mapping[str, object]] = (),
    declared: Iterable[str] = (),
) -> tuple[str, ...]:
    """这次任务实际要交的交付物。

    模板保留 PocketAtlas、两份亲和力产物与两份调研档案作为旧规格的认领依据；
    新编译的任务按子目标阶段收窄：训练只交模型，预测只交预测表，调研只有检索
    配体时才多交 LigandDossier。机制子目标声明对接输入时多交一份
    InteractionKnowledge，只做假设或文献解释的机制任务不受影响。
    """
    template = template_for(role)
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
            if name in set(declared)
        ]
        return tuple(kept) if kept else template.required_outputs
    if role == "research":
        if "LigandDossier" in set(declared):
            return template.required_outputs
        stages = {
            str(row.get("stage") or "")
            for row in subgoals
            if str(row.get("agent") or "") == role
        }
        if RESEARCH_LIGAND_STAGE in stages:
            return template.required_outputs
        return ("ResearchDossier",)
    if role == "mechanism":
        for row in subgoals:
            if str(row.get("agent") or "") != role:
                continue
            inputs = row.get("inputs") or ()
            if isinstance(inputs, str):
                inputs = (inputs,)
            if "docking_result" in {str(item) for item in inputs}:
                return ("InteractionKnowledge", "MechanismReport")
        return template.required_outputs
    if role != "pocket":
        return template.required_outputs
    if "PocketAtlas" in set(declared):
        return ("PocketAtlas",)
    for row in subgoals:
        if str(row.get("agent") or "") != role:
            continue
        if str(row.get("stage") or "") == POCKET_ATLAS_STAGE:
            return ("PocketAtlas",)
    return ()
