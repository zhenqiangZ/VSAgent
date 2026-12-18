# 结合模式推理与构象比较计划

日期：2026-12-16

状态：阶段 0–4 已全部完成。设计约定写在 `docs/design.md` 第十三节，本文件是逐项执行与验收的待办清单。

## 目标与边界

- 以完整结合模式为研究单位：从已知活性配体的实验构象建立参考模式，用候选对接构象与参考构象的比较评价和修订识别模式。
- 区分三层内容：Observation 是结构观察，Binding Model 是完整结合模式，Hypothesis 是待检验的科学判断。一份结合模式报告可以包含大量结构观察，不因此产生大量假设。
- 保留现有多 Agent 架构、证据系统、假设系统与产物登记机制；不新增 Agent，不新增 `binding_mode` 科研对象类别，不增加假设字段。
- 比较工具只给确定性比较证据，不给综合分数，不由程序判定活性或替代关系的能量等效；关系分类与科研解释由 Mechanism Agent 完成。
- 工具说明受 `tools/check_tool_descriptions.py` 约束：每条不超过 900 字符，单个参数说明不超过 160 字符，四段体例固定。角色工具开销受 `tools/check_agents.py` 约束：超过 10,000 token 告警，超过 12,000 token 判失败。基础档受 `tools/check_toolset.py` 约束：orchestrator 8,600、worker 5,300，当前 orchestrator 为 8582 token，余量只有 18 token。
- 测试全程离线；真实靶点与留出实验构象评测做成独立脚本，不进入默认判据。

## 阶段 0：共享约定与计算底座

- [x] 0.1 建立来源与证据类别判定
  - 新增 `vsagent/core/agent/domain/pose_resolver.py`（或同层 `pose_source.py`）中的 `structure_evidence_class(entry, ledger)`，沿 `entry.parents` 与 `ledger.lineage` 查找原始结构。
  - 规则：`load_structure(source=pdb)` 为 `experimental_structure`；`load_structure(source=alphafold)` 为 `prediction`；`load_structure(source=file)` 不自动判为实验结构，只有 `meta` 写明实验来源时才判为实验结构，否则返回 `unknown`；准备后受体继承原始受体类别；血缘中断返回 `unknown`；docking 产物为 `prediction`。
  - 位姿来源词表沿用 `interaction_knowledge` 现有取值：`experimental_structure` 与 `prediction`（`analysis.py:3140`）。
  - 在 `vsagent/core/agent/research/references.py` 或 `mechanism_report.py` 提供同一套判定；修改 `mechanism_report.py:265` 起 `_is_literature / _is_experimental / _is_computed / _ref_category`，实验来源的受体与报告可作为 `experimental` 引用，docking、亲和力与比较产物仍归 `computed`。
  - 同步更新依赖「artifact 一律算 computed」的现有断言。

- [x] 0.2 实现 PoseResolver
  - 定义 `PoseRef`：`source`、`ligand_id`、`molecule`、`pose_index`。定义 `ResolvedPose`：`source_ref`、`evidence_class`、`receptor_handle`、`receptor_text`、`receptor_atoms`、`ligand_id`、`pose_index`、`ligand_atoms`、`ligand_mol`、`ligand_chem_source`、`ligand_atom_map`、`coordinate_frame`、`residue_mapping`、`provenance`、`quality`。
  - 共晶配体来源一：准备后受体按 `meta.ligand_file` 读取唯一配体；`ligand_id` 省略时取唯一配体，给出时与 `meta.ligand_label` 或残基名匹配，不匹配时列出可用配体。
  - 共晶配体来源二：原始受体没有 `ligand_file` 时按选择器从坐标中取 HETATM 配体；选择器支持 `LIG` 与 `LIG:A:123` 两种写法；同名配体有多份且未写链与序号时报错并列出候选。
  - 对接位姿来源：从 docking manifest 的 `results` 取 `id / smiles / pose_pdbqt / pose_pdb`（`docking.py:1024`）。`pose_index` 从 1 开始，与 `pose_geometry` 的模式编号一致；取坐标优先读 `pose_pdbqt` 的第 N 个模型，只有 `pose_pdb` 且 N 大于 1 时报错说明只能看第 1 个模式。
  - 化学来源：对接位姿用 manifest 的 `smiles` 经 RDKit 构造分子，再与位姿原子按拓扑匹配建立映射；`smiles` 为空时 `ligand_mol=None`，质量标 `chemistry_unavailable`。共晶配体从 `ligand.pdb` 读分子，键级或 sanitize 失败时记录限制。
  - 已登记位姿对象：仅当工作区 `pose:` 对象的 `refs` 能解析到受体或对接 handle 且带分子 id 时接受，否则返回缺口说明。
  - 参数冲突：`docking/molecule` 与 `source` 同时出现时报错说明二选一；缺少解析所需字段时逐项说明缺什么。

