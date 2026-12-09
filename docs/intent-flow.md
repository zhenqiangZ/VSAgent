# 意图识别与任务接线

日期：2026-11-17；研究方向记录补于 2026-12-08

这份文档说明一件事：用户的一句话怎样变成任务规格、角色计划与一次具体派发。

## 一、一条完整路径

```text
用户这一句
  → Principal 第一步调用 route_intent
      Context Resolver：当前任务 + 科研对象表 + 产物表 + 待澄清问题
      目标、对象、操作、约束、交付物（能确定就写；两条轴）
  → Intent Validator
      accept / clarify / update / reject
  → Task Context Resolver
      new / continue / modify / compare / resume / status / cancel / clarify
  → Task Compiler
      IntentSpec → TaskSpec
  → Agent Router
      TaskSpec → AgentPlan
  → Principal
```

对应文件：

| 环节 | 文件 |
|---|---|
| 上下文解析 | `planning/context_resolver.py` |
| 意图工具 | `planning/route_tool.py` |
| 意图提示词 | `planning/intent_prompt.py` |
| 意图验证 | `planning/intent_validator.py` |
| 任务关系 | `planning/task_context.py` |
| 任务编译 | `planning/task_compiler.py` |
| 角色路由 | `planning/agent_router.py` |
| 协议 | `roles/contracts/intent.py`、`plan.py`、`task.py` |

## 二、意图识别看到什么

意图由主控在每轮第一步调用 `route_intent` 完成，所以它看到的是本轮装配给主控的
上下文：用户这一句、当前任务、对象与产物表、待澄清问题，以及主控本来就有的历史
与规则。`ContextResolver` 仍拼一份现场摘要供验证器使用；工具参数按需填写，能确定
就写，不要求模型复述整段历史，也不要求填满每个字段。

模型给出的是结构化参数，不是自由文本。写了不认识的字段或取值时，参数检查与
`IntentSpec` 会当场退回，下一步在同一轮里重填。

## 三、五个维度

字段按需填写：能确定就写，不能确定就留空。编造编号、突变体或筛选库比留空更糟。

| 字段 | 含义 |
|---|---|
| `goal` | 用户最终想解决什么问题 |
| `objects` | 涉及的科研对象，每项带类型、名称、引用与来源 |
| `operations` | 要哪些子 Agent，取值就是八个角色名 |
| `constraints` / `exclusions` | 用户明确提出的要求与禁止 |
| `expected_outputs` | 用户希望拿到什么 |

`subgoals` 与 `acceptance_criteria` 可选。模型写了就沿用，没写也不拦：任务规格
仍记下 `roles`，派发时再由主控给每个角色补一句任务书。`prepare` 子目标还可以写
`scope`：`receptor` 只准备受体，`ligands` 只准备配体，`both` 两件都做；不写按
`both`。它决定这条子目标要哪些输入、交哪几件产物。

子目标还可以写 `inputs`，声明这一步需要的输入键，例如 `docking_result`、`ligand_set`。
它决定路由补哪些上游：机制解释位姿写 `docking_result`，做构效关系写 `ligand_set`；
只写假设时不必写。下面的顶层 `inputs` 仍只记录用户已经给出的值，两者不混用。

对 `docking` 与 `affinity`，写了 `inputs` 就按声明的来，不再叠加角色默认：重对接验证
写 `prepared_receptor` 与 `docking_result`，不需要准备后的配体集。Prepare 没有子目标时
按下游需要的产物推范围：下游只要准备后的受体，就只准备受体。

另外保留 `inputs`，记录用户已经给出的靶点、结构、口袋、配体集等。常用键包括
`target`、`structure`、`pocket`、`ligand_set`、`prepared_receptor`、
`prepared_ligand_set`、`docking_result`、`affinity_scores`。它直接决定要不要补
前置角色：给出准备好的受体与配体，`prepare` 整段跳过。

## 四、两条轴

### 4.1 任务关系 `task_relation`

| 取值 | 含义 | 处理 |
|---|---|---|
| `new` | 新任务 | 新任务号，编译并路由 |
| `continue` | 延续当前任务 | 沿用任务号；只补约束时合并即可，出现新角色或同一角色的新子目标时重编译 |
| `modify` | 改目标或对象 | 沿用任务号，版本加一，保留已有产物 |
| `compare` | 比较两组对象或结果 | 沿用任务号，版本加一，补 `analysis`，不重跑上游 |
| `resume` | 恢复以前的任务 | 找回原任务号与产物 |
| `none` | 与任务无关 | 不建任务 |

### 4.2 对话行为 `conversation_action`

