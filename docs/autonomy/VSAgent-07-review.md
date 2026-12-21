# VSAgent CB-07-01 验收记录

工作目录：/data2/work/zzq/project/VSAgent
基线：提交 0f54683（工作树原有未提交改动完整保留）
执行顺序：6R → 7A → 7B → 7C
独立隔离目录：.probe/cb07-01/
修改前快照：status-before.txt、diffstat-before.txt、diff-before.patch、VSAgent-06-eval.before.json
未执行提交、推送、全局 Git 配置修改、真实模型调用、外部网络访问、真实用户会话或凭据读取。

## 6R 评测交接与代码复核

复核文件：
- tools/eval_autonomy.py
- tests/test_eval_autonomy.py
- docs/autonomy/VSAgent-06-eval.json
- tools/check_web_api.py

复跑结果：
- .venv/bin/python tests/test_eval_autonomy.py：退出码 0；6R 时 22 项，6R 补充 WebAPI 字段负例后共 27 项。
- .venv/bin/python tools/eval_autonomy.py --output .probe/cb07-01/eval-6r.json：退出码 0，3 个任务 × 4 个模式共 12 条记录，组合唯一。
- 同一任务四种模式的 input_version 一致：direct_explain=938c949c9e450500，explicit_report=e2c1ea2393e89845，delegation_task=941dc6aa4358ee62；初始工作区哈希、授权字段、资源上限（billed_calls=10、molecules=5、task_runs=4）一致。
- 模式下配置的工具不同：legacy 为 read/route_intent/save_report/dispatch_campaign；free_report 为 read/save_report；optional_plan 为 read/route_intent/save_report；dynamic_collab 为 read/route_intent/save_report/dispatch_campaign。legacy 在结果中标注为当前代码 enforce 旧强制路由复现（baseline_kind=current_code_enforce_reproduction，historical_baseline=false，legacy_is_original_version=false），不表示历史原始版本。
- 刻意负例与真实失败分开：free_report 中调用 route_intent、free_report/optional_plan 中调用 dispatch_campaign 归类为 expected_negative_unavailable_tool；legacy 中首轮直接调用 dispatch_campaign 归类为 expected_negative_route_enforced；12 条记录 real_failures 均为空。原始 failure_categories 保留。
- Token 用量按服务端返回的 tokens 字段实测；无子会话时 child_tokens=null、total_tokens=null 并列入 missing_fields；dynamic_collab 委派成功记录 root_tokens=10、child_tokens=5、total_tokens=15；服务端明确返回 0 时才记 0。
- 委派交付反例名称及结果：取消子会话=未成功、失败子会话=未成功、空答子会话=未成功、无回答子会话=未成功、报告状态非完成=未成功、缺角色=未成功、不相关子会话不能补成成功、派发调用失败=未成功、派发返回空文本=未成功；完成任务且有验收报告=成功。全部在离线测试中通过。
- 评测结果只用于离线行为与兼容性核对，不用于推断科研质量；claim_support_rate 与 scientific_quality 保持缺失标记。

WebAPI 判据复核：
- prepare_state_copy 生成 .probe/web-state/state.toml 合成夹具，不再读取 default_state_path 或真实会话、凭据、运行记录。
- 抽取 compare_tool_parts，逐条比较 toolName、toolInput、toolOutput 与源字段；源字段空输出合法通过；初始夹具显式包含空输出工具单元。
- 负例测试覆盖：源字段空输出通过、篡改输出失败、遗漏输出字段失败、遗漏输入字段失败、篡改工具名失败。
- .venv/bin/python tools/check_web_api.py：退出码 0，157 条通过。

6R 修改前测量（保存于 prefix-before.txt、toolset-before.txt）：
- 整段前缀 8042 token；固定段 549 token；项目规则 4749 token / 162 行（不注入）。
- 角色规则体量：principal 6177、research 1620、pocket 1232、prepare 1606、docking 1447、affinity 948、analysis 2980、mechanism 3609、visualization 526。
- 分级规则合计 24953 token；每一步最多 8527 token。
- 工具预算：orchestrator 20 个 8588/8600 token；worker 14 个 5058/5300 token；worker_ro 4 个 1674/5300 token；full 79 个 43856 token。
- 估值口径：check_prefix.py 与 check_toolset.py 使用 estimate_tokens 按字符类别估算 token，不是真实模型分词计数。

## 7A 精简主控、调研与机制规则

