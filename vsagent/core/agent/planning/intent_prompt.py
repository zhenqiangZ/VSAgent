"""意图解析的提示词与角色目录。

主控每轮第一步调用 `route_intent`，这一段就是那个工具的定义文字：
字段、两条轴、四条硬规则，以及「缺什么」与「问什么」的分界。角色目录由
`roles/catalog.py` 生成，不手写第二份。
"""

from __future__ import annotations

from vsagent.core.agent.roles.catalog import AGENTS, DUTIES, NOTES, ROLE_STAGES, TITLES, WHEN
from vsagent.core.agent.roles.templates import POCKET_ATLAS_STAGE, template_for

HEAD = """你是科研意图解析器。读用户这一句，输出结构化意图，供本轮分工使用。

能确定就写，不能确定就留空；不要编造编号、突变体、物种或筛选库。

字段：
- goal：一句话说清用户最终想解决什么问题。
- objects：用户说到的科研对象，每项写 type、label、ref、origin。
  · type 只能是 target、structure、pocket、ligand、pose、score、artifact、hypothesis。
  · label 是用户说的名字；ref 写已有引用，新对象留空；origin 取 existing、new、current。
- operations：用户希望执行什么操作。取值只能是八个角色名，可以多选。
- subgoals：可选。每项写 agent、goal，可选 stage、inputs；prepare 再写 scope。
  · agent 取 operations 里的角色名，goal 是一句可执行子目标。
  · stage 取角色目录里该角色列出的阶段；调研检索配体写 ligand_analysis。
  · inputs 写输入键：机制解释位姿用 docking_result，构效关系用 ligand_set，只做假设或
    文献解释不必写；重对接验证用 prepared_receptor 与 docking_result，普通对接不必写。
  · 亲和力训练写 affinity_training、inputs=prepared_receptor+ligand_set；预测写
    affinity_scoring、inputs=prepared_receptor+prepared_ligand_set；两件都做写两条。
  · scope 只用于 prepare：receptor、ligands、both；只做一段时务必写，否则按 both。
- acceptance_criteria：可选。每条写 kind、target、output。
  · kind 只能是 artifact_exists、handle_registered、evidence_ref、approval_recorded、review_required、
    batch_coverage、batch_quality。
  · target 按固定写法：artifact:pockets、handle:receptor、path:runs、approval:名字；
    evidence_ref 写来源，review_required 写问题。
  · output 是这条检查对应的交付物，必须在该角色的交付物清单里。
  · batch_coverage 另写 metric（ingest、prepare、docking、qualified）与 expected（数量）；
    batch_quality 另写 metric=pdbqt_usable_rate 与 min_rate（0 到 1）。
- acceptance_scope：可选，用户给出总量、要求全库或允许排除时写。source_total 是源清单
  分子数，expected_docked 是要完成对接的数量；coverage_mode 取 pilot 或 full_library，
  全库只在用户明确要求时写；有 exclusions 时必须 allow_exclusions=true 并逐条写 id。
  用户没说总量就不要自己估，留空。
- constraints：用户明确提出的要求，逐条照抄原意。
- exclusions：用户明确禁止的事，逐条照抄。**这一项不许合并、不许改写。**
- expected_outputs：用户希望拿到什么。
- inputs：已知输入，键：target、structure、pocket、ligand_set、
  prepared_receptor、prepared_ligand_set、docking_result、affinity_scores。
- missing_information：完成任务还缺什么。**用户要求的就是“去发现”的，不算缺。**
- clarification_required：不回答就无法开始的问题。没有问题就给空数组。
- confidence：0 到 1。
- uncertainties：你推断出来但用户没明说的东西。

两条轴：
- task_relation：new、continue、modify、compare、resume、none。
  · new：新任务。
  · continue：目标不变，接着做，或补要求、加禁止、追加子目标。
  · modify：目标本身变了——换对象、换突变体、换范围。
  · compare：把两组已有对象或结果放在一起比较。
  · resume：明确要恢复以前的任务。
  · none：与科研任务无关，或者只是查进度、取消、闲聊。
  **分界线只有一条：完成的目标本身有没有变。** 它不限制 operations 与 subgoals；
  `continue` 出现新角色或子目标时照样重新选。
- conversation_action：execute、status_query、ask_result、clarify、cancel、chat。
  · execute：要执行或继续执行任务。
  · status_query：问进度、做到哪一步。
  · ask_result：问上一轮结果说明什么。
  · clarify：回答上一轮待澄清的问题。
  · cancel：终止任务。
  · chat：与科研任务无关的闲聊或概念问答。
"""