- [x] 0.3 扩展共享几何与残基映射
  - 把 `vsagent/core/agent/domain/structure.py` 的 `_kabsch` 移到 `align.py`，提供 `kabsch`、`apply_transform`、`transform_atoms`；`superpose` 与 `AlignStructuresTool` 改为调用这一份，删除重复实现，保持 `align_structures` 输出与现有测试不变。
  - 在 `align.py` 新增 `residue_correspondence(fixed_text, moving_text, fixed_chain, moving_chain)`，用 gemmi 或 biopython 的序列比对（函数体内延迟导入）建立残基对应，键包含链、残基号、插入码、残基名，支持链编号变化与插入码。
  - 新增 `pocket_residues_of(entry, ledger)`，从口袋产物的 `meta` 或口袋文件读取 `residues[]` 与 `center`；没有口袋产物时返回空并说明。
  - 新增局部口袋叠合辅助：取共同带 CA 的口袋残基，至少 3 个才做 Kabsch，返回变换、口袋 CA RMSD、配对数量与残基映射；不足 3 个时返回原因，交给比较内核决定是否退回整链叠合。

- [x] 0.4 实现比较计算内核
  - 新增 `vsagent/core/agent/domain/pose_compare.py`，输入两个 `ResolvedPose` 与选项，返回确定性字典，不读写登记表，不生成结论性文字。
  - 可比性判断输出 `comparable`、`mode`、`reasons`、`identity`、`coverage`、`pocket_overlap`、`transform`。同一受体且坐标指纹一致时直接比较；同一蛋白不同实验结构先建残基对应，有口袋残基时做局部口袋叠合，否则用链 CA 叠合；叠合只搬候选配体坐标，参考受体坐标系不动；同源蛋白在口袋对应不足时返回 `limited`；不同口袋、不同蛋白或映射失败返回 `comparable=False` 与原因；不对两个配体做自由叠合来降低 RMSD。
  - 空间重叠：网格体积 Jaccard、Dice、`coverage_ref`、`coverage_cand`。结果写入 `parameters`：默认网格间距 0.5 埃、重原子 vdW 半径表、默认不计氢、包围盒取两侧配体坐标加半径外扩；体素超过 8,000,000 时自动放大间距并记录实际间距。
  - 原子映射：同一分子把 `analysis.py:5401` 起的拓扑匹配与对称等价最小 RMSD 抽成共享函数 `symmetric_in_place_rmsd`，重对接验证与比较共用；相似骨架用 RDKit `rdFMCS.FindMCS`，参数固定为 `ringMatchesRingOnly=True`、`completeRingsOnly=True`、原子按元素、键按键级，匹配原子少于 6 或任一侧覆盖率低于 0.5 时不给整体 RMSD 并写 `no_reliable_mapping`；不同骨架或化学信息缺失时 `available=False` 并写原因。所有 RMSD 都是蛋白坐标系下的原地 RMSD。
  - 相互作用相似度：调用 `interactions.compute`，特征规范化为 `(映射后残基, kind, role)`，氢键的 `role` 从供受体信息提取，取不到时只用 `kind` 并在限制里说明。输出 `jaccard_ifp`、`ref_coverage`、`cand_coverage`、`retained_interactions`、`missing_interactions`、`changed_interactions`、`new_interactions`；同残基不同作用类型归入 `changed_interactions`。某一侧 PLIP 失败时只对两侧都能算的类型求指标，标 `partial` 并写明受影响类型。
  - 药效特征匹配：从 RDKit 化学特征提取供体、受体、疏水中心、芳香中心、正负电荷中心，定义抽到 `pharmacophore.py` 一处共享；按类型分组做一对一匹配，默认距离容差 1.5 埃，用二分图最大匹配，记录匹配对、未匹配点与容差，不做配体再叠合。
  - 质量检查：复用 `pose_clashes` 与 `_clashes` 报告碰撞与最近受体距离，记录对接盒子状态、化学完整性、原子映射完整性；构象应变标 `unavailable` 并说明需要力场计算；缺氢、缺金属、PLIP 失败逐项列入 `limitations`。
  - 占据变化：输出参考独有与候选独有的体积分数、新增与丢失的残基接触、候选新进入的口袋残基；新占据区域按候选独有体素的最近受体残基统计，限制条数并写明取法。
  - 结果带 `schema_version` 与 `algorithm_version` 两个常量，口径变化时推进版本号。