| 取值 | 含义 | 处理 |
|---|---|---|
| `execute` | 执行或继续执行 | 编译与路由 |
| `status_query` | 问进度 | 不编译，只读任务状态与战役状态 |
| `ask_result` | 问结果说明什么 | 不编译，只读任务规格、报告与产物 |
| `clarify` | 回答上一轮问题 | 合并待澄清意图，再验证一次 |
| `cancel` | 终止任务 | 任务状态改为 `cancelled`，停止战役 |
| `chat` | 闲聊或概念问答 | 不建任务 |

两条轴分开之后，“问上一轮结果”不会再被当成新任务，比较也不会把已有对象丢掉。

## 五、意图验证

验证器是纯规则，不调用模型。检查五件事：

| 检查项 | 内容 |
|---|---|
| 形状 | 目标非空；执行类有操作；比较至少两组对象；操作都在八个角色里 |
| 引用 | 登记表引用与文件路径必须找得到；数据库编号与自由文本名称交给领域工具核对，不阻断本轮 |
| 完整性 | 没有任何对象、输入或当前任务可依据时才追问；发现类任务不因缺编号而追问 |
| 可执行性 | 角色与模板存在 |
| 授权 | 需要确认的操作有确认点 |

四种结果：

| 结果 | 处理 |
|---|---|
| `accept` | 继续编译与路由 |
| `clarify` | 保存待澄清意图，先把问题问清楚 |
| `update` | 解析有效，但必须先更新任务规格 |
| `reject` | 说明原因，不编译、不派发 |

规则层查不了真正的语义正确性。默认不做模型复核；需要时只在 `enforce` 模式下，
对置信度低或操作很多的结果可选复核一次。

## 六、任务规格与角色计划

`IntentSpec` 只表达用户意图，不直接当任务书。`TaskCompiler` 把它编译成 `TaskSpec`：

- 目标、范围、可用输入；
- 角色清单 `roles`；
- 交付物与验收条件（只作主控核对，不下发）；
- 确认点；
- 子目标、负责角色与每步声明的输入（模型没写就留空）。

`TaskSpec.roles` 记本轮要哪些角色，子目标可以留空。没有子目标的角色在确认派发时
由 `dispatch_campaign` 的 `plans` 补一句 `goals`，派发前没补会直接拒绝。任务书只下发
目标、背景、输入引用与限制；交付物与验收条件留在主控侧。验收条件可以留空，编译器会
按输出合同为每件没有条件的交付物补一条默认条件：`handle` 合同给
`handle_registered`，`path` 合同给 `artifact_exists`，`manual` 合同给
`review_required`，供主控核对。

意图解析没识别出的任务扩展，由主控在派发时用 `dispatch_campaign` 的 `task_patch`
补进任务规格：`add_subgoals`、`add_constraints`、`add_exclusions`、`add_inputs`
只增不减，重复项不抬高版本。同一子目标再写一次并带上新 `inputs` 时，输入并进原步骤，
这一步会重派。预览不写盘；`confirm=true` 才写回
`session.task_spec`，并把新增子目标涉及角色的完成记录标成失效，让这一步重新派。
`roles` 仍然只能从计划里减；要增加角色，先写 `task_patch`。

每个子目标带 `agent` 与可选的 `stage`、`inputs`；`prepare` 子目标另可带 `scope`。
`AgentRouter` 按角色补齐前置、排依赖、算并行组，产出 `AgentPlan`。计划里只有
角色、依赖、未决输入与确认点，没有能力名。

计划到任务书之间只有一次投影：`execution/projection.py` 的 `project()` 把
`TaskSpec` 与 `AgentPlan` 合成每个角色的 `RoleSlice`，再由 `RoleSlice.to_task()`
生成 `AgentTask`。交付物认领、约束分发、子目标归属、验收条件裁剪都在这一处，
`coordinator.build_tasks()` 只是它的两元组包装。模板本身在 `roles/templates.py`，
是冻结数据类，字段名与 `TaskSpec` 对齐。

### 6.1 任务修改与研究方向记录分开

`TaskSpec` 回答“下一步做什么”，`record_research_decision` 回答“为什么这样走、放弃了什么”。两件事各自独立（已实现，判据组 `flow-research-decision`）：

- 用户改目标、对象或范围时走 `task_relation=modify` 与 `task_patch`，只改任务规格；
- 主控发现结果与当前方向不一致，或准备停止时，先比较至少两个候选动作，选中一个，再调用 `record_research_decision`；
- 有决策时，任务规格可以引用决策里的证据与产物；没有决策时，任务规格照样可以修改。

决策记录必填 `question`、`iteration`、`options`、`selected_action`、`bottleneck`、`rationale` 与 `next_step`。`iteration` 取 `deepen` / `expand` / `revise` / `branch` / `terminate`。`terminate` 必须给 `stop_reason`；`blocked` 与 `low_value` 必须给 `revisit_if`，`blocked` 不能写 `bottleneck=none`。

