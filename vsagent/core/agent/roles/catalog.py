"""角色目录：八个专业 Agent 的工作、权限与操作取值。

这个文件只放常量，不 import 任何模块。协议层、提示词、编译器、路由与判据都从这里
取同一份数据，避免同一条规则写两遍、改一处忘一处。

三组数据：

- `ROLES`：主控加八个专业角色。`AGENTS` 只含八个专业角色，也是 `operations` 的取值。
- `DUTIES`：每个角色能做什么，给意图提示词与角色身份段使用。它只描述工作，不参与路由。
- `PERMISSIONS`：每个角色允许的动作类别，供派发前核对任务授权。

排除项只保留原话，不映射成角色：哪些操作入选由 `IntentSpec.operations` 表达。
"""

from __future__ import annotations

AGENTS: tuple[str, ...] = (
    "research",
    "pocket",
    "prepare",
    "docking",
    "affinity",
    "analysis",
    "mechanism",
    "visualization",
)
"""八个专业角色。意图里的 `operations` 只能取这些名字。"""

ROLES: tuple[str, ...] = ("principal",) + AGENTS
"""主控加八个专业角色。"""

OPERATIONS: tuple[str, ...] = AGENTS
"""意图操作的取值。操作就是子 Agent，不再经过能力名。"""

STAGES: tuple[str, ...] = (
    "structure_discovery",
    "pocket_analysis",
    "ligand_analysis",
    "screening",
    "evaluation",
    "affinity_training",
    "affinity_scoring",
)
"""科研阶段。前五个描述计算流程；亲和力的训练与预测各自再单列一个。

同属评价阶段，但训练与预测的交付物、开工输入与完成条件都不同：合成一个阶段，
模板就只能按「两件都交」写，训练完再预测的任务也分不清当前该按哪份规则做。
"""

ROLE_STAGES: dict[str, tuple[str, ...]] = {
    # research 的 ligand_analysis 同时是「这次要检索配体」的标记，交付物据此追加 LigandDossier。
    "research": ("ligand_analysis",),
    "pocket": ("structure_discovery", "pocket_analysis"),
    "prepare": ("screening",),
    "docking": ("screening",),
    # `evaluation` 保留给旧规格：只写评价阶段的任务仍按两件交付物处理。
    "affinity": ("evaluation", "affinity_training", "affinity_scoring"),
    "analysis": ("evaluation",),
    "mechanism": ("evaluation",),
    "visualization": (),
}
"""每个角色允许挂的阶段。模型写子目标时按这张表选，空元组表示不挂阶段。"""

TITLES: dict[str, str] = {
    "principal": "主控：拆解目标、派发与汇总",
    "research": "调研：靶点、受体与配体情报",
    "pocket": "口袋：识别与画像",
    "prepare": "准备：受体与配体",
    "docking": "对接：位姿与构象搜索",
    "affinity": "亲和力：预测与模型微调",
    "analysis": "分析：结果整合与候选评价",
    "mechanism": "机制：构效关系与假设",
    "visualization": "展示：交互与视图",
}

NOTES: dict[str, str] = {
    "principal": "只做拆解、派发与汇总，不亲自执行领域动作。",
    "research": "只做检索、证据分级与档案撰写；可提配体空间建议，不决定策略与口袋受体，不生成分子，模型先验不当事实。",
    "pocket": "结构、口袋与画像；只描述结构与口袋，不解释对接位姿或配体机制；改共享状态的动作由父会话确认后执行。",
    "prepare": "把原始结构准备成可对接产物；按既定策略建库，不改研究范围；先预演再确认。",
    "docking": "执行对接并检查位姿质量；不替用户改参数。",
    "affinity": "训练模型与预测亲和力是两件事，按子目标只做要的那件；样本不足时直说做不了。",
    "analysis": "把多路结果合成候选表并做效率体检；不重新对接；不把不同物理意义的分数合成单一排序。",
    "mechanism": "解释结合模式与构效关系，按需写假设；探针绑定假设与预期读出；区分证据与推断。",
    "visualization": "只出视图页；取数与计算交给前面的角色。",
}

DUTIES: dict[str, tuple[str, ...]] = {
    "principal": (),
    "research": (
        "靶点身份、功能与可成药性",
        "疾病关联、临床与安全性",
        "口袋情报与模型先验",
        "已知活性配体与来源",
        "已知配体与类似物检索",
        "配体空间假设与来源依据",
        "文献、本机语料与网页证据",
    ),
    "pocket": (
        "实验结构检索与结构目录",
        "候选结合口袋识别与口袋目录",
        "口袋几何与理化画像",
        "结构叠合与构象差异比较",
        "口袋选择性与相似口袋比较",
    ),
    "prepare": (
        "受体准备",
        "配体清理与准备",
    ),
    "docking": (
        "分子对接与构象搜索",
        "位姿质量检查",
    ),
    "affinity": (
        "亲和力模型微调",
        "亲和力预测",
    ),
    "analysis": (
        "多路结果整合",
        "候选评价与类药性",
        "评分一致性检查",
        "多目标候选评价与用途分组",
    ),
    "mechanism": (
        "结合模式与关键残基",
        "构效关系、药效团与配体叠合",
        "支持与反证整理",
        "假设状态审查",
    ),
    "visualization": (
        "结构、口袋、位姿与候选表的视图页",
    ),
}
"""每个角色能做什么。只用于说明与提示词，不参与路由。"""