- [x] 0.5 定义产物与渲染约定
  - `pose(profile)` 明细登记为 `pose_profile` 产物，文件为 `profile.json` 与 `params.json`；`compare_poses` 明细登记为 `pose_comparison` 产物，文件为 `comparison.json` 与 `params.json`。
  - 使用 `products.content_dir` 做内容寻址复用；产物 `meta.kind` 写产物类型，`parents` 写两侧来源 handle；`meta` 包含来源 handle、证据类别、可比性、指标版本、质量块。
  - 工具文本只放关键数字、差异摘要、限制与产物 handle；长列表按条数截断并写剩余条数与取法，截断实现复用现有那一份。

- [x] 0.6 阶段验收
  - 新增测试组 `pose-resolver`、`pose-compare`，写入 `tests/test_agent.py` 并登记到 `GROUPS`。
  - 解析用例：准备后受体单配体、原始受体多配体与歧义、对接 `pose_index`、缺失 smiles 的化学信息、PDB 与 AlphaFold 来源判定、血缘中断。
  - 几何用例：同受体直接比较、整体刚体变换恢复、链编号变化残基映射、局部口袋叠合不足退回整链、不同蛋白不可比。
  - 指标用例：自身比较、对称原子交换、原子顺序变化、相似骨架 MCS RMSD 与覆盖率、不同骨架无整体 RMSD、PLIP 失败时的 partial 指标、人工碰撞位姿。
  - 运行 `.venv/bin/python tests/test_agent.py --only pose-resolver`、`--only pose-compare`、`--only align-structures`、`tools/check_style.py`。

## 阶段 1：P0 工具与提示词

- [x] 1.1 增强 `pose` 工具
  - 修改 `vsagent/core/agent/domain/analysis.py:6111` 起 `PoseTool` 及分派实现。
  - 参数模式：`action` 枚举增加 `profile`；增加 `source` 对象参数，字段为 `source / ligand_id / molecule / pose_index`，`additionalProperties` 为 `false`；`required` 改为只要求 `action`，`docking/molecule` 与 `source` 的必填校验放到 `run()`，旧调用保持兼容。
  - `primary_argument` 保持 `docking`，`profile` 结果带 `handle` 后证据引用走产物 handle；只读的 `contacts` 走 `source` 时证据引用回退到工具名。
  - `profile` 计算 `ligand / geometry / contacts / polar / aromatic / hydrophobic / occupancy / features / quality` 九个模块，复用现有相互作用与冲突计算；缺数据时写 `unavailable` 与原因，不写零；明细写 `profile.json` 并登记 `pose_profile`，返回摘要与 handle。
  - 重写工具说明，四段体例、900 字符以内、单参数说明 160 字符以内；说明旧 `docking` 与 `source` 二选一、`profile` 输出模块与 `unavailable` 规则；不出现内部类名与模块名。
  - 不把 `pose_geometry` 或 `align_structures` 加入 mechanism 角色名单。
  - 新增测试组 `pose-profile`：共晶配体 `profile`、对接 `profile`、多配体选择与歧义错误、缺失化学信息、旧动作输出不变、产物复用与截断。

