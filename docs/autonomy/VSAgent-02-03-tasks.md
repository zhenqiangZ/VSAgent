# VSAgent 第 2、3 阶段执行任务书

本文件供实现者与复核者共同使用。以当前工作树为起点，阶段 2 先对已有实现逐条查漏，避免重写。阶段 3 等待主控复核后单独启动。以下路径省略 vsagent/core/agent/ 前缀，tests、tools、debug_tools.py、docs、dist 从仓库根目录计算。

## 共同边界

1. 不修改 dist/rules、roles/prompt.py、planning/intent_prompt.py、角色身份文案和模型系统消息。必要工具参数说明与生成文档随代码同步。不得用改提示词掩盖执行错误。
2. 基线在 .probe/autonomy.1Rm9mVZi/。原有 38 个文件存在用户改动，尤其保留 agents.toml 的 switch_receptor、ledger.py 和 tools.py 的新行为。禁止回滚、全量格式化、提交和变更全局配置。若与现有改动冲突，定位到具体函数，保留已有行为并说明。
3. 使用仓库虚拟环境和真实隔离目录。不得读取实际会话、密钥或运行记录，不访问外部接口。debug_tools.py 仅更新示例，不运行。所有临时输出写 .probe。报告每条命令的退出状态和失败原因。

## 阶段 2　让调研与机制角色实际使用自由报告

### 2.1　输入与返回值

在 domain/reporting.py 实现并核对下表。公开工具只暴露业务参数，采用当前工具框架的 ToolResult 与元数据字段。

| 接口 | 允许模型输入 | 成功时返回 | 边界 |
|---|---|---|---|
| save_report | title、content 必填，references 为可选登记表引用数组 | 报告 handle、标题、编号及来源摘要 | 不回显全文，标题不得变成路径，内容保留缩进、空行和换行 |
| read_report | handle 必填，offset、limit 可选 | 行号、当前范围、总行数、下一页位置和正文 | 从 1 开始，拒绝布尔值、非正数、任意路径及其他类型的产物 |
| search_reports | query 和分页参数 | handle、标题、时间、命中片段、下一页位置 | 明确查询范围、空查询语义、排序及上限；只返回当前登记表内可读的报告 |

同名保存生成独立历史记录，不按标题猜测修订关系。真正的修订关系仅在调用方明确提供旧报告并核验通过时建立。若本阶段只实现同名保留，须在回执中说明尚无显式修订链。登记表引用代表报告声明使用的材料，不代表程序已经核实每个论断。

### 2.2　来源和作用域

1. 阅读 execution/host.py 的 ledger_for、tools.py 的参数装配、真实 Session 定义和子会话创建代码。用真实根会话和子会话调用工具，验证实际运行字段。禁止用模型提交的上下文覆盖注入值。
2. 在 research/reporting.py 区分 family_id 和 session_id。前者确定共享登记表范围，后者记录撰写者。角色从会话获取，无任务编号时允许空值。禁止把未知子角色写成 principal。验证同一根下两个子会话可共享报告，另一根会话无法读取。测试两个登记表均有 artifact#1 时不能读串。
3. 复用阶段 1 实现的 markdown_report、report.md、report.json 和 config_home()/reports，避免同时生成第二份真相。保留阶段 1 未含 family_id 的旧清单读取，验证元数据与登记条目一致性。引用去重并保序，拒绝不存在、已失效或归档的输入，禁止自动关联当前受体。
4. 读取时校验真实目录、清单和正文路径，检查符号链接越界、缺文件、错误类型、清单编号和来源不一致。搜索遇到损坏报告应明确显示异常或跳过数量，不得把损坏内容当作合法结果。失败不得留下可用登记或改变旧版本。
5. 文件访问与全量检索不得长期阻塞事件循环。区分存储原文和模型可见摘要。验证单行超长、中文跨页、命中片段和大量搜索结果不会突破工具输出预算。不得在截断后宣称已展示全文。

### 2.3　注册、权限与兼容

| 文件 | 具体改动 | 检查方式 |
|---|---|---|
| domain/all_tools.py、domain/__init__.py | 只注册一次 reporting，保持旧工具相对次序 | 构造真实工具注册表，核对三个名字各一次 |
| roles/agents.toml | 仅 research、mechanism 新增三个工具，保留旧 submit 和 validate 能力 | 核对实际装配结果，排除其他角色意外获得写权限 |
| debug_tools.py | 在依赖顺序内增加保存、读取、搜索示例 | 读取示例引用保存结果，避免固定猜测编号 |
| tools/gen_tools_doc.py、docs/tools.md | 补模块标题，运行生成器 | 检查重复生成无差异，注明原先已有的 28 行文档差异 |
| tests/test_research_reporting.py、tests/test_reporting_tools.py | 存储测试和工具集成测试分开 | 先独立跑，再跑旧组，使用真实 Session、登记表和工具装配入口 |

### 2.4　交付判据