修改文件与行为：
- dist/rules/agents/principal.md
  - 允许直接回答，按需规划和委派，按证据更新研究方向，可自主结束或说明信息不足。
  - 移除每轮首步 route_intent 要求、固定状态阅读顺序章节、默认档案与统一报告章节。
  - 主控仅提及受控报告读取能力，不引导调用无权使用的 save_report。
  - 保留用户明确要求、输入依赖、筛选策略、预算与授权、失败披露、部分完成披露和正式研究状态限制。
- dist/rules/agents/research.md
  - 简单问题可直接回答，按需使用已有来源、检索或 save_report。
  - ResearchDossier 仅在明确交付或机器依赖时使用；LigandDossier 按需交付。
  - 保留身份歧义、来源可查、证据性质、本地优先检索与结构化数据校验要求。
- dist/rules/agents/mechanism.md
  - 允许自由叙述，方法与报告结构按问题决定。
  - 移除普通任务必须手写固定编号、固定假设数量、提交前固定预校验和字段修复循环的要求。
  - 保留观察与推断区分、反证、局限、来源原文、grade 证据边界、正式采纳授权、版本与来源核对。
- vsagent/core/agent/planning/intent_prompt.py
  - 更新模块说明与研究交付物描述；准确区分普通模式可选规划和 enforce 旧模式首轮提交意图。
  - 未改路由模式、工具输入 Schema 与实际权限。
  - 压缩文案至 5000 字符，满足 check_agents 的字符上限。
- vsagent/core/agent/roles/prompt.py
  - 检查 stable_prefix、global_rules、agent_rules、stage_rules 拼接，无重复注入。
  - 修正 _identity 中 principal 的 role_text 为空元组导致前缀残留 "()" 的问题，改为空串。
  - 未删减全局真实性、权限与授权要求，不加载无关角色。

7A 验证命令（均退出码 0）：
- tests/test_agent.py --only rules（匹配 rules、rules-tier、rules-split）：57 项
- tests/test_agent.py --only rules-tier：41 项
- tests/test_agent.py --only rules-split：5 项
- tests/test_agent.py --only prompt：54 项
- tools/check_prefix.py：通过
- tests/test_vsa7_prompt.py：53 项

## 7B 其余角色、阶段与兼容性

审阅结果：
- 逐个检查 analysis、pocket、prepare、docking、affinity、visualization 六份规则与全部阶段规则；内容与当前工具、模板和计算前置条件一致，未强行制造差异，保持原文件。
- dist/rules/stages/evaluation.md：移除默认“十项报告”固定结构与固定章节要求，改为按用户问题和当前问题组织；保留完整筛选可选覆盖项、三层质量核对、证据对象追溯、来源不明标注、冲突与覆盖率。
- dist/rules/global/scientific_integrity.md：明确“质量告警不阻断交付：warn 可带局限交付并写清适用范围；失败证据不能支持依赖它的结论，fail 排除依赖该失败项的结论”；保留实验/预测/文献/推断区分、禁止伪造引用与结果、示例数值不得进入实测结果等要求。
- dist/rules/global/evidence_policy.md、permission_policy.md：已符合要求，保持原文件。
- tests/test_agent.py 的 check_computation_comparison：
  - 旧断言“### 5.6 Method selection and result credibility”“| 接受 |”“| 保留不确定性 |”意图是固定章节号与固定决策表；新行为按问题选择方法、凭证据决定交付和停止；替代检查改为新规则中的质量告警与保留不确定性语义，计算比较的实际质量阻断、warn 不阻断与来源关系仍由本组前面行为用例覆盖。
  - global/scientific_integrity.md 保留“质量告警不阻断交付”的语义检查；stages/evaluation.md 保留“三层质量”“来源不明”检查。
  - 未删除测试、未修改预算阈值、未关闭校验或切换默认配置。
- 新增 tests/test_vsa7_prompt.py，真实装配 AgentLoop 与隔离 FakeModelServer，覆盖：
  - 普通调研允许文字回答且首轮工具属于获准清单。
  - 普通机制解释不要求预校验，正常结束。
  - 明确要求 ResearchDossier 文件但未登记时，交付闸门报 missing_handle。
  - 旧版任务规格恢复后保留显式交付要求并继续识别缺失。
  - 普通首轮可回答且不创建任务规格；enforce 旧模式首轮仅暴露 route_intent 并生成任务规格。
  - 子会话角色清单外 bash 调用失败且未执行。
  - 无效来源引用被拒绝且不登记报告；无授权正式采纳被拒绝且不写假设与采纳记录。
  - 每个角色规则进入稳定前缀，规则中提到的工具均在真实工具清单内，主控规则不含 save_report。
- 验证结果（均退出码 0）：route-intent 20 项、computation-comparison 64 项、structured-acceptance 35 项、permission-in-loop 24 项、scheduler 60 项。