- [x] 1.2 重构 `compare_poses`
  - 修改 `analysis.py:6463` 起 `ComparePosesTool`。
  - 增加 `reference`、`candidate` 来源对象参数，字段与 `pose.source` 相同；增加 `alignment`（`auto / chain / pocket`，默认 `auto`）、`pocket`（可选口袋 handle）、`metrics`（可选数组，取值 `shape / mapping / interaction / pharmacophore / quality`，省略时全部计算）。
  - 保留旧四参数 `docking_a / molecule_a / docking_b / molecule_b` 与 `cutoff / top`；`required` 置空，由 `run()` 校验两套参数二选一，同时出现时报错。
  - 旧四参数路径保持原有文本与 `meta` 键；新路径调用 `PoseResolver` 与 `pose_compare.compare`，写出 `pose_comparison` 产物并返回摘要与 handle。
  - 输出文本包含可比性判断与原因、叠合方式与 RMSD/同一性/覆盖度、空间重叠三项系数、原子映射状态与 RMSD/覆盖率、IFP 指标与四类差异条数及前几条、药效特征匹配数与容差、质量与限制、产物 handle。
  - 描述压缩到 900 字符内，说明新旧两种调用形式、比较的是口袋中的空间关系、不同骨架不给整体 RMSD、结果只是比较证据；参数说明逐条不超过 160 字符。
  - 新增测试组 `compare-poses`：新旧接口、共晶与对接比较、跨结构口袋叠合、不可比场景、指标选择、产物登记与 `meta`。

- [x] 1.3 更新机制与主控提示词
  - 修改 `dist/rules/agents/mechanism.md`：在现有中文规则上重写 Mission 与 Execution 中与结合模式有关的部分，增加 Reference、Comparison、Refinement 三种工作内容及边界。
  - 保留现有协议条款：`grade` 四级、`claim_scope`、编号格式、`evidence_class` 与引用类别匹配、先 `validate_mechanism_report` 后提交、`revision_of`、`add_evidence`、`record_assay`、机制探针定义、计算与实验分开、重复对接频率不构成独立机制证据。
  - 新增整体假设粒度规则：一个完整结合模式对应一条假设，局部相互作用作为模式特征写入报告；新构象优先评价已有假设；只有整体识别模式或检验预测变化时才用 `revision_of` 新建。
  - 修改 `dist/rules/agents/principal.md`：增加参考结合模式继承与派发原则；研究目标涉及结合机制且存在适用实验复合物时优先使用已有参考模式，没有时按需派发 Mechanism 建立；候选对接后涉及机制解释时优先比较候选与参考构象；派发时传靶点、口袋、参考报告、实验结构与对接产物引用；不强制每次对接后派发 Mechanism。
  - 控制新增文字长度，运行 `tools/check_prefix.py`。
  - 更新 `tests/test_agent.py:14375` 附近对 `mechanism.md` 的固定片段断言，保留原有边界句，新增整体假设与参考模式片段断言。

- [x] 1.4 修正假设状态安全与工具说明
  - 修改 `vsagent/core/agent/state/hypothesis.py:73` 工具说明，增加结合模式假设粒度说明，不新增字段。
  - `_close` 要求 `result` 非空；`supported / refuted` 需要引用已登记的 experimental 或 user_data 证据对象或 assay 产物，引用不存在或类别不符时报错并给出可用引用；纯文本说明不能直接结案。
  - `_update` 禁止修改 `test / expected / mode / rivals / discriminator`，这些字段变化必须用 `propose(revision_of=...)` 新建修订假设；`claim / mechanism / evidence` 仍可通过 `update` 修订。
  - 保留 `hypothesis_rules.py` 的 `expected_problem` 校验，在提示词与工具描述里引导没有实验阈值时写相对对照，避免编造数值阈值。
  - 审计 `tests/test_agent.py` 中 `check_hypothesis`、`check_hypothesis_revision`、`check_hypothesis_evidence`、`check_flow_hypothesis`，把不写依据直接 `close`、用 `update` 改 `test / expected` 的步骤改成先登记实验证据再关闭、实质变化走 `revision_of`。

- [x] 1.5 阶段验收
  - 运行 `tests/test_agent.py --only pose-resolver`、`--only pose-compare`、`--only pose-profile`、`--only compare-poses`、`--only rules`、`--only rules-tier`、`--only hypothesis`。
  - 运行 `tools/check_tool_descriptions.py`、`tools/check_agents.py`、`tools/check_toolset.py`，确认 mechanism 角色开销低于 10,000 token，orchestrator 与 worker 在 8,600 / 5,300 以内。
  - 运行 `tools/gen_tools_doc.py` 后跑 `tools/check_tools_doc.py`；运行 `tools/check_style.py`。

## 阶段 2：机制报告 v2 与跨轮继承