WHEN: dict[str, str] = {
    "principal": "",
    "research": "用户问靶点身份、功能、疾病、可成药性、口袋情报、已知活性配体或文献证据，或者筛选前需要先查清这些信息。没有给出 uniprot、pdb id 或者具体的结构、任务时，只能调用这个角色。",
    "pocket": "用户要结构、要口袋、要口袋特征，或者筛选前结构和口袋还没定。没有给出 uniprot、pdb id或者具体的结构、口袋时，不能调用这个角色。",
    "prepare": "已有结构和配体，要整理成可以直接对接的输入。",
    "docking": "用户要对接、要位姿、要对接打分。",
    "affinity": "用户要预测亲和力或训练该靶点的模型。",
    "analysis": "用户要比较结果、整合候选表或评价可靠性。",
    "mechanism": "用户要解释机制、找关键残基或验证假设。",
    "visualization": "用户要看图、要页面或要可视化。",
}
"""每个角色的典型选择时机，给意图提示词使用。"""

PERMISSIONS: dict[str, tuple[str, ...]] = {
    "principal": (),
    "research": ("read",),
    "pocket": ("read", "analyze", "execute", "write"),
    "prepare": ("execute", "write"),
    "docking": ("execute", "write"),
    "affinity": ("read", "analyze", "write"),
    "analysis": ("read", "analyze", "write"),
    "mechanism": ("read", "analyze", "write"),
    "visualization": ("read",),
}
"""角色允许的动作类别。读与写分开，便于派发前核对授权。"""

REPORT_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "principal": (),
    "research": (),
    "pocket": (),
    "prepare": (),
    "docking": (),
    "affinity": (),
    "analysis": (),
    "mechanism": (),
    "visualization": (),
}
"""报告字段清单。子 agent 看不到这些字段，不能再拿它们当扣分项。"""

TIMEOUT_MINUTES: dict[str, float | None] = {
    "principal": None,
    "research": 30,
    "pocket": 45,
    "prepare": 60,
    "docking": 120,
    "affinity": 90,
    "analysis": 40,
    "mechanism": 30,
    "visualization": 20,
}
"""单个角色的安全网（分钟）。"""

PREPARE_SCOPES: tuple[str, ...] = ("receptor", "ligands", "both")
"""Prepare 子目标的范围。不写按 `both` 处理。"""

PREPARE_SCOPE_INPUTS: dict[str, tuple[str, ...]] = {
    "receptor": ("pocket",),
    "ligands": ("ligand_set",),
    "both": ("pocket", "ligand_set"),
}
"""每种 Prepare 范围开工前需要的输入键。"""

PREPARE_DEFAULT_SCOPE = "both"
"""子目标没写范围时的默认值：受体与配体都准备。"""

PREPARE_SCOPE_PRODUCES: dict[str, tuple[str, ...]] = {
    "receptor": ("prepared_receptor",),
    "ligands": ("prepared_ligand_set",),
    "both": ("prepared_receptor", "prepared_ligand_set"),
}
"""每种 Prepare 范围能产出哪些输入键；范围之外的产物不算已有着落。

`ligand_set` 是未准备的候选集，由调研或用户提供；准备只消费它，产出
`prepared_ligand_set`。两段都让 `prepare` 产出同名键，会让调研与准备互为上游。
"""

ROLE_REQUIRED_INPUTS: dict[str, tuple[str, ...]] = {
    "prepare": ("pocket", "ligand_set"),
    "docking": ("prepared_receptor", "prepared_ligand_set"),
    "affinity": ("prepared_receptor", "prepared_ligand_set"),
}
"""角色开工前需要的输入键。缺了这些、又没有前置角色能产出时，计划记一条未决输入。

`prepare` 这一行是默认范围 `both` 的写法；具体任务按子目标的 `scope` 取
`PREPARE_SCOPE_INPUTS`，见 `TaskSpec.required_inputs_for()`。

`affinity` 的训练与预测要的键不同（训练用 `ligand_set`，预测用
`prepared_ligand_set`），子目标应显式写 `inputs`；这里的两项是没有声明时的
保守默认。"""