## 7C 串行验收与交付

测试组与专项命令（均串行执行，均退出码 0）：
- tests/test_agent.py --list：210 个组，列出确认。
- tests/test_agent.py --only rules：匹配 rules、rules-tier、rules-split，57 项。
- tests/test_agent.py --only rules-tier：41 项。
- tests/test_agent.py --only rules-split：5 项。
- tests/test_agent.py --only prompt：54 项。
- tests/test_agent.py --only route-intent：20 项。
- tests/test_agent.py --only computation-comparison：64 项。
- tests/test_agent.py --only structured-acceptance：35 项。
- tests/test_agent.py --only permission-in-loop：24 项。
- tests/test_agent.py --only scheduler：60 项。
- tests/test_research_reporting.py：84 项。
- tests/test_reporting_tools.py：275 项。
- tests/test_phase3_acceptance.py：11/11。
- tests/test_route_optional.py：60 项。
- tests/test_vsa4b.py：84 项。
- tests/test_vsa5a.py：145 项。
- tests/test_vsa5b.py：59 项。
- tests/test_eval_autonomy.py：27 项。
- tests/test_vsa7_prompt.py：53 项。

全量判据：
- tools/check_all.py --list：退出码 0，列出 11 条判据。
- 修复阶段内问题后的最终全量 tools/check_all.py：退出码 0，11 条判据全部通过。
  - agent 6554 项、compute 39 项、smoke 7516 项、agents、toolset、descriptions、toolsdoc 1 项、prefix、webapi、style、repo 均通过。
- 阶段内失败与处理：
  - 初次全量在 agents 判据失败：意图提示词 5098 字符超过 5000；压缩 intent_prompt.py 至 5000 字符后通过。
  - 最终版之前若干次全量运行中出现已有界面/作业组偶发失败（scroll-anchor、jobs），单独复跑通过；最终全量运行全部通过。未为本阶段无关偶发问题修改断言或关闭校验。
  - 6R 已知 computation-comparison 旧原句检查已随 7B 规则与断言更新解决并通过。

修改前后测量对照（均由仓库原生检查脚本估算，非模型分词实测）：
- 整段前缀：8042 → 3962 token（-4080，减少 50.7%）。
- 固定段：549 → 549 token（未变；预算 1900）。
- 项目规则：4749 token / 162 行（仍不注入）。
- 角色规则体量：principal 6177 → 2063；research 1620 → 1618；mechanism 3609 → 3202；其余六份未修改（pocket 1232、prepare 1606、docking 1447、affinity 948、analysis 2980、visualization 526）。
- 分级规则合计：24953 → 20510 token；每一步最多：8527 → 5632 token。
- 工具预算：orchestrator 20 个 8588/8600（未变）；worker 14 个 5058/5300（未变）；worker_ro 4 个 1674/5300（未变）；full 79 个 43856 → 43865 token（estimate_tokens，随意图提示文案变化）。
- 实际请求体测量（.probe/cb07-01/measure_request.py，仅修改后实测；修改前只有估算读数）：FakeModelServer 第一轮请求体 26289 字符；system/稳定前缀 4568 字符，按 estimate_tokens 估算 3962 token；工具定义 20 个，JSON 21292 字符，估算 8590 token；请求体估算 12677 token。字符数与数量为实测，token 仍为估算。
- 对照 6R 重跑评测：.probe/cb07-01/eval-7c.json 与 eval-6r.json 的 12 条记录逐条一致，输入版本与模式一致，行为差异为 0；离线脚本不测真实模型科研效果。

差异与保护：
- git diff --check：退出码 0。
- docs/autonomy/VSAgent-06-eval.json 与修改前副本逐字节一致，历史评测文件保留。
- 原有工作树修改和未跟踪文件均保留；新增 tools/eval_autonomy.py、tests/test_eval_autonomy.py、tests/test_vsa7_prompt.py 与历史阶段专项文件未被回滚。
- 未改上下文窗口上限，未截断规则，未改预算阈值，未改模型连接或用户配置。

未覆盖与剩余风险：
- 所有验证均为离线夹具与 FakeModelServer 回环，没有真实模型响应、付费调用、外部网络服务或真实科研计算。
- 真实模型实际 tokenizer 计数未测量；当前数字为 estimate_tokens 估算与实际字符/条目计数。
- 界面滚动与后台作业测试在本环境出现过偶发时序失败，单独复跑和最终全量通过，根因未在本阶段修改。
- check_agents 对 mechanism 工具预算显示提示性 token 读数（10509），未触发失败阈值；工具预算阈值未放宽。