- [x] 2.1 扩展机制报告 schema v2
  - 修改 `vsagent/core/agent/domain/mechanism_report.py`：`schema_version` 允许 1 与 2；v1 校验与输出保持原样；v2 在 `TOP_FIELDS` 增加 `reference_binding_mode` 与 `binding_mode_comparison`，两个块都可选，至少一个存在时走 v2 校验。
  - `SubmitMechanismReportTool` 的 schema 枚举改为 `[1, 2]`，描述里说明 v2 的两个可选块。
  - `reference_binding_mode` 字段白名单与限制：`target_ref`、`pocket_ref` 必填并按 `target:` 与 `pocket:` 科研对象校验；`reference_structures` 为带共晶配体的受体 handle 数组；`modes` 1 到 4 项，`mode_id` 用正则（如 `^mode_[A-Za-z0-9_-]{1,24}$`），含 `description`、`reference_poses`（来源对象数组，用 `PoseResolver` 校验可解析）、`recognition_features`（上限 12，含 `feature_id` 正则、`description`、`evidence_refs` 走 `references.check`、`support` 枚举 `conserved / variable / uncertain`）、`modifiable_regions`（条数与长度上限）、`limitations`。
  - `binding_mode_comparison` 字段白名单与限制：`reference_report` 必填，必须是已登记的 `mechanism_report` artifact，读取报告文件并确认 `reference_mode` 存在；`comparison_artifacts` 必填，逐个校验是 `pose_comparison` artifact，并检查候选分子与位姿出现在产物记录中；`hypothesis_refs` 校验格式与存在性；`candidates` 上限 20，含 `molecule`、`pose_index`、`relation` 枚举 `conserved / extended / alternative / unreliable / unresolved`、`retained_features / changed_features / missing_features / new_features`、`interpretation`、`limitations`；`summary` 必填。
  - 错误输出沿用 `ReportProblem` 的「路径 + 错误码」形式。
  - 提交时 `params` 使用报告实际 `schema_version`；产物 `meta` 增加索引字段：参考模式报告写 `report_type="reference_binding_mode"`、`target_ref`、`pocket_ref`、`mode_ids`；比较报告写 `report_type="binding_mode_comparison"`、`reference_report`、`reference_mode`、`candidate_count`。
  - `parents` 取报告 `evidence_refs` 中的登记表 handle、参考报告 handle 与比较产物 handle，建立血缘。
  - `adopt_hypothesis` 读取报告时兼容 v2；没有提案的参考模式报告不产生假设，返回说明；`candidate_evaluation` 的 `_research_dimension` 保持兼容。

- [x] 2.2 增加跨轮查询与继承
  - 在 `vsagent/core/agent/domain/listing.py:560` 的 `RegistryTool` 增加可选参数 `meta`（对象类型，按浅比较过滤，复用 `SessionLedger.find(meta_match=...)`，见 `ledger.py:634`、`:1248`），`_list` 把它传给 `ledger.find`；描述加一句说明可按产物 `meta` 键值筛选。
  - 新增参数前压缩 orchestrator 名单中核心工具的说明文字，至少腾出新增 schema 的 token 数；改完运行 `tools/check_toolset.py` 与 `tools/check_tool_descriptions.py`。
  - 在 `mechanism.md` 与 `principal.md` 写入查询用法：按 `meta={"report_type": "reference_binding_mode", "target_ref": "...", "pocket_ref": "..."}` 列出当前靶点与口袋的参考报告，直接使用其 artifact handle。
  - 跨轮继承范围限定在同一会话的研究线程；不同会话之间没有共享登记表，需要在提示词里说明用已有 handle 引用或重新导入。
  - 新版报告通过 `parents` 关联旧版，旧报告保留，不覆盖旧文件。

- [x] 2.3 阶段验收
  - 新增测试组 `mechanism-report-v2`：v1 报告行为不变；参考模式报告完整通过、缺少字段与非法引用逐项报错并带路径与错误码；比较报告校验参考报告、模式编号、比较产物与候选一致性；报告索引字段写入 `meta`；`registry(meta=...)` 能查出参考报告；`adopt_hypothesis` 对两类报告行为正确；产物复用键包含新增块。
  - 更新 `tests/test_smoke.py` 中依赖 `submit_mechanism_report` 的调用。
  - 运行 `--only mechanism-report-v2`、`--only mechanism-report`、`tools/check_toolset.py`、`tools/gen_tools_doc.py`、`tools/check_tools_doc.py`。

## 阶段 3：interaction_knowledge、批量比较与候选评价