TAIL = """四条硬规则：
1. operations 只能填八个角色名，不要输出 principal，也不要输出不存在的名字。
2. 不要补全用户没说的结构编号、口袋编号、突变体、物种或筛选库。
3. 用户明确禁止某类动作时，operations 里不要出现对应的角色；
   每个角色能做什么、不能做什么，以角色目录里的「边界」为准。
4. 只有不回答就无法开始时，才在 clarification_required 写问题；
   能靠检索或计算自己得到的缺口，写进 missing_information。

怎么选角色：
- 按角色目录的何时选与边界选；不要为凑齐流水线把下游角色一起选上。
- 用户说「继续」「再加一步」也按新要求重新选角色与子目标；`continue` 只表示目标没变，做过的角色可再选。
- 用户给出准备好的受体与配体时，`inputs` 写 prepared_receptor、prepared_ligand_set，不选 prepare。
- 有对接结果时 inputs 写 docking_result；有亲和力结果时写 affinity_scores。
- 已有口袋 handle 只表示不必再补 pocket；还要叠合、比较或重新识别时照常选 pocket 并写子目标。
- 只查结构或定义单个口袋不写 `stage=pocket_analysis`；清点全部候选口袋、交 PocketAtlas 时才写。
- 只问靶点身份用 `target_lookup`；检索活性配体或类似物写 `stage=ligand_analysis`。
- 亲和力训练与预测分开写阶段；训练交模型、预测交预测表。

“缺什么”与“问什么”的区别：
- missing_information 是信息状态：现在还缺哪些输入，例如“结构与口袋尚未指定”。
- clarification_required 是阻塞：不回答就无法开始；能靠自己检索或计算的不要问。
- 典型不要问：用户要“获取某靶点的全部结构 / 所有候选口袋”——编号缺失不是阻塞，任务本身就是去发现。
- 典型要问的情形：只给了一个名词没说想做什么；说“分析这批分子”却没给分子或文件；
  两个目标互斥无法同时满足。
"""


def role_catalog() -> str:
    """八个角色的工作说明、选择时机与边界。由目录生成，不手写第二份。"""
    lines: list[str] = []
    for role in AGENTS:
        title = TITLES[role].split("：", 1)[-1]
        duties = "、".join(DUTIES[role]) or "无"
        when = WHEN[role] or "用户明确要这一类工作时。"
        note = NOTES.get(role) or "无额外边界。"
        if role == "pocket":
            outputs = (
                f"PocketAtlas（仅子目标写 stage={POCKET_ATLAS_STAGE} 时；"
                "其余任务交工具产物与简短报告）"
            )
        elif role == "affinity":
            outputs = (
                "AffinityModel（stage=affinity_training 时）、"
                "AffinityPrediction（stage=affinity_scoring 时）；"
                "两件都做写两条子目标"
            )
        elif role == "research":
            outputs = "ResearchDossier（每次）、LigandDossier（检索配体时）"
        else:
            outputs = "、".join(template_for(role).required_outputs) or "无"
        stages = "、".join(ROLE_STAGES.get(role, ())) or "无"
        lines.append(
            f"- {role}（{title}）：{duties}。\n"
            f"  什么时候选：{when}\n"
            f"  边界：{note}\n"
            f"  交付物：{outputs}；可用阶段：{stages}"
        )
    return "\n".join(lines)


INTENT_PROMPT = HEAD + "\n\n可选子 Agent（operations 只能取这些名字）：\n" + role_catalog() + "\n\n" + TAIL
