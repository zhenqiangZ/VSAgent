# VSAgent 任务书 CB-07-01

执行人 CodeBuddy。工作目录 /data2/work/zzq/project/VSAgent。由你负责实际阅读、修改、测试、复核、修复和出具回执。按顺序完成 6R、7A、7B、7C，上一段出现新增回归先修复。仅需外部授权或无法安全判断用户改动时暂停并说明具体问题。

## 交接与范围

先阅读 AGENTS.md、CODEBUDDY.md、docs/autonomy/VSAgent-04-07-tasks.md 的第 6、7 阶段及本文件。当前工作树有用户和前期 Agent 未提交修改。先保存本次差异清单到独立 .probe 子目录，保留所有既有变更。按文件核对差异来源，禁止回滚、提交、推送、修改用户配置或全局 Git 设置。只用文件编辑工具改代码，临时数据写 .probe。遵守项目离线测试规范。不得读取真实用户会话、密钥或历史运行数据，不调用外网、付费模型和真实科研计算服务。

## 6R　评测交接与代码复核

1. 核对 CB-06-02 已修改的 tools/eval_autonomy.py、tests/test_eval_autonomy.py 和 docs/autonomy/VSAgent-06-eval.json。先读现有结果，保留修改前的副本。用 .venv/bin/python 复跑专项测试和评测，使用 --output 输出到本次独立目录。
2. 验证 3 个任务 × 4 种模式恰好 12 个唯一组合。同一任务输入版本、初始工作区和授权一致。列出可见工具不同的组，区分刻意请求不可用工具的负例和真实失败。legacy 仅表示当前版本的旧强制路由模式。无用量记录填缺失，不得填零。不得用离线脚本结果推断科研效果。
3. 核对委派完成必须符合任务身份、子会话终态、非空交付及验收结果。真实失败、取消、空答、无关子会话不得登记为成功。打印反例名称及结果。检查 tools/check_web_api.py 只使用隔离夹具，源数据空输出可逐字段比对，遗漏字段或篡改输出必须失败。
4. 运行 tools/check_prefix.py 和 tools/check_toolset.py 保存修改前读数，记录真实模型请求中规则、工具、角色与历史各部分的测量口径。参考历史主控完整前缀估算 8042 Token，以本次同环境测量为准。代码检查通过后再改提示词。已知 computation-comparison 对旧原句的要求由 7B 处理。

## 7A　先精简主控、调研与机制规则

| 文件 | 修改要求 | 禁止改变 |
|---|---|---|
| dist/rules/agents/principal.md | 允许直接回答、按需规划和委派、按证据更新研究方向、自主结束或说明信息不足。移除每轮首步路由、固定状态阅读顺序、默认档案及统一报告章节 | 用户明确要求、真实输入依赖、预算、授权和失败披露 |
| dist/rules/agents/research.md | 简单问题可直接回答，按需使用已有来源、检索或保存报告。ResearchDossier 仅在明确交付或机器依赖时使用 | 来源可查、身份歧义、证据性质、确需交付的结构化数据 |
| dist/rules/agents/mechanism.md | 允许自由叙述，方法和报告结构按问题决定。取消普通任务必须手写编号、固定假设数量、预校验及字段修复循环 | 观察与推断区分、反证、局限、来源原文、正式采纳授权及版本核对 |
| vsagent/core/agent/planning/intent_prompt.py | 清理“每次交 ResearchDossier”等动态文案，准确说明普通模式可选规划和 enforce 旧模式 | 不改路由模式本身、工具输入 Schema 和实际权限 |
| vsagent/core/agent/roles/prompt.py | 检查 stable_prefix 和角色、阶段拼接，移除重复注入。无实际冲突则保持原文件 | 不加载无关角色，不删除全局真实性与授权要求 |

对照真实工具清单核对每个角色可用能力。主控仅有受控报告读取能力时，不引导其直接调用无权使用的报告保存工具。仅在相关结构化接口按需使用时提供格式说明。

## 7B　其余角色、阶段与兼容性

1. 逐个检查 dist/rules/agents/ 下 analysis、pocket、prepare、docking、affinity、visualization 六份规则和 dist/rules/stages/。重点核对 evaluation.md。移除与代码不一致的默认必交项、固定次序和重复说明，保留真实计算前置条件、数据兼容、原始数据保护、科学证据、计算局限与可视化真实性。不要强行为所有文件制造差异。
2. 审阅 dist/rules/global/ 下 scientific_integrity.md、evidence_policy.md、permission_policy.md。说明质量告警可带限制交付，失败证据不能支持依赖它的结论。保留区分实验、预测、文献和推断，保留禁止伪造引用与结果的要求。禁止为了通过旧断言增加无关固定口号。
3. 检查 tests/test_agent.py 的 check_computation_comparison、check_rules、check_rules_tier、check_rules_split、check_prompt。对失效的措辞断言逐条列出旧意图、对应新行为和替代测试。保留实际语义与反例，禁止简单删除失败测试、修改预算阈值、关闭校验或切换默认配置规避检查。
4. 新增独立离线测试检查真实装配后的请求。普通调研允许文字回答；明确要求结构化文件时缺失必须被识别；一般机制解释不要求预校验；旧任务恢复保留交付；普通首轮可回答；强制路由模式仍生效；子会话不得扩大授权；无效来源和越权采纳仍被拒绝。检查提示词与真实工具清单一致。

## 7C　串行验收与交付

统一使用仓库 .venv/bin/python。确认测试使用隔离目录，不并行启动共享 .probe、会话和本地测试服务的脚本。项目 Git 所有权提示仅限当前进程指定该仓库的 safe.directory。不得修改全局 Git 配置。

1. 运行 tests/test_agent.py --list 确认组名，依次使用 --only 检查 rules、rules-tier、rules-split、prompt、route-intent、computation-comparison、structured-acceptance、permission-in-loop、scheduler。每次记下实际匹配组、断言数和退出码。
2. 逐个运行 tests/test_research_reporting.py、test_reporting_tools.py、test_phase3_acceptance.py、test_route_optional.py、test_vsa4b.py、test_vsa5a.py、test_vsa5b.py、test_eval_autonomy.py 及本阶段新增专项。
3. 执行 tools/check_all.py --list 和 tools/check_all.py。若首项失败，依据列表用 --only 逐项补跑，确保覆盖内核、计算、界面、角色、工具预算、说明、文档、前缀、Web API、样式和仓库检查。修复本阶段造成的问题后重跑受影响项目及全量。测试失败不能报告为通过。
4. 用相同配置重测前缀、分角色规则体量、工具开销与模型请求，区分估算和实测。对照 6R 重跑评测并解释行为差异。禁止通过调低上下文上限截断规则来达成精简目标。
5. 执行 git diff --check，复核新增文件和已有文件的变化。将结果写到 docs/autonomy/VSAgent-07-review.md，记录文件与函数、逐项结果、原有失败和新增问题、修改前后数字、保留的安全约束、尚未覆盖场景。只记录脱敏统计，保留历史评测文件。

回执包含 6R、7A、7B、7C 各自状态、报告路径、测试失败原因与是否修复、剩余风险。完成后暂停，不自动提交。结尾写 CB-07-01 已完成或 CB-07-01 受阻。