- [x] 3.1 增强 `interaction_knowledge`
  - 修改 `analysis.py:3415` 起 `InteractionKnowledgeTool`；`KNOWLEDGE_SCHEMA_VERSION` 与 `KNOWLEDGE_ALGORITHM_VERSION` 从 2 升到 3，使旧缓存自动失效。
  - 产物 payload 增加逐来源明细：每个对接位姿或共晶配体记录 `handle / kind / molecule 或 ligand_label / evidence_class / interactions[]`，每条相互作用保留链、残基号、插入码、残基名、作用类型、来源集合、最近距离、配体原子；配体官能团在能拿到 SMILES 时由 RDKit 推导，拿不到时标 `unavailable`。
  - 汇总输出保留现有覆盖率行，新增复合物 × 特征矩阵文本与产物字段；分母增加结构覆盖率、配体覆盖率、骨架覆盖率三种口径。配体身份用规范 SMILES 或 InChIKey 去重，骨架用 RDKit Murcko 骨架去重；重复结构、重复配体与重复骨架分别记录，缺化学信息时该口径标 `unavailable`。
  - 跨实验结构汇总前做可比性判断：用阶段 0 的残基对应与口袋叠合判断是否可比，不同实验构象与预测构象仍分组统计，不合并分母；PLIP 未算成的对象在矩阵里标 `unavailable`，不当作「没有该作用」。
  - 矩阵列数多时按复合物分页或截断，写明剩余数量与取法；已有 `top` 控制文本行数。
  - 新增测试组 `interaction-knowledge`：逐复合物矩阵、三种覆盖率、重复配体去重、PLIP 失败标记、跨结构残基映射、旧产物缓存失效与重建。

- [x] 3.2 增加 `compare_poses` 批量接口
  - 增加 `references`（来源对象数组）与 `candidates`（对象：`source` 为对接产物 handle，`molecules` 为分子 id 数组；也接受单个来源对象数组），与单对接口二选一；批量时 `reference / candidate` 不能再给。
  - 上限与预算：默认最多 12 个参考与 24 个候选组合，超出时拒绝并说明如何分批；文本只输出按候选汇总的表格（可比性、shape Jaccard、RMSD 与覆盖率、IFP、质量问题），完整矩阵写 `pose_comparison_batch` 产物并返回 handle；单个候选的指标失败记入产物，不中断其他候选，输入参数错误则整批失败。
  - 参考侧只算一次（化学结构、特征点、网格体积、受体接触），候选侧逐对计算，避免重复解析受体。
  - 新增测试组 `compare-poses-batch`：多参考多候选、上限拒绝、单候选失败隔离、产物矩阵与文本截断、参考侧复用结果与单对接口一致。

- [x] 3.3 接入 CandidateAssessment
  - 修改 `vsagent/core/agent/domain/candidate_evaluation.py`：在 `DIMENSIONS` 增加 `binding_mode` 维度；`SOURCE_KEYS` 增加 `binding_mode` 来源，指向 `pose_comparison` 或 `pose_comparison_batch` 产物 handle。
  - `_auto_dimensions` 增加 `_binding_mode_dimension`：读取比较产物，按候选查找记录，输出 `available / usable / status / summary / evidence / data`；`data` 放可比性、`relation`、四类特征差异条数与产物 handle；没有比较产物时返回不可用，不合成分数。
  - `_normalize_dimensions` 与工具 schema 的 `dimension` 枚举随 `DIMENSIONS` 自动更新；读取旧候选评价产物时缺少 `binding_mode` 按不可用补齐。
  - `_render` 增加该维度一行；不改变 `DECISIONS` 与 `PURPOSES` 枚举，不引入综合排名分数。
  - 修改 `dist/rules/agents/analysis.md`：结合模式证据用于区分候选科研用途，不转成加权综合分数；修改 `mechanism.md`：比较报告候选关系写入 `binding_mode_comparison`，由候选评价引用。
  - 新增测试组 `candidate-evaluation`：自动维度覆盖、无产物不可用、旧产物兼容、渲染输出、非法来源报错。

- [x] 3.4 阶段验收
  - 运行 `--only interaction-knowledge`、`--only compare-poses-batch`、`--only candidate-evaluation`、`--only mechanism-report-v2`。
  - 运行 `tools/check_tool_descriptions.py`、`tools/check_agents.py`、`tools/check_toolset.py`，确认机制角色开销仍低于 10,000 token。
  - 重新生成 `docs/tools.md` 并跑 `tools/check_tools_doc.py`。

