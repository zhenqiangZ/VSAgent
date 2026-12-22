"""领域工具：认识「靶点」「配体」「受体」的那些工具。

内核那批工具（bash / read / write / patch / grep）不认识任何业务概念，
这组认识。分界线按**它需要知道什么**划，不按它做什么：

- 需要知道「UniProt 编号长什么样」「口袋残基怎么算」「配体效率怎么定义」的 → 这里
- 只需要知道「有个文件、有段文字」的 → 内核那批
## 九条纪律

这些不是风格喜好，是踩过的坑。新加领域工具时逐条对一遍：

1. **收 handle，不收路径。** 模型编不出 `ligandset#3`，却编得出 `D:/data/lib.csv`——
   后者可能不存在、可能是上一次那个文件、可能是它在上一轮编的。只有确实需要人给出
   文件的少数动作才收路径，这类动作在自己的描述第一段写明「收路径」，其余一律收
   登记表里的 handle 或语料的引用号。**别在这里列名单**：列过两次，两次都漂了
   （`record_assay` 破了例之后没人回头改），要确认就以工具 schema 为准。
2. **纯查询不声明 `context_argument`。** 查完不留东西的工具挂了登记表，会让模型以为
   它留下了什么，然后在后面的步骤里引用一个不存在的 handle。
3. **失败返回结果，不抛异常。** `ToolResult(failed=True, output=原因)`：错误文本要能
   回灌给模型自纠，抛出去就只剩一条调用链。
4. **只重试瞬时故障。** 用 `RetryableToolError` 标出网络抖动这一类；参数写错、
   依赖没装重试多少次都一样。
5. **返回值要么有预算，要么就别返回。** 长清单按条数截断，并在末尾写明「还有多少条没显示、
   怎么取到」。截断了不说，模型会以为自己看到了全部。
6. **描述的第一段就是工具清单里那一行。** 打分方向、成本量级这类关键语义必须写在
   第一段，后面的 Args 只有参数提示时才展开。
7. **要算数就用代码算。** RMSD、Tanimoto、接触距离、配体效率这类绝不交给模型心算——
   它算不对，而且算错时看上去很像对的。
8. **可选依赖不许在顶层 import。** RDKit / Meeko 这类在函数体里延迟导入，
   缺依赖时返回一条带安装指令的错误，而不是让整个程序起不来。
9. **方法按需升级。** 2D 能分辨的事不要上 3D：先看骨架与性质，再上形状与药效团，
   最后才对接、打分、微调。每升一级，调用前要能说出「简单方法为什么不够」——
   说不出来就是还没到那一步。升级不是更严谨，只是更贵；而贵的结论一样会错。

## 模块

| 模块 | 内容 |
|---|---|
| `http.py` | 全仓唯一的网络出口，测试整体替换的就是它 |
| `uniprot.py` | 靶点检索与取详情（`target_lookup`，1 个） |
| `pdbtext.py` | PDB 纯文本编辑层（零第三方依赖，不登记工具） |
| `preprocess.py` | 结构清洗与杂原子组几何筛查（不登记工具） |
| `structure.py` | `load_structure`（source=pdb / alphafold / file 一个入口）、结构评估、按 CA 叠合（3 个工具） |
| `chembl.py` | `chembl` 一个入口：action=actives 取已知活性、action=analogs 找类似物（1 个工具；分子画像的库函数在这里，入口在 `pubchem.py`） |
| `pubchem.py` | `pubchem` 一个入口：action=identity 化合物身份、action=similar 全库相似检索（1 个工具） |
| `opentargets.py` | 靶点档案（`target_profile`，1 个）：可成药性、化学探针、安全性、疾病关联与疾病 → 候选靶点 |
| `chemistry.py` | 可选化学依赖的守门人（不登记工具） |
| `export.py` | 从坐标算口袋的纯几何（第 1 步）+ `write_run` / `open_viewer` 两个工具（第 4 步） |
| `complexes.py` | P0 主来源：搜该蛋白所有复合物 → 排序 → 下载坐标（不登记工具） |
| `docking.py` | AutoDock Vina 对接（1 个工具） |
| `jobs.py` | 后台对接与配体准备的作业记录、取消与续跑（`job`，1 个） |
| `products.py` | 内容寻址产物目录、`params.json` 提交标记、原子写盘（不登记工具） |
| `pockets.py` | 三层口袋来源的装配点 + `detect_pockets` / `define_pocket` 两个工具（第 2 步） |
| `pocket_intel.py` | 靶点口袋情报：模型先验与口袋表、`pocket_intel` 产物（1 个工具） |
| `pocketcmp.py` | `compare_pockets` 一个入口：mode=anti 同家族两个受体逐残基比差异、mode=similar 按口袋窗口的局部序列相似性找可借配体的邻近受体（1 个工具） |
| `survey.py` | 全部实验结构的全景 `survey_structures`：按配体分组、每组套数与最佳分辨率，产物进页面。**常驻** |
| `analysis.py` | 候选表合成（平均秩、分档与并列组）、候选用途标注、Pareto 非支配筛选、`pose` 一个入口（action=contacts / alternatives / coverage / hydrophobic）、效率体检（LE/LELP/LLE）、重对接验证、两个位姿逐原子比较、整批相互作用汇总（`interaction_knowledge`）、两份计算结果的来源关系与名次比较（`compare_computations`）；9 个工具 |
| `computation_quality.py` | 计算结果的质量分层、协议签名与来源字段（不登记工具，对接、亲和力与相互作用共用） |
| `screening.py` | 把显式给出的筛选策略登记成 artifact（`record_screening_plan`，常驻，由 `coretools` 装配） |
| `research_decision.py` | 把研究方向调整与终止登记成 artifact（`record_research_decision`，常驻，由 `coretools` 装配；不改假设状态） |
| `interactions.py` | 位姿的相互作用：接触 / 几何氢键 / 冲突 + PLIP 指纹，整理成 Mol* 能画的三维端点（不登记工具，`pose(action=contacts)` 与 `write_run` 共用） |
| `screen.py` | 不看靶点的通道：`screen` 一个入口，action=rank 用 2D 指纹或 3D 形状排序，action=pick 按位姿去重与骨架配额挑一批交给实验（1 个工具） |
| `admet.py` | 类药性规则层：ESOL / Veber / BBB / CYP 警示（1 个工具） |
| `sar.py` | 构效关系：`sar` 一个入口（action=groups / mcs / pairs / enumerate）、实验回填（2 个工具） |
| `pharmacophore.py` | 共识药效团：从活性里提炼特征点、按距离指纹筛库，构建与筛库收在 `build_pharmacophore` 一件里（1 个工具） |
| `align.py` | 先验清单的取证与叠合：核序列、按 CA 求变换（不登记工具，`align_structures` 与口袋借用共用） |
| `rsearch.py` | 搜索工具（一）：RCSB 文本/属性搜 + GraphQL 批量取配体（1 个工具） |
| `literature.py` | 搜索工具（二）：`literature` 一个入口，action=search 检索 PubMed / Europe PMC，action=read 读开放全文 |
| `websearch.py` | 搜索工具（三）：`web` 一个入口，action=search 联网搜索、action=fetch 抓单页（结果进本地语料） |
| `corpus.py` | 本地语料：`corpus` 一个入口，action=import 入库、search 检索、read 按页读原文（免费离线；检索是三路 RRF） |
| `finetune.py` | 用已测活性微调 VCrossFormer（1 个工具） |
| `affinity.py` | 用微调后的权重给位姿打 pK（1 个工具；分数方向与 dock 相反，两者不可比较） |
| `fit_train.py` | 训练脚本本体（不登记工具，交给 DTA 环境跑） |
| `receptor.py` | 准备受体（1 个工具） |
| `ligand.py` | 导入 / PDB 目录接入 / 准备 / 筛库 / 参考集 / 叠合（6 个工具） |
| `listing.py` | 浏览登记表与切换当前受体（`registry` / `switch_receptor`，2 个） |
| `artifacts.py` | 产物生命周期：失效、替代、归档、恢复（4 个） |
| `research.py` | 科研工作区与证据：`workspace`、`add_evidence`、`review_hypothesis`（3 个） |
| `dossier.py` | 结构化调研档案：`submit_dossier` 校验对象与证据，写 `research_dossier` 产物（1 个） |
| `mechanism_report.py` | 机制报告：`submit_mechanism_report` 组织观察、竞争解释、提案与验证计划，写 `mechanism_report` 产物（1 个） |
| `candidate_evaluation.py` | 候选决策报告：`submit_candidate_evaluation` 读取候选表与可选产物，记录各维度评价、建议动作与来源关系，写 `candidate_evaluation` 产物（1 个） |
| `reporting.py` | 自由报告：`save_report` 保存 Markdown 原文，`read_report` 分页读取，`search_reports` 按关键词搜索（3 个） |
| `all_tools.py` | 把上面各模块的工具合成一份，供应用一次装完 |

调试入口在**仓库根目录**的 `debug_tools.py`（不在包内，也不登记工具）：它被各模块
文件末尾的 `if __name__ == "__main__"` 块导入，也可以直接从根目录跑。
"""

from __future__ import annotations

__all__ = [
    "admet",
    "affinity",
    "align",
    "analysis",
    "artifacts",
    "candidate_evaluation",
    "chembl",
    "chemistry",
    "complexes",
    "computation_quality",
    "corpus",
    "docking",
    "dossier",
    "export",
    "finetune",
    "http",
    "interactions",
    "jobs",
    "ligand",
    "listing",
    "literature",
    "mechanism_report",
    "opentargets",
    "pdbtext",
    "pharmacophore",
    "pocket_intel",
    "pocketcmp",
    "pockets",
    "preprocess",
    "products",
    "pubchem",
    "receptor",
    "reporting",
    "rsearch",
    "sar",
    "screen",
    "script_artifact",
    "structure",
    "survey",
    "uniprot",
    "websearch",
]