ROLE_PROVIDED_INPUTS: dict[str, tuple[str, ...]] = {
    "pocket": ("pocket",),
    "prepare": ("prepared_receptor", "prepared_ligand_set"),
    "docking": ("docking_result",),
    "affinity": ("affinity_scores",),
}
"""用户自带哪些输入时，对应角色不再被自动补进计划。

键名与 `intent_prompt.INTENT_PROMPT` 里的 `inputs` 说明一致。
一个角色列了多个键时，全部给出才算自带；例如只给准备好的受体、没给配体集，
`prepare` 仍要跑。显式写进 `roles` 或子目标的角色不受这张表影响。
"""

INPUT_PRODUCERS: dict[str, tuple[str, ...]] = {
    "pocket": ("pocket",),
    "ligand_set": ("research",),
    "prepared_receptor": ("prepare",),
    "prepared_ligand_set": ("prepare",),
    "docking_result": ("docking",),
    "affinity_scores": ("affinity",),
}
"""哪个角色能产出哪个输入键。

它与 `ROLE_PROVIDED_INPUTS` 回答的是两件事：后者问「用户给了这些，谁可以整段不跑」；
前者问「计划里谁做得出这个输入」。用户自带 `ligand_set` 时，`research` 不在
`ROLE_PROVIDED_INPUTS` 里，于是不会被误判成自带；路由再按 `available_inputs`
决定要不要补 `research`。一个键只留一个生产者；同一个键有多个生产者时，路由器
仍要能只选一个，避免把数据来源写成相互依赖。
"""

SUBGOAL_INPUT_KEYS: tuple[str, ...] = tuple(INPUT_PRODUCERS)
"""子目标 `inputs` 能写的键。这些键都有生产角色，写了才知道该补谁。"""

INPUT_KINDS: dict[str, str] = {
    "pocket": "pocket",
    "ligand_set": "ligand_set",
    "prepared_receptor": "prepared_receptor",
    "prepared_ligand_set": "prepared_ligand_set",
    "docking_result": "docking_result",
    "affinity_scores": "affinity_scores",
}
"""每个输入键期望的科研对象类型。绑定输入时按它核对句柄指向的对象。"""

MULTI_INPUT_KEYS: tuple[str, ...] = ("pocket", "docking_result")
"""允许一次绑定多个对象的输入键。其余键只取第一个可用句柄。"""

ROLE_CAPABILITIES: dict[str, dict[str, tuple[str, ...]]] = {
    "research": {
        "inputs": (),
        "outputs": ("ligand_set", "pocket"),
        "prerequisites": (),
        "limits": ("literature_evidence_only",),
    },
    "pocket": {
        "inputs": (),
        "outputs": ("pocket",),
        "prerequisites": (),
        "limits": ("structure_and_pocket_only",),
    },
    "prepare": {
        "inputs": ("pocket", "ligand_set"),
        "outputs": ("prepared_receptor", "prepared_ligand_set"),
        "prerequisites": ("pocket",),
        "limits": ("ligand_pdb_required_for_cocrystal_tasks",),
    },
    "docking": {
        "inputs": ("prepared_receptor", "prepared_ligand_set"),
        "outputs": ("docking_result",),
        "prerequisites": ("prepare",),
        "limits": ("prepared_inputs_required",),
    },
    "affinity": {
        "inputs": ("prepared_receptor", "prepared_ligand_set", "ligand_set"),
        "outputs": ("affinity_scores",),
        "prerequisites": ("prepare",),
        "limits": ("model_applicability_checked", "training_needs_cocrystal_or_pocket"),
    },
    "analysis": {
        "inputs": ("docking_result", "affinity_scores"),
        "outputs": (),
        "prerequisites": (),
        "limits": ("no_redocking",),
    },
    "mechanism": {
        "inputs": ("docking_result", "ligand_set"),
        "outputs": (),
        "prerequisites": (),
        "limits": ("inference_needs_evidence",),
    },
    "visualization": {
        "inputs": (),
        "outputs": (),
        "prerequisites": (),
        "limits": ("display_only",),
    },
}
"""角色与工具的机器可读能力信息：输入种类、输出种类、前置角色与限制。

路由与预检直接读这张表，不从工具名称或描述文本推断输入输出。字段与
`agents.toml` 里对应角色的 `inputs` / `outputs` / `prerequisites` / `limits`
保持一致，`validate()` 会核对。
"""

ROLE_ACCEPTS_PROVISIONAL: dict[str, bool] = {
    "research": True,
    "pocket": True,
    "prepare": False,
    "docking": False,
    "affinity": False,
    "analysis": False,
    "mechanism": False,
    "visualization": True,
}
"""角色能否把临时产物当输入。能看与能据此下结论是两件事。"""