## 阶段 4：P2 项与科研验证

- [x] 4.1 扩展 `build_pharmacophore`
  - 修改 `vsagent/core/agent/domain/pharmacophore.py`：增加可选参数 `poses`（来源对象数组），与 `actives` 二选一；从 `PoseResolver` 取实验构象，按阶段 0 的叠合把多个受体的配体搬到第一份受体的坐标系。
  - `actives` 路径保持至少 5 个分子的拒绝规则；`poses` 路径允许 2 个以上并标 `sample_warning` 与质量警告，写明样本量限制；少于 2 个拒绝。
  - 特征定义与阶段 0 的 `pharmacophore_matches` 共用 `feature_points`；输出记录叠合方式、变换来源、使用的构象与缺失项。
  - 新增测试组 `build-pharmacophore`：共晶构象集合、不同受体叠合、少于 5 个时的样本警告、少于 2 个拒绝、特征与 `compare_poses` 一致。

- [x] 4.2 增加叠合可视化
  - 在现有 viewer 页面机制上增加参考与候选叠合页：参考构象与候选构象按不同颜色显示，标出关键相互作用与药效特征匹配线；数据来自 `pose_comparison` 产物与两侧 `ResolvedPose`。
  - 涉及 `vsagent/core/agent/domain/export.py` 的运行目录元数据、`record_view_page` 的页面记录与网页端结构渲染；不改现有 `open_viewer` 单结构页面行为。
  - 运行 `tools/check_web_api.py`；网页界面改动按需运行 `NODE_PATH=viz/node_modules node tools/check_web_ui.js`。

- [x] 4.3 建立真实任务评测
  - 离线回归留在 `tests/test_agent.py`，新增组登记到 `GROUPS`；真实靶点评测（PTP1B、EGFR、BRD4）与留出实验复合物评测写成独立脚本，不加入 `tools/check_all.py`。
  - 评测脚本输出参考模式与候选比较记录、留出构象的预测构象与真实实验构象的比较指标、Agent 判断与真实构象关系的一致性统计；结果写入 `.probe/` 或 `docs/` 下的评测记录，不写成自动通过判据。
  - 留出实验复合物流程：用部分实验复合物建立参考模式；隐藏剩余复合物的实验构象；对留出配体对接并分析预测构象；比较 Agent 判断与真实留出构象。

- [x] 4.4 文档与最终验收
  - 更新 `docs/design.md` 第十三节与 `docs/tools.md`（由 `tools/gen_tools_doc.py` 生成）；提示词改动同步 `dist/rules/` 并跑 `tests/test_agent.py --only rules`。
  - 运行 `.venv/bin/python tests/test_agent.py`、`.venv/bin/python tests/test_compute.py`、`GIT_CONFIG_GLOBAL=.probe/gitconfig .venv/bin/python tests/test_smoke.py`（本机完整界面测试此前停在密钥文件权限 `0o777` 的既有环境限制，相关界面组用 `--only` 核对）。
  - 运行 `.venv/bin/python tools/check_all.py`、`tools/check_tools_doc.py`、`tools/check_tool_descriptions.py`、`tools/check_agents.py`、`tools/check_toolset.py`、`tools/check_prefix.py`、`tools/check_style.py`。
  - 提交前运行 `python tools/check_repo.py --staged`，按文件名暂存，提交信息使用「范围：一句话」的中文格式。

## 跨阶段约束

- 领域层重依赖保持延迟导入：RDKit、gemmi、biopython、scipy 都不在模块顶层 import，`tests/test_agent.py` 的 AST 检查保持通过。
- 新增产物类型与报告字段都要有数量上限、文本截断与剩余条数说明。
- 每次改动工具 schema 后立即运行 `tools/check_tool_descriptions.py`、`tools/check_agents.py`、`tools/check_toolset.py`；每次改动工具或角色配置后重新生成 `docs/tools.md`。
- 新增测试组必须登记到 `tests/test_agent.py` 末尾 `GROUPS`。
- 旧接口保持兼容：`pose(docking=...)`、`compare_poses(docking_a=...)`、`interaction_knowledge(docking/cocrystal=...)`、机制报告 v1 与旧候选评价产物在对应阶段完成前不得失效。