同一会话家族、同一问题的记录自动把 `previous` 接到上一条；`supersedes` 指向被替换的旧记录，且不能与 `previous` 相同。记录只建立 artifact，不改假设状态，终止分支不等于否证假设。`record_research_decision` 只装在 `orchestrator` 档，专业角色看不到它。

## 七、哪些东西进入模型上下文

- `session.task_spec`：任务合同，下一轮判延续、修改与比较的依据。
- `session.task_state`：模型维护的进度，进 TASK 层。
- `session.route_note`：本轮路由提示，只在内存里，进 TASK 层。
- `session.pending_intent`：上一轮没问完的问题，下一轮解析时带回现场。

`PartType.ROUTE` 只给界面看，`translate_parts()` 不翻译它，所以意图解析结果与计划
不会原文进入模型上下文。模型看到的是任务合同、进度与本轮路由提示。

## 八、一轮对话里，子 agent 的调用取决于什么

一句话：**模型决定要不要派，任务规格决定派谁，前置与确认点决定能不能真派，调度器决定怎么跑。**

### 8.1 路由层不会自动派发

执行类请求里，`_prepare_route` 最多做四件事：

1. 解析这一句话；
2. 验证意图；
3. 写 `session.task_spec`；
4. 算一份 `AgentPlan`，写进本轮的过程记录。

查进度、问结果、取消、闲聊不做第 3、4 步，只写本轮 `route_note`。

它不会调用 `dispatch_campaign`。真正创建子会话的入口只有一个：主控模型调用
`dispatch_campaign` 工具。这个工具只装在根会话的编排档里，子会话的工具名单没有它；
子会话的深度守卫也会拒绝再次派发。所以子 agent 不能再创建子 agent。

`TaskSpec` 与 `AgentPlan` 都不原文进入模型上下文。模型看到的是任务状态（目标、
约束、待办、阻塞）、由 `task_spec` 推出来的阶段规则，以及本轮 `route_note`。
完整任务规格由工具在服务端读取；计划预览要等模型调用工具之后才拿到。

### 8.2 模型会不会调用派发工具

取决于五件事：

| 条件 | 说明 |
|---|---|
| 系统提示 | `PRINCIPAL_CAMPAIGN` 要求：任务可独立执行、输入明确、依赖可表达、确实需要专业角色时才派；一次能做完的简单工作不拆；先 `confirm=false` 预览，用户同意再 `confirm=true` |
| 用户这一句 | 执行类请求才可能需要派发；查进度、问结果、取消、闲聊都不派 |
| 任务状态与本轮提示 | `route_note` 会写“本轮只回答进度，不要派发”“本轮只解释已有结果”等 |
| 工具说明 | 工具自己写明：一次调用能做完的事、或下一步要用到当前推理时，不要派；子 agent 看不到主控的推理 |
| 任务规格 | 没有 `session.task_spec` 时工具直接拒绝；规格读不出来也拒绝 |

还有一个硬条件：本轮被 `IntentValidator` 判为 `reject` 且路由处于 `enforce` 时，
`session.route_blocked_reason` 会被写上，`dispatch_campaign` 直接拒绝。

### 8.3 工具选哪些角色

选角色是机械计算，模型不逐个点名。顺序如下：

1. **从任务规格取基础角色**：优先 `TaskSpec.roles`；没有时回退
   `TaskSpec.subgoals[].agent`，去重并保持顺序。排除项只按原话保留，不参与角色
   取舍；用户不要哪个角色，由意图里的 `operations` 直接不写它。
2. **补必要的前置角色**（`AUTO_PREREQUISITES`）：
   - `prepare` 缺 `pocket` 时补上；
   - `docking`、`affinity` 缺 `prepare` 时补上；
   - 需要 `ligand_set` 的角色，计划里没有生产者时补 `research`（`INPUT_PRODUCERS`）；
   - 机制没有固定前置：子目标写了 `docking_result` 等输入时，按 `INPUT_PRODUCERS`
     补生产角色；只写假设或文献解释时不补。
3. **用户已经给出的输入不再补**（`ROLE_PROVIDED_INPUTS`）：
   - 给了 `pocket`，不再补 `pocket`；
   - 给了 `ligand_set`，不再补 `research`；
   - 给了 `prepared_receptor` 与 `prepared_ligand_set`，不再补 `prepare`。
4. **`roles` 只能从计划里减**：
   - 只给一部分角色：`build_tasks` 会把这些角色的上游闭包一起带上，计划里其余角色
     记成“没派”；
   - 给了计划外的角色：直接报错，提示用 `task_patch` 把子目标补进任务规格；
   - 给了不存在的名字：直接报错。
5. **一个角色都没有**：工具报“这份任务规格里没有可派的角色”。

角色之间的依赖来自 `PREREQUISITES`：