def validate() -> list[str]:
    """核对目录自身。返回问题清单，空列表表示通过。"""
    problems: list[str] = []
    if set(AGENTS) - set(ROLES):
        problems.append(f"AGENTS 里有不在 ROLES 的名字：{'、'.join(sorted(set(AGENTS) - set(ROLES)))}")
    for role in ROLES:
        if role not in TITLES:
            problems.append(f"{role} 没有标题")
        if role not in NOTES:
            problems.append(f"{role} 没有一句话职责")
        if role != "principal" and not DUTIES.get(role):
            problems.append(f"{role} 没有工作说明")
        if role not in PERMISSIONS:
            problems.append(f"{role} 没有权限声明")
        for permission in PERMISSIONS.get(role, ()):
            if permission not in ("read", "analyze", "execute", "write"):
                problems.append(f"{role} 的权限取值不认识：{permission}")
        for field in REPORT_REQUIREMENTS.get(role, ()):
            if field not in ("evidence_refs", "artifact_refs", "limitations", "unresolved_questions"):
                problems.append(f"{role} 要求了不认识的报告字段：{field}")
        if role != "principal" and not TIMEOUT_MINUTES.get(role):
            problems.append(f"{role} 没有执行时限")
    for role, keys in ROLE_PROVIDED_INPUTS.items():
        if role not in AGENTS:
            problems.append(f"自带输入表里有不存在的角色：{role}")
        if not keys:
            problems.append(f"{role} 的自带输入是空的")
    for role, keys in ROLE_REQUIRED_INPUTS.items():
        if role not in AGENTS:
            problems.append(f"必需输入表里有不存在的角色：{role}")
        if not keys:
            problems.append(f"{role} 的必需输入是空的")
    for key, producers in INPUT_PRODUCERS.items():
        if not key:
            problems.append("输入生产者表里有空的输入名")
        if not producers:
            problems.append(f"{key} 没有生产者")
        for producer in producers:
            if producer not in AGENTS:
                problems.append(f"{key} 的生产者不存在：{producer}")
    for role, keys in ROLE_REQUIRED_INPUTS.items():
        for key in keys:
            if key not in INPUT_PRODUCERS:
                problems.append(f"{role} 需要的 {key} 没有生产者")
    if PREPARE_DEFAULT_SCOPE not in PREPARE_SCOPES:
        problems.append(f"Prepare 的默认范围不在取值里：{PREPARE_DEFAULT_SCOPE}")
    for scope in PREPARE_SCOPES:
        keys = PREPARE_SCOPE_INPUTS.get(scope, ())
        if not keys:
            problems.append(f"Prepare 范围 {scope} 没有输入")
        for key in keys:
            if key not in INPUT_PRODUCERS:
                problems.append(f"Prepare 范围 {scope} 需要的 {key} 没有生产者")
    for scope in sorted(set(PREPARE_SCOPE_INPUTS) - set(PREPARE_SCOPES)):
        problems.append(f"Prepare 输入表里有不认识的范围：{scope}")
    for scope in PREPARE_SCOPES:
        if scope not in PREPARE_SCOPE_PRODUCES:
            problems.append(f"Prepare 范围 {scope} 没有产出表")
        for key in PREPARE_SCOPE_PRODUCES.get(scope, ()):
            if key not in INPUT_PRODUCERS:
                problems.append(f"Prepare 范围 {scope} 产出的 {key} 不在生产者表里")
    for scope in sorted(set(PREPARE_SCOPE_PRODUCES) - set(PREPARE_SCOPES)):
        problems.append(f"Prepare 产出表里有不认识的范围：{scope}")
    for role in AGENTS:
        if role not in ROLE_STAGES:
            problems.append(f"{role} 没有阶段条目：不挂阶段也要写一行")
            continue
        for stage in ROLE_STAGES[role]:
            if stage not in STAGES:
                problems.append(f"{role} 的阶段不认识：{stage}")
    for role in sorted(set(ROLE_STAGES) - set(AGENTS)):
        problems.append(f"阶段表里有不存在的角色：{role}")
    for role in AGENTS:
        capability = ROLE_CAPABILITIES.get(role)
        if capability is None:
            problems.append(f"{role} 没有能力声明")
            continue
        for field in ("inputs", "outputs", "prerequisites", "limits"):
            values = capability.get(field)
            if not isinstance(values, tuple):
                problems.append(f"{role} 的能力字段 {field} 应当是元组")
        for key in capability.get("inputs", ()):
            if key not in INPUT_KINDS:
                problems.append(f"{role} 的能力输入不认识：{key}")
        for key in capability.get("outputs", ()):
            if key not in INPUT_PRODUCERS:
                problems.append(f"{role} 的能力输出不认识：{key}")
        for name in capability.get("prerequisites", ()):
            if name not in AGENTS:
                problems.append(f"{role} 的能力前置不存在：{name}")
    for role in sorted(set(ROLE_CAPABILITIES) - set(AGENTS)):
        problems.append(f"能力表里有不存在的角色：{role}")
    return problems