- A1 正常输入能从工具保存、搜索、分页读取，重载后保留原文、来源和历史。
- A2 请求附带 session、ledger、root、role、task_id、created_at 等内部字段时，不得伪造来源或改变写入位置。检查模型参数进入工具前的装配路径。
- A3 两个根会话互不可见，根内的不同作者可追溯。旧报告、旧结构化提交能力仍可用。
- A4 失败分支覆盖无效引用、写入失败、目录越界、损坏清单、分页错误、已失效报告。失败前后比较当前可用条目数。
- A5 运行下列命令，记录实际检查数量和退出码。基线主控 8816/8600、worker 5289/5300。不得调高阈值、删除用户工具或越过阶段修改提示词。相同原有失败单独列示，新增失败必须修复。

```bash
.venv/bin/python tests/test_research_reporting.py
.venv/bin/python tests/test_reporting_tools.py
.venv/bin/python tests/test_agent.py --only report-read
.venv/bin/python tests/test_agent.py --only structured-acceptance
.venv/bin/python tools/check_agents.py
.venv/bin/python tools/check_toolset.py
.venv/bin/python tools/check_tool_descriptions.py
.venv/bin/python tools/check_tools_doc.py
```

## 阶段 3　消除普通咨询对旧模板的硬依赖

### 3.1　先定位交付物来源

为每条样例打印真实的 TaskSpec.required_outputs、角色分配结果、AgentTask.required_outputs、acceptance_criteria、报告状态、gate findings 和修复计划类型。先写能复现旧行为的测试。跟踪默认值进入任务的位置，不能在最后一道检查中简单过滤名称。

### 3.2　文件级任务

1. roles/templates.py。区分角色能交付的类型和普通任务默认必须交付的类型。研究咨询不默认要求 ResearchDossier，机制解释不默认要求 MechanismReport。有明确配体集、InteractionKnowledge 或其他机器输入依赖时保留。不要清空所有角色的 required_outputs。
2. planning/task_compiler.py、planning/agent_router.py。查明显式输出、阶段默认和输入依赖各自的来源。仅修改实际注入旧模板的位置。显式要求按已有字段透传，无法识别来源的历史任务保留已记录要求，不要用关键词猜测用户授权。
3. execution/projection.py。检查模板归属映射、spec.required_outputs 分配、outputs_for 和验收条件合并。普通任务允许无文件交付，明确指定的结构化产物必须仍能分配给原角色。相同条件去重，不把可选文档重新生成为必填项。
4. validators/acceptance.py、output_contract.py、coverage.py、gate.py、delivery.py。先核对上游修正后是否仍需改动。保留明确要求产物类型、可用性、来源、绑定、授权、证据检查。禁止将 markdown_report 注册成 mechanism_report 或 research_dossier 的替代品。缺少可选模板不应产生告警、阻止或修复。
5. execution/scheduler.py、reports.py、repair.py、loop.py。只在实际复现误判时修改。正常文字回答可完成普通咨询。空回复、工具失败、取消、缺少必需输入必须如实返回。禁止仅因可选格式缺失作废产物。不能通过关闭校验模式获得通过。
6. state/adopt.py、domain/candidate_evaluation.py。先写兼容测试。显式结构化采纳继续读旧 JSON，纯 Markdown 只作参考，不能自动成为正式假设或有效结构化记录。无须改动时保持原文件。

### 3.3　行为矩阵

| 场景 | 期望结果 |
|---|---|
| 调研咨询有可靠来源且只提交文字 | 无默认档案要求，无格式修复 |
| 机制解释明确证据不足 | 可以交付限制说明，不虚构计算成功 |
| 同一咨询附带自由报告 | 可读且可追溯，不强制旧 JSON |
| 用户指定结构化机制报告，仅提交 Markdown | 任务保持未满足，说明缺失类型 |
| 要求 ResearchDossier 并提交正确旧产物 | 继续通过，产物归属不变 |
| 下游计算依赖实际数据，只有文字报告 | 依赖节点保持阻塞，无关节点可继续 |
| 引用失效、对象不匹配、权限未获准 | 原有保护生效 |
| 恢复旧任务、已有正式假设 | 不改写原有交付条件和证据关系 |
| 非试点角色 | 默认行为和验收结果保持一致 |

### 3.4　验证与回执

新增独立离线测试覆盖以上矩阵，必要时在 tests/test_agent.py 的 GROUPS 登记。逐组运行 structured-acceptance、acceptance、reports、scheduler、mechanism-report、mechanism-report-v2、route-intent。通过 --list 核对名称，确保每个过滤器实际选中测试。分别显式验证启用强制校验和观察模式的行为。原断言失效时说明其原意并补上显式交付场景，不能单纯删断言。

每阶段返回文件与函数、行为前后对比、测试命令与退出码、未覆盖场景、原有失败、新增失败和建议下一步。禁止自行开始跨度更大的规划重构。没有完成的判据必须标明，不得以设计说明代替实际运行结果。