```text
prepare    ← pocket（配体集来源另按 INPUT_PRODUCERS 补 research）
docking    ← prepare
affinity   ← prepare
mechanism  无硬前置；按子目标 inputs 补上游
analysis   无硬前置
visualization 等同计划内其他角色（汇点）
```

依赖决定谁先跑；互不依赖的角色进入同一个并行组。

### 8.4 是否真正启动

工具入口先查三件事，任何一件不成立都直接拒绝：

1. 当前会话是不是根会话（子会话不能再派）；
2. 本轮有没有被路由拒绝（`route_blocked_reason`）；
3. `session.task_spec` 在不在、能不能读出来。

通过之后，`confirm` 分两种：

| `confirm` | 行为 |
|---|---|
| `false` | 只返回预览：派谁、谁等谁、缺什么。不建会话，不跑计算；前置齐全时战役状态推进到“排计划” |
| `true` | 先过前置闸门，再检查是否已有一场在跑，然后真正启动 |

`confirm=true` 时再查两件事：

1. **缺前置产物**：`missing_prerequisites` 非空就拒绝。只判这次要派的角色，
   不拿计划里另一个分支的缺口拦这一场。
2. **是否已有一场在跑**：同一会话同时只能有一场；如果正在跑且计划已过期，
   提示先停下再按新规格发起。

通过之后，`host.start_campaign` 把 `Coordinator` 放到后台：

```text
AgentPlan
  → build_tasks：一个角色一份 AgentTask
  → AgentScheduler：按依赖分层
  → AgentDispatcher：建子会话、判重
  → 子会话跑完交 AgentReport
```

每份 `AgentTask` 带：

- `task_id`：`计划号:角色`，同一份计划重跑不会重复建会话；
- `role`：角色名；
- `objective`：只写这个角色负责的子目标；任务规格没写子目标时，由派发参数
  `plans[角色].goals` 补上；
- `background`：父任务目标，只作上下文，明确不要重复完成；
- `constraints`、`input_refs`：这个角色的限制（父 agent 在派发时写进
  `dispatch_campaign.constraints`，键是角色名或 `global`；不写不下发）、不做的事、缺的输入；
- `required_outputs`、`acceptance_criteria`：挂给认领该交付物的角色，只用于主控核对；
  验收条件可由任务规格、派发参数 `plans[角色].acceptance_criteria` 与输出合同默认条件
  合成，`target` 用固定写法：`artifact:pockets`、`handle:receptor`、`path:runs`、
  `approval:受体准备确认`。任务书不下发这些字段，子任务收口时按这些条件逐条核对，
  结果只作建议，不改子任务状态；
- `dependencies`：上游任务号；
- `permissions`：角色说明书里的动作类别。

`dispatch_campaign(confirm=true)` 会一直等到所有子 agent 结束，再把每个角色的结论、
报告判定与产物带回；用户中断时这场执行连子会话一起停。

### 8.5 一轮里可能一个子 agent 都不派

以下情况都会让这一轮停在派发之前：

- 模型判断一次调用就能做完，不调用工具；
- 只调用了 `confirm=false` 预览；
- 路由判定为查进度、问结果、取消或闲聊；
- 路由判定需要澄清，先把问题问用户；
- `enforce` 模式下验证器拒绝；
- 没有任务规格，或任务规格读不出来；
- 计划里没有角色；
- 缺前置产物；
- 同一会话已经有一场在跑。

所以“有 AgentPlan”不等于“这一轮一定有子 agent”。

### 8.6 计划会重新计算，不复用上一轮的快照

`dispatch_campaign` 每次都从 `session.task_spec` 重新跑一遍 `AgentRouter.route`。
`_turn_plan` 只是本轮的过程记录，不参与派发。

这样做的后果：

- 预览与确认如果分在两轮，中间任务规格被修改，确认时派出的角色可能和预览不同；
- `task_patch` 在这一次调用里先生效于计算，`confirm=true` 才写回任务规格；预览与确认
  各带一次 patch 时以确认那次为准；
- 任务规格是唯一合同，计划是它的计算结果；
- 计划戳记只在一场正在跑时用于判断“这份计划是不是过期了”。

### 8.7 决定者一览

| 环节 | 谁决定 | 依据 |
|---|---|---|
| 要不要派 | 主控模型 | 系统提示、用户这一句、任务状态、阶段规则、`route_note`、工具说明 |
| 派哪些角色 | `AgentRouter` | `TaskSpec.roles`（没有时回退子目标）、自动前置、用户自带输入 |
| 只派其中几个 | 主控模型 | `roles` 参数（只能减；要加角色用 `task_patch`） |
| 能不能真派 | `DispatchCampaignTool` | 任务规格、前置闸门、战役状态、路由拒绝标记 |
| 怎么跑 | `AgentScheduler` | 依赖边、并行组、每个角色的时限 |
| 结果怎么取 | 主控模型 | `dispatch_campaign` 的返回（阻塞到全部结束） |
