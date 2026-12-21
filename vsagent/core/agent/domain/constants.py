"""领域共享取值。

这些取值只描述科研对象与交付的语义，不承载任务规格或计划状态。需要校验时
由实际使用它们的工具读取本模块；不再从协议层反向 import 任务合同。
"""

CANDIDATE_OBJECTIVES: tuple[str, ...] = (
    "hit_discovery",
    "mechanism_probe",
    "negative_control",
    "reference",
)

SCREENING_STRATEGIES: tuple[str, ...] = (
    "structure_based",
    "similarity_based",
    "hypothesis_driven",
    "generative",
)

LIGAND_SOURCE_KINDS: tuple[str, ...] = (
    "known_ligands",
    "homolog_ligands",
    "commercial_library",
    "fragment_library",
    "custom_library",
    "generated_library",
    "user_supplied",
)
