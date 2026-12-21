# RX-8A-01 阶段审查记录

工作目录：`/data2/work/zzq/project/VSAgent`
基线提交：`0f54683`（工作树原有未提交改动完整保留）
阶段：8A（确定实际调用链和基线）
范围：只做基线审查、只读分析与测试；除本文件外不改生产代码。
独立临时目录：`.probe/rx8a01/`
证据文件：`status-before.txt`、`test_agent_list.txt`、`check_all_list.txt`、`route_intent.out`、`route_optional.out`、`keyword-counts.txt`、`field-usage.txt`、`sample_forms.json`。

## 前置检查

- 第七阶段回执 `docs/autonomy/VSAgent-07-review.md` 已保存，无阻塞项：7C 记录 210 个内核组、11 条全量判据通过，并列出界面滚动与后台作业的偶发时序失败已单独复跑通过。
- 检查时未发现其他执行者：`docs/autonomy/VSAgent-08-review.md` 不存在，没有发现本次阶段相关的运行中测试或检查进程；系统中有一个用户启动的 `dist/VSAgent/VSAgent` 应用进程，未触碰其数据与状态。
- 工作树状态记录在 `.probe/rx8a01/status-before.txt`：`main` 分支相对 `origin/main`；92 个已修改文件与 16 项未跟踪条目，原有改动全部保留，未执行提交、推送、重置、全局 Git 配置修改。
- 未读取 `~/.vsagent` 下的文件内容；只查看过目录名。下文历史样本均来自 `.probe` 合成夹具与当前代码生成的脱敏结构。

## 8A 结论

通过。入口到交付的调用链、三种路由模式的行为、五类规划对象的生产者与消费者、字段去留边界、全局引用、保存格式以及测试基线均已记录；本阶段没有修改生产代码。

关键事实：

- `route_intent` 不是独立模型调用。它是主会话循环内的一个工具调用，`RouteAdapter.wire()` 只做规则计算；规划目录中未发现 provider 调用或独立的解析模型请求。
- 路由模式由 `vsagent/core/route_config.py` 读取，默认 `shadow`；来源顺序为项目 `route.toml` → 用户 `route.toml` → 环境变量 `VSA_ROUTE`。`app._build_loop()` 在会话循环层创建时读取一次，`AgentHost.loop_for()` 缓存循环层，因此已有会话在文件修改后不会自动重读。
- `off` 模式不仅关闭路由，还让没有角色的根会话跳过工具过滤（`agents.allowed_tools()` 返回 `None`）；删除路由配置时不能继承这一行为，否则会扩大根会话的工具权限。
- `TaskSpec`、`AgentPlan` 的大部分字段属于模型决策或规划中间结果；授权、预算、证据、调度依赖的字段与承接位置在 §2.2、§2.3 逐项列出。`TaskSpec.evidence_requirements` 当前没有消费者，`AgentPlan.parallel_groups` 未被调度器读取，`loop._turn_plan` 只写入未读取。
- 保存格式中只有 `task_spec` 与 `pending_intent` 写入状态文件；`route_note`、`route_intent`、`route_state`、`route_relation`、`route_blocked_reason` 只在内存中，每轮重写。`PartType.ROUTE` 过程记录随消息保存。

## 一、入口与配置

### 1.1 装配入口

| 入口 | 构造路径 | 路由参数 | 说明 |
|---|---|---|---|
| 终端应用 | `vsagent/app.py:212` 把 `self._build_loop` 交给 `AgentHost`；`vsagent/app.py:295-346` | 根会话 `RouteAdapter(mode=route_config.mode, source=route_config.source)`；子会话 `None` | 每个会话一个 `AgentLoop`，由 `AgentHost.loop_for()` 创建并缓存（`execution/host.py:136-162`） |
| 终端命令 | `python -m vsagent` / `python __main__.py` | 同上 | `__main__.py` 调 `vsagent.app` 入口 |
| 网页投递 | `app.py:657-702` 的 `_submit_task` → `host.prompt()` → 同一循环层 | 同上 | 网页服务只读会话、可投递语料；提交任务回到应用事件循环，未单独构造路由 |
| 网页只读进程 | `python -m vsagent.core.web` / `tools/serve_web.py` | 不构造 `AgentLoop` | 读取 `state.toml`；`web/pages/history.js:653-662` 只把 `route` 类型 Part 画成折叠块 |
| 子会话 | `AgentHost.spawn()`（`execution/host.py:206`）→ `loop_for(child)` → `_build_loop` | `route_adapter=None`（`app.py:333-340`） | `_prepare_route` 还检查 `session.depth > 0` 直接返回（`loop.py:1277`） |
| 测试与评测 | `tests/test_agent.py` 各用例直接构造 `AgentLoop`；`tests/test_route_optional.py:117-124`；`tests/test_vsa7_prompt.py:100-108`；`tools/eval_autonomy.py:719-757` | 显式传 `RouteAdapter(mode=...)` 或 `None` | `tools/eval_autonomy.py` 把四种模式映射为 `legacy→enforce`、`free_report→off`、`optional_plan→shadow`、`dynamic_collab→shadow` |

其他构造参数（`app.py:315-346`）：`spawner` 在子会话为 `None`；`workspace` 按根会话共享；`validator_mode`、`max_steps` 来自环境变量；`sar_mode` 默认 `shadow`。`app._build_registry()` 始终以 `allow_agents=True` 构造全部核心工具（`app.py:452-458`），注册表只有一份；子会话的可见工具由 `allowed_tools()` 按角色名单过滤，执行时还有守卫。`app.py:299-300` 关于子会话注册表不装编排工具的注释与当前代码不一致。

### 1.2 路由模式与来源

`vsagent/core/route_config.py`：

- 默认模式 `shadow`（`DEFAULT_MODE`，第 32 行）；合法值 `off`、`shadow`、`enforce`。
- 读取顺序：项目侧 `<root>/.vsagent/route.toml` → 用户 `~/.vsagent/route.toml` → 环境变量 `VSA_ROUTE`（第 59-76 行）；文件缺失、TOML 写坏或不认识的值都忽略并保留上一层。
- 调用点：`app.py:314` 的 `route_config_load(self.root)` 只在 `_build_loop` 里执行。`route_config.py` 模块说明写着「每次调用都重新读文件，改完下一轮立即生效」，但应用路径每个会话只建一次循环层并缓存，改配置文件后已有会话需要重建循环层或重启应用才会生效。
- 另一个隐含耦合：`roles/agents.py:213-230` 的 `allowed_tools()` 对没有角色的根会话检查 `route_mode(root) == "off"`；`off` 时返回 `None`，表示不过滤工具。`shadow` / `enforce` 时返回 `orchestrator` 档名单。`VSA_TOOLSET=full` 同样返回 `None`。

### 1.3 三种模式下的首轮、重试与退出

依据 `loop.py` 的 `_prepare_route`（1245-1314）、`_step_tools`（2682-2691）、`_apply_route_decision`（1337-1615）、`_run_steps`（2735-2974）及测试实测：

| 模式 | 首轮工具 | route_intent 行为 | 重试 / 提醒 | 额外请求 | 退出与状态 |
|---|---|---|---|---|---|
| `off` | 角色名单内工具；没有角色的根会话不过滤（全部已注册工具，排除 `route_intent`）。`_step_tools` 不追加路由工具。 | `_prepare_route` 直接返回；若模型仍调用 `route_intent`，执行守卫以「这一轮不需要再解析意图」拒绝（`loop.py:3747-3754`），不写任务规格。 | 无路由重试与提醒。 | 0。`tests/test_route_optional.py` 的 `off_mode` 实测直接回答 1 次请求。 | 与未接路由前的普通循环一致。`_route_enabled()` 为假；`_delivery_gate` 在 `validator_mode!=off` 且存在旧 `task_spec` 时仍可能读取旧规格（`loop.py:2450-2460`）。 |
| `shadow`（默认） | 角色名单内获准工具 + 末尾追加一次 `route_intent`（`_route_optional=True`）。 | 模型可选调用；`RouteRuntime.wire()` 调 `RouteAdapter.wire()` 后由 `_apply_route_decision` 写回 `task_spec`、`route_intent`、`ROUTE` Part，随后运行时关闭，下一步工具清单不再含 `route_intent`。 | 不强制；模型直接回答时不提醒。路由失败或澄清在非 `enforce` 下不重试，写 `route_state=clarify`、`route_blocked_reason` 和短提示。 | 调用路由时多一轮模型往返：实测 `direct` 1 次请求，`optional_once` 2 次请求（路由工具一次 + 答复一次）。 | 正常无工具调用 → Stop 钩子 → 结束；路由拒绝/澄清/非执行动作会阻止 `dispatch_campaign`，但本轮仍可继续文字回答。 |
| `enforce` | 首轮只有 `route_intent`（`_route_pending=True`，`_step_tools` 只返回该工具），TASK 层加 `ROUTE_FIRST_INSTRUCTION`。 | 首轮必须先提交意图；非 `route_intent` 工具在 `_execute_tool_once` 被拒；路由工具完成后才恢复常规工具。 | 漏调时提醒 `ROUTE_NUDGES=1` 次；仍不调则清掉路由待办并提示直接回答。`ROUTE_INTENT_ATTEMPTS=2` 用于错误、失效引用澄清、执行但未建规格的重试；相同错误不重复重试，`continue`/`resume` 可回退到当前任务（`_fallback_to_current`）。 | 成功路径实测 2 次请求；漏调提醒路径 3 次请求；重试会增加模型往返。路由专用步骤不计入 `max_steps`（`route_only`，`loop.py:2897-2901`）。 | 路由拒绝、澄清或重试耗尽后写 `route_blocked_reason`，阻止派发；最终停因沿用 `EXIT_*`（正常结束、步数耗尽、取消、错误、工具连续失败、修复耗尽、空转、主题超限、等待批准）。 |

补充：

- 三种模式都没有针对路由单独设置新的 `exit_reason`；路由工具失败在循环内按工具结果处理。`route_intent` 字段格式不合法时由 `RouteIntentTool.run()` 捕获 `ContractError` 返回 `ToolResult(failed=True)`，不会增加 `_route_attempts`；只有逐字重复的同一 payload 被缓存拒绝，路由专用步骤又不增加 `tool_steps`，因此连续提交不同非法 payload 的循环上限依赖模型停止。本阶段只记录现状，未改代码。
- `off` 模式下 `_step_tools` 仍排除 `route_intent`；工具注册表中的 `RouteIntentTool` 仍在（`coretools.py:63-65`），可见性由 `tool_specs` 过滤，执行时再由守卫拒绝。

### 1.4 调用链：从用户输入到交付

```
用户消息 → stream_reply (loop.py:918)
  → _prepare_route (1245)：
      清空路由内存字段 / 计算 intent.detect 关键词提示 / 读取当前 task_spec
      按 mode 建 RouteRuntime（shadow 可选；enforce 必交；off 不建）
  → _run_steps (2735)：
      装配上下文与工具 → _ask_model → 模型可能调用 route_intent
  → RouteIntentTool.run (route_tool.py:337)
      → RouteRuntime.wire (route_tool.py:297)：
          自动生成 intent_id → IntentSpec.from_dict → RouteAdapter.wire
  → RouteAdapter.wire (route_adapter.py:82)：
      off → 空决策
      ContextResolver.resolve (context_resolver.py:58) 读当前任务、pending_intent、登记表对象/产物/引用
      _merge_pending (route_adapter.py:225) 合并上一轮待澄清意图
      IntentValidator.validate (intent_validator.py:119) → accept / clarify / update / reject
      TaskContextResolver.resolve (task_context.py:45) → 关系、动作、任务目标
      预检 precheck → TaskCompiler.compile (task_compiler.py:259) → TaskSpec
      prune_task_inputs (input_binding.py:111)
      completed_roles / active_roles (decision.py:79/120) 读 session.task_state.completed
      AgentRouter.route (agent_router.py:278) → AgentPlan
      再次预检
      → RouteDecision
  → RouteRuntime 调用 apply = loop._apply_route_decision (loop.py:1337)：
      发布 ROUTE Part、route.error/route.plan 事件
      写 session.task_spec / route_intent / route_state / route_blocked_reason / route_relation / route_note
      按 relation 清理或保留 task_state.completed
      _note_task_change 推进 campaign_state 到 specification（loop.py:1660）
      取消动作调用 spawner.cancel_campaign（loop.py:1466-1482）
      → 返回给模型的一行提示
  → 模型后续调用 dispatch_campaign (execution/spawn.py:542)：
      轻量委派分支（含 agent/task/inputs/requested_outputs）→ _light_delegation，
        直接构造单角色 AgentPlan + RolePlan，不经过 IntentSpec/TaskSpec/路由
      旧多角色分支（confirm 必填）：
        读 session.task_spec → 可选 TaskCompiler.apply_patch → prune_task_inputs
        → 按 route_relation 与 task_state 计算 active/reused → AgentRouter.route 再次路由
        → roles 只能减（select_roles 自动补上游）→ 预览或确认
        → confirm=true 写入修订后的 task_spec → prepare_report_dir
        → Coordinator.run (coordinator.py:159)
            → projection.project (projection.py:393) → 唯一 AgentTask 构造点 RoleSlice.to_task
            → AgentScheduler.run (scheduler.py:165)
                → dependency.build 按 AgentTask.dependencies 建图
                → 按预算预占 task_runs → AgentDispatcher.dispatch (dispatcher.py:216)
                → AgentHost.spawn 建子会话（route_adapter=None）
                → 子会话循环执行并收 AgentReport → reports.build
                → 有 acceptance_criteria 时 scheduler._settle 调用 validators.acceptance
            → 回传 Campaign / outcomes
        → _write_reports / _record_campaign 写报告与任务状态
  → loop 收尾：Stop 钩子、可能的收尾总结、_delivery_gate / _check_delivery、
    _finish 发布结束事件
```

`AgentPlan` 在其他地方还有两个使用点：`route_adapter.wire()` 返回预览计划；`spawn._light_delegation()` 直接构造 `AgentPlan(task_id=plan_id, selected_agents=(role,))`（`spawn.py:1170`）。`Coordinator`、`projection` 与调度器实际消费的是投影后的 `AgentTask`；`loop._turn_plan` 仅在 `loop.py:603/970/1520/1539/1646` 赋值，没有读取点。

### 1.5 独立模型调用检查

未发现独立模型调用。`planning/route_adapter.py:92` 明确说明「不调用模型」；`route_tool.py` 通过当前主会话的工具调用进入；对 `vsagent/core/agent/planning/*.py` 检索 `provider`、`ask_model`、独立请求构造均无命中。`RouteAdapter`、`IntentValidator`、`TaskCompiler`、`TaskContextResolver`、`AgentRouter` 都是纯规则计算。测试中的模型请求数只来自主循环的模型往返。

## 二、规划对象与字段去留

### 2.1 五类对象的生产者与消费者

| 对象 | 主要生产者 | 主要消费者 | 关键事实 |
|---|---|---|---|
| `IntentSpec` | `route_tool.RouteIntentTool` 的模型参数；`RouteRuntime.wire` 补 `intent_id`；`route_adapter._merge_pending` 从 `session.pending_intent` 还原；测试与评测直接构造 | `RouteAdapter.wire`、`IntentValidator`、`TaskContextResolver`、`TaskCompiler`、`intent_summary.render_intent`、`route_adapter.describe`；`pending_intent` 回写会话 | 模型决策层对象；只在路由启用时产生与写入 `task_spec` |
| `ObjectRef` | `IntentSpec.from_dict` 解析 `objects` | `IntentValidator._references` 核对 `origin/ref/label` 与登记表；`TaskCompiler` 转成 `research_scope`；`task_context._merge`；摘要与过程记录 | 引用核查的输入来源，但不是唯一核查点（`validators/inputs.py` 还核对真实 handle） |
| `TaskSpec` | `TaskCompiler.compile` / `apply_patch`；`TaskContextResolver._merge` 生成修订副本；`TaskSpec.from_dict(session.task_spec)` 重载；测试/夹具直接写入字典 | `loop`（路由、派发、交付闸门、工具校验、TASK 层渲染）、`spawn`、`coordinator/projection`、`agent_router`、`validators/precheck`、`gate`、`delivery`、`task_precondition`、`authorization`、`budget`、多个领域工具的 `_task_id()`、`state/adopt`、`event_log.task_tags`、`planning/stages.stage_for` | 运行期任务规格；写入 `state.toml`，但 `schema_version < 6` 的旧规格在 `Session.from_dict` 中直接丢弃 |
| `AgentPlan` | `AgentRouter.route` → `_build`；`spawn._light_delegation` 直接构造单角色计划；`AgentPlan.from_dict` 仅协议读取 | `RouteAdapter.wire` 返回预览；`spawn` 确认/预览；`coordinator.build_tasks` / `projection.project`（`selected_agents`、`task_id`、`dependencies`、`unresolved_inputs`）；`loop._turn_plan`（只写入）；测试断言 | 规划中间结果，不持久化到会话状态（`task_spec` 才是会话保存项） |
| `RolePlan` | `spawn._role_plans()` 从派发 `plans` 参数构造（只有 `goals`、`acceptance_criteria`）；`spawn._light_delegation` 构造完整字段（`goals/objective/input_refs/required_outputs/acceptance_criteria/parent_task_id`） | `projection.project` / `_goals_for` / `_criteria_for`：补角色目标、验收条件、输入引用、限制、交付物、依赖；结果进入 `AgentTask` | 只影响本次投影，不写回任务规格 |

`AgentTask` 的唯一构造点是 `projection.RoleSlice.to_task()`（`projection.py:357-374`），填充了角色、目标、背景、输入引用、限制、交付物、验收条件、依赖与权限；调度器按 `AgentTask.dependencies` 建依赖图，派发器按任务号判重并建子会话。

### 2.2 字段去留表

性质说明：`模型决策` 指由模型生成、用于分类或选择的内容；`运行控制` 指权限、预算、证据、调度、恢复或验收需要保留的行为；`历史数据` 指旧状态文件中的保存结构，需只读兼容。去留建议以 8A 目标（去除科研意图分类、强制与可选旧路由、TaskSpec、AgentPlan 及其前提交付检查）为准；8B 之后的具体实现以阶段任务书为准。

| 对象.字段 | 当前消费者（路径） | 性质 | 去留与依据 | 后续承接位置 |
|---|---|---|---|---|
| `IntentSpec.goal` | `TaskCompiler._objective`、`context`/摘要/过程记录 | 模型决策 | 删除 IntentSpec 包装；目标文字本身保留为自然语言任务目标 | `dispatch_campaign(task=...)` / 轻量委派 `task` → `AgentTask.objective` |
| `IntentSpec.intent_id` | 仅 `RouteRuntime.wire` 自动生成并随 `pending_intent` 保存，无其它读取 | 模型决策 / 历史数据 | 随 IntentSpec 删除；旧 `pending_intent` 只读忽略 | 无 |
| `IntentSpec.task_relation` | `TaskContextResolver`、`TaskCompiler`、`route_adapter`、摘要 | 模型决策 | 删除分类字段；任务延续通过当前会话上下文、显式派发调用表达 | 会话历史 + 显式工具调用；`AgentTask.task_id` / 轻量指纹承担同一任务判重 |
| `IntentSpec.conversation_action` | `IntentValidator`、`TaskContextResolver`、`_apply_route_decision`（status_query/ask_result/cancel/chat → `answer_only`） | 模型决策 + 控制点 | 分类删除；状态查询、问结果、取消、闲聊由模型遵循用户原话处理；取消控制保留在宿主与会话层 | 取消：`AgentHost.cancel()` / `cancel_campaign()`（`host.py:593/796`）；只讨论不派发：见 §2.3 第 11 条 |
| `IntentSpec.objects`（`ObjectRef.type/label/ref/origin`） | `IntentValidator._references`、`TaskCompiler` 的 `research_scope`、`task_context._merge`、摘要与过程记录 | 模型决策 + 引用核查 | 删除 IntentSpec 包装；已有引用、失效句柄、文件路径的核查仍需要 | `validators/inputs.py`、`input_binding.py`、`ContextResolver`、登记表/科研工作区 |
| `IntentSpec.operations` | `IntentValidator`、`TaskCompiler._kinds`、`AgentRouter` 路由与角色筛选 | 模型决策 | 删除自动操作分类；用户显式指定角色与范围保留 | `dispatch_campaign` 的 `roles`/`agent` 参数、`roles/agents.toml` 角色工具名单；`AgentTask.role` |
| `IntentSpec.subgoals` | `TaskCompiler` → `TaskSpec.subgoals`；影响路由、阶段规则、依赖预检、验收 | 模型决策 + 运行控制（阶段/依赖） | 意图层子目标删除；显式角色任务、输入依赖、阶段要求需改为调用参数或任务状态承载 | `AgentTask`（`objective/goals/input_refs/dependencies/acceptance_criteria`）、派发 `constraints` / `plans`；阶段见 §2.3 第 12 条 |
| `IntentSpec.acceptance_scope` | `TaskCompiler` → `TaskSpec.acceptance_scope`；授权默认额度、家族预算、覆盖率判定 | 运行控制（预算/验收） | 保留语义，脱离 IntentSpec | `authorization.default_scope()` 读取的 `acceptance_scope`、`FamilyBudget`、验收参数；旧保存字典只读 |
| `IntentSpec.acceptance_criteria` | `TaskCompiler` → `TaskSpec.acceptance_criteria`；投影与验收 | 运行控制（验收） | 保留语义 | `AgentTask.acceptance_criteria`、`RolePlan.acceptance_criteria`、`validators/acceptance.py` |
| `IntentSpec.constraints` | `TaskCompiler` → `TaskSpec.constraints`；投影到 `AgentTask.constraints`；与 `task_state.constraints` 合并进 SAR 限制 | 用户要求 / 运行控制 | 保留，来源改为用户原话与派发参数 | `Session.task_state.constraints`（`TaskTool`）、派发 `constraints`、`AgentTask.constraints` |
| `IntentSpec.exclusions` | `TaskCompiler` → `TaskSpec.exclusions`；投影上下文「不做的事」与摘要 | 用户禁止 / 运行控制 | 保留，脱离 IntentSpec | `task_state.constraints` 与 `AgentTask.constraints`（需要阶段内明确承载，当前仅展示与投影） |
| `IntentSpec.inputs` | `TaskCompiler.available_inputs` → 路由/输入绑定/预检 | 真实数据依赖 | 保留 | 派发 `inputs` / `AgentTask.input_refs`、`input_binding.bind_inputs()`、登记表 |
| `IntentSpec.expected_outputs` | `TaskCompiler.required_outputs` → 交付与验收 | 交付要求 | 保留 | 派发 `requested_outputs` / `AgentTask.required_outputs` |
| `IntentSpec.missing_information`、`uncertainties`、`confidence` | 仅摘要/过程记录或协议字段，无控制消费者 | 模型决策 | 随 IntentSpec 删除 | 无 |
| `IntentSpec.clarification_required` | `IntentSpec.needs_clarification`、`TaskCompiler` 报错、`RouteDecision.clarification`、`session.pending_intent` | 模型决策 / 历史数据 | 删除字段包装；澄清对话由模型直接提问，`pending_intent` 只读兼容 | 对话层；旧 `pending_intent` 不批量改写 |
| `IntentSpec.source_message_ids`、`schema_version` | 仅协议序列化与版本检查 | 历史数据 | 随协议删除；旧记录按容错读取处理 | 状态加载兼容层 |

| `TaskSpec.task_id` | 授权记录匹配（`authorization.py:160-161/236-240`）、`campaign_task_id`/`PlanStamp`、报告与事件标签、子会话 `parent_task_id`、领域工具 `_task_id()`、测试 | 运行控制（身份/授权/恢复） | 保留任务身份语义，脱离完整 TaskSpec | 会话级 `campaign_task_id` / `campaign_id`、`AgentTask.task_id` 与 `parent_task_id`、授权记录改为绑定实际调度身份或只读兼容旧规格 |
| `TaskSpec.campaign_id` | 派发给子会话的 `campaign_id`、`event_log.task_tags` | 运行控制 | 保留 | `AgentPlan`/派发上下文或 `AgentTask.campaign_id`；当前字段已存在 |
| `TaskSpec.objective` | `projection` 写入 `AgentTask.background`、摘要、TASK 层 | 任务目标 | 保留为自然语言任务目标 | `AgentTask.background` / `objective`、会话 `task_state.goal` |
| `TaskSpec.roles` | `authorization.family_tools()` 取角色工具（`authorization.py:103-108`）、`AgentRouter`、`projection`、`spawn` 角色范围 | 权限与角色范围 | 保留角色范围语义，不依赖 TaskSpec | `roles/agents.toml` 与 `allowed_tools()`（按会话角色/显式派发角色取名单）、派发 `roles` |
| `TaskSpec.research_scope` | `ContextResolver._entries` 补充可引用对象、`input_binding.prune_task_inputs`、编译器合并 | 引用与输入范围 | 删除 TaskSpec 字段；已有引用来自登记表与输入绑定 | 登记表、`ContextResolver`、派发 `inputs` |
| `TaskSpec.screening_plan` | `domain/screening.py`、`projection` 上下文、摘要、编译器 | 科研状态与策略 | 保留策略记录能力，但 `record_screening_plan` 当前要求 `session.task_spec`（`domain/screening.py:67-77`），需解耦 | `record_screening_plan` 工具与登记表产物（当前已有 artifact 记录），不依附 TaskSpec |
| `TaskSpec.subgoals`（含 `agent/goal/stage/scope/inputs/goal_id`） | `AgentRouter`（角色与前置）、`projection`（目标/输入/验收）、`precheck`、`task_precondition`、`gate`（覆盖与完成记录）、`stages.stage_for`、摘要 | 模型决策 + 运行控制（阶段/依赖/验收） | 任务划分与自动路由删除；显式角色任务、输入依赖、阶段与验收需要迁移 | `AgentTask` + 派发 `agent/task/inputs/requested_outputs/constraints/plans`；`stages.stage_for` 的替代来源见 §2.3 第 12 条；`dispatcher`/`scheduler` 依赖图保留 |
| `TaskSpec.constraints` | `projection`（实际不把 `spec.constraints` 写进子任务，见 `projection.py:413` 注释）、SAR 限制、摘要 | 用户要求 | 保留 | `task_state.constraints`、派发 `constraints`、`AgentTask.constraints` |
| `TaskSpec.exclusions` | `projection` 上下文「不做的事」、摘要、编译器 | 用户禁止 | 保留 | `task_state.constraints` / 派发 `constraints` / `AgentTask.constraints` |
| `TaskSpec.required_inputs` | 仅 `validators/task_precondition.py:45-46` 检查名称是否在 `available_inputs`（warn）；`precheck`/`router` 使用 `required_inputs_for()` 而非该列表 | 运行控制（输入完整性） | 字段可随 TaskSpec 删除；输入完整性由实际输入键与绑定判定 | `validators/precheck.py`、`validators/task_precondition.py`（改用 `AgentTask`/显式输入）、`input_binding.py` |
| `TaskSpec.available_inputs` | `AgentRouter.route`、`input_binding.prune_task_inputs`、`precheck`、`task_precondition` | 真实数据依赖 | 保留输入绑定语义 | 派发 `inputs` / `AgentTask.input_refs` / 登记表绑定 |
| `TaskSpec.required_outputs` | `delivery.check`、`gate`、`projection._claim_outputs`、`projection` 验收、摘要 | 交付与验收 | 保留交付物语义 | `AgentTask.required_outputs`、派发 `requested_outputs`、`output_contract` |
| `TaskSpec.evidence_requirements` | `TaskCompiler.compile` 写入常量（`task_compiler.py:366`）；全仓未发现 `vsagent` 消费者，仅 `tests/test_phase3_acceptance.py:857` 手工构造旧规格 | 运行控制（来源核查） | 可随 TaskSpec 删除；来源与证据核查实际由报告/证据层承担 | `AgentReport.evidence/evidence_refs`、科研证据登记与验收工具 |
| `TaskSpec.acceptance_scope` | `authorization.default_scope()` 算 `max_molecules`（`authorization.py:119-140`）、`budget.configure_from_task()`（`budget.py:294-308`）、`gate`/`coverage` | 运行控制（预算/验收） | 保留语义，脱离 TaskSpec | 授权记录 `scope`、`Session.resource_budget`（`FamilyBudget`）、验收指标参数；旧保存字典只读 |
| `TaskSpec.acceptance_criteria` | `gate`、`coverage`、`projection` 验收条件、`scheduler._settle` 的 `acceptance.check` | 运行控制（验收） | 保留验收语义 | `AgentTask.acceptance_criteria`、`RolePlan.acceptance_criteria`、`validators/acceptance.py` |
| `TaskSpec.approval_points` | 摘要/过程记录展示；实际确认走模板 `approval_points`、权限询问 `DEFAULT_ASK` 与钩子 | 运行控制（确认点） | 可从 TaskSpec 移除；确认点由角色模板与权限层决定 | `roles/templates.py` 的 `approval_points`、`permission.DEFAULT_ASK`、钩子与授权记录 |
| `TaskSpec.status` | `task_precondition`（cancelled/failed 拒绝执行、draft 拒绝执行类工具）、`loop._task_text`、编译器保留 running/blocked | 运行控制（任务状态） | 保留状态语义，脱离 TaskSpec | 会话状态/`campaign_state`/`AgentTask` 状态与取消路径（`host.cancel`、`cancel_campaign`） |
| `TaskSpec.revision` | `authorization.create/allows` 版本比较、`PlanStamp`、`TaskCompiler` 递增、`task_context` 合并 | 运行控制（版本与授权） | 保留版本控制语义，脱离 TaskSpec | 授权记录绑定当前调度版本或会话 `campaign_revision`；旧规格只读 |
| `TaskSpec.schema_version` | `TaskSpec.from_dict` 的 `check_version`；`Session.from_dict` 丢弃 `<6` 旧规格 | 历史数据 | 只做历史读取兼容 | 状态加载层忽略/容错旧 `task_spec`，不批量改写文件 |
| `AgentPlan.task_id` | `task_id_for(plan, role)` 生成子任务号、`campaign_task_id`、预览与报告 | 运行控制（身份/去重） | 计划对象删除后由派发调用生成稳定任务号 | 派发指纹/显式任务号 + `AgentTask.task_id`（轻量委派已有 `task_fingerprint` 机制） |
| `AgentPlan.selected_agents` | `projection` 选角色、预览、进度、`Coordinator` | 模型决策 / 规划 | 删除自动规划结果；显式角色选择保留 | 派发 `roles`/`agent` 参数、`AgentTask.role` |
| `AgentPlan.provided_agents` | 仅 `agent_router.missing_prerequisites` 校验 | 规划中间结果 | 随 AgentPlan 删除 | 无（上游补齐改由显式输入/依赖或预检提示承担） |
| `AgentPlan.dependencies` | `projection` 写入 `AgentTask.dependencies`；`select_roles` 补上游；调度器按 `AgentTask.dependencies` 建图 | 运行控制（依赖调度） | 保留依赖语义，脱离 AgentPlan | `AgentTask.dependencies` + `execution/dependency.py`、`scheduler._feed()` |
| `AgentPlan.parallel_groups` | 仅构造、协议与测试断言；调度器由依赖图决定并发，不读取该字段 | 规划展示 | 可随 AgentPlan 删除 | 调度并发由 `AgentScheduler(max_parallel)` 与依赖图决定 |
| `AgentPlan.unresolved_inputs` | 预览/过程记录、`projection` 上下文「缺的输入」 | 规划提示 | 保留为预检/绑定告警 | `validators/precheck.py`、`input_binding` 的 unbound 列表、派发预览输出 |
| `AgentPlan.approval_points` | 预览/过程记录；路由器从模板计算 | 确认点展示 | 随 AgentPlan 删除展示字段；模板与权限层保留 | `roles/templates.py`、`permission.DEFAULT_ASK` |
| `AgentPlan.rationale` | 仅协议与测试 | 规划展示 | 随 AgentPlan 删除 | 无 |
| `AgentPlan.revision` | 随计划记录任务版本、测试 | 规划展示 | 随 AgentPlan 删除 | 任务版本仅在需要授权的字段保留 |
| `RolePlan.goals` | `projection._goals_for` 补角色目标 | 任务说明 | 保留角色任务说明能力 | 派发 `task`/`plans` 或直接构造 `AgentTask.objective/goals` |
| `RolePlan.acceptance_criteria` | `projection._criteria_for` 补验收条件 | 运行控制（验收） | 保留 | `AgentTask.acceptance_criteria`、`validators/acceptance.py` |
| `RolePlan.objective`、`input_refs`、`required_outputs`、`constraints`、`dependencies`、`parent_task_id` | `projection.project` 投影到 `AgentTask`；当前只在轻量委派构造处出现 | 任务说明 / 依赖 / 交付 | 保留语义，可并入 `AgentTask` 或轻量派发参数 | `AgentTask` 同名字段（已经存在），轻量委派路径继续使用 |

### 2.3 保留控制点与后续承接位置

| 编号 | 控制点 | 当前实现 / 证据 | 后续承接位置（8B 起） | 风险与备注 |
|---|---|---|---|---|
| 1 | 明确系统命令 | `app.py` 命令中枢与 `core/command_registry.py`；`/model`、`/compact` 等不由路由处理 | 原样保留命令层 | 无路由依赖 |
| 2 | 用户指定角色和范围 | `dispatch_campaign` 的 `roles`（只能从计划减，`spawn.py:668`、`select_roles` 自动补上游）与轻量委派 `agent/task/inputs/requested_outputs`（`spawn.py:1101-1200`）；`agents.toml` 角色工具名单 | 保留显式角色与范围参数；轻量委派已经是无路由路径，可作为主要承接；上游补齐改为显式输入依赖或预检提示，不恢复意图分类 | 删除 `AUTO_PREREQUISITES` 自动路由后，缺上游的派发需要给出明确提示；不得把未授权角色自动加入 |
| 3 | 工具参数 | `tools.py` 的 schema 与 `argument_error`；`RouteIntentTool` 同样走参数检查 | 保持 tools 层校验与错误回灌 | 无 |
| 4 | 真实数据依赖 | `input_binding.prune_task_inputs` / `bind_inputs`、`validators/precheck.py`、`AgentTask.dependencies`、`execution/dependency.py`、`scheduler._feed()` | 保留 `AgentTask.input_refs` + 依赖图 + 登记表输入校验；派发 `inputs` 作为来源 | 当前依赖来自 `TaskSpec.subgoals[].inputs` 与 `available_inputs`；删除后需由派发输入/显式依赖直接构建 `AgentTask.dependencies` |
| 5 | 来源和证据核查 | `AgentReport.evidence/evidence_refs`、`research/evidence_registry.py`、科研工作区、`validators/acceptance.py`、领域报告工具；`TaskSpec.evidence_requirements` 无消费者 | 保留现有报告与证据层；验收条件继续读取 `AgentTask.acceptance_criteria` | 删除 `TaskSpec.evidence_requirements` 不改变当前行为（无消费者），但不要把“无检查”误记为“已核查” |
| 6 | 资源预算 | `budget.FamilyBudget`（`Session.resource_budget`）、`scheduler.run()` 的 `task_runs` 预占与结算、`authorization.default_scope()`、`budget.configure_from_task()`（读取 `task_spec.acceptance_scope` 与 `task_spec.resource_budget`） | 预算继续由 `Session.resource_budget` 与授权 `scope` 承载；`configure_from_task` 改为读取授权/会话配置，旧 `task_spec` 仅兼容读取 | `TaskSpec.to_dict/from_dict` 不含 `resource_budget`，但 `budget.configure_from_task` 会读该键；旧夹具 `.probe/vsa5b/restart/sessions/ses_0001.toml` 含此键，`TaskSpec.from_dict` 会用 `reject_unknown` 拒绝。删除 TaskSpec 时需保留容错读取，不要改动旧文件 |
| 7 | 授权与确认 | `authorization.py`（`task_id`/`revision`/`roles`/`acceptance_scope`）、`permission.PermissionPolicy` 与 `DEFAULT_ASK`/`PLAN_DENY`、钩子（`hooks.py`）、`adopt_hypothesis` 的正式授权检查 | 保留授权记录、权限层与钩子；授权绑定从 `task_spec` 改为实际派发身份/角色/版本或兼容旧字典；`allowed_tools` 必须保持默认过滤 | `agents.allowed_tools()` 在 `route_mode == "off"` 时返回 `None`（根会话工具不过滤）；删除路由时如直接删掉该分支，默认必须保留 `orchestrator`/角色名单过滤。`VSA_TOOLSET=full` 作为显式调试开关保留与否需在后续阶段确认 |
| 8 | 调度及取消 | `AgentScheduler.run` 依赖图、并发上限、超时、`host.cancel()`、`host.cancel_campaign()`、`dispatch_campaign` 的确认与预览、`campaign_state.soft_advance` | 保留调度器、派发器、宿主取消与战役状态；直接以 `AgentTask` 列表调度，不依赖 `AgentPlan` | `route_intent` 的 `action=cancel` 当前是调用 `cancel_campaign` 的一个入口；删除后需确认用户中断（Esc/宿主 cancel）与显式取消工具/命令仍覆盖该控制点；`host.cancel` 已自动连带取消战役和子会话 |
| 9 | 会话恢复 | `Session.from_dict` 加载 `task_spec`/`pending_intent`/子会话任务字段；`dispatcher.find` 按任务号复用；`host.load_from_state` 中断归一化；`campaign_task_id/revision` 保存 | 保留会话、子会话任务字段、报告引用与战役状态的保存；旧 `task_spec`/`pending_intent` 只读或忽略，不批量改写状态文件 | `Session.from_dict` 对 `schema_version < 6` 的 `task_spec` 直接丢弃；旧历史中大部分 `task_spec` 为空表；恢复时不能因删除类而抛异常 |
| 10 | 正式状态写入规则 | `TaskTool`（`task_state`）、`HypothesisTool` / `adopt_hypothesis`（授权后正式采纳）、`record_research_decision`、`record_screening_plan`、`write_run`、登记表原子写入；`state/adopt.py` 读 `task_spec.task_id/revision` | 保留正式写入工具及授权检查；任务标识从 `session.task_id`/`campaign_id`/`task_state` 取；`record_screening_plan` 去除对 `session.task_spec` 的硬依赖 | `domain/screening.py:67-77` 当前没有 `task_spec` 就拒绝登记筛选策略；`domain/reporting.py`、`candidate_evaluation.py`、`mechanism_report.py`、`research_decision.py` 的 `_task_id()` 已有 `session.task_id` 兜底，可继续使用 |
| 11 | 明确要求只讨论时不启动实际工作 | 当前路由的 `conversation_action=chat` / `status_query` / `ask_result` 会写 `route_state=answer_only`、`route_blocked_reason`，`spawn.py:573` 检查后拒绝派发；`route_note` 提示模型不要派发；规则层也有直接回答说明 | 不能引入关键词路由或隐藏分类；后续阶段需要把这条约束放在系统规则、模型对用户原话的遵循，以及工具/权限层的确认与拒绝路径上（例如显式派发需确认、授权边界不放宽），并补充离线用例 | 删除 `route_intent` 后该控制点少了机器字段承载；需在 8B+ 明确可执行检查，不能只依赖路由文本 |
| 12 | 阶段规则加载 | `planning/stages.stage_for()` 读取 `session.task_spec["subgoals"][].stage`，决定上下文阶段规则 | 删除 TaskSpec 后由显式任务参数、角色/阶段声明或会话任务状态提供阶段；无阶段时不加载阶段规则 | `planning/context.py` 动态阶段块依赖该函数；不能把阶段推断改成关键词分类 |
| 13 | 交付检查 | `loop._delivery_gate` / `_check_delivery` 读 `_turn_task` 或 `session.task_spec`；`validators/gate.py` 读 `TaskSpec.subgoals/required_outputs/acceptance_criteria/acceptance_scope/status/revision`；子任务侧 `scheduler._settle` 已按 `AgentTask.acceptance_criteria` 检查 | 按 8A 目标去除以 TaskSpec 为前提的根任务交付检查；子任务验收继续走 `AgentTask.acceptance_criteria` 与 `validators/acceptance.py`；若根层仍需核对，改用显式派发要求与已有报告/登记表证据 | `gate` 还依赖完成记录中的 `task_id/revision/goal_id`；删除旧字段后旧完成记录的匹配需只读兼容 |

## 三、全局引用、界面、网页、直接调用与子会话

### 3.1 关键字扫描结果

扫描范围：`vsagent`、`tests`、`tools`、`web`、`viz`（排除 `node_modules`）、`dist/rules`、`vsagent.spec`；排除 `__pycache__` 与 `.pyc`。统计保存在 `.probe/rx8a01/keyword-counts.txt`：

| 关键字 | 命中数 | 主要文件（命中数） |
|---|---:|---|
| `route_intent` | 98 | `execution/loop.py`(29)、`tests/test_route_optional.py`(19)、`tests/test_agent.py`(18)、`tools/eval_autonomy.py`(7)、`planning/route_tool.py`(5)、`tools/eval_intent_parser.py`(4)、`tests/test_vsa7_prompt.py`(4)、`execution/spawn.py`(2)、`dist/rules/agents/principal.md`(1) 等 |
| `route_adapter` / `RouteAdapter` | 42 / 22 | `loop.py`、`tests/test_agent.py`、`tests/test_route_optional.py`、`tools/eval_autonomy.py`、`app.py`、`tests/test_vsa7_prompt.py`；界面只出现在注释中的 `route_adapter.describe` 约定（`widgets/messages_pane.py`、`web/pages/history.js`） |
| `pending_intent` | 18 | `core/models.py`(5)、`execution/loop.py`(5)、`tests/test_agent.py`(6)、`planning/route_adapter.py`(1)、`planning/context_resolver.py`(1) |
| `task_spec` | 142 | `tests/test_agent.py`(59)、`tests/test_route_optional.py`(17)、`loop.py`(14)、`core/models.py`(8)、`tests/test_vsa5a.py`(8)、`tests/test_vsa7_prompt.py`(7)、`execution/spawn.py`(4)、`authorization.py`(3)、`state/adopt.py`、`event_log.py`、`stages.py`、`domain/*`、`budget.py` 等 |
| `route_state` | 27 | `loop.py`(14)、`tests/test_agent.py`(8)、`tests/test_route_optional.py`(4)、`core/models.py`(1) |
| `route_config` | 15 | `tests/test_agent.py`(9)、`app.py`(4)、`roles/agents.py`(1)、`planning/route_adapter.py`(1) |
| `VSA_ROUTE` | 12 | `tests/test_agent.py`(5)、`tests/test_reporting_tools.py`(4)、`core/route_config.py`(1)、`planning/route_adapter.py`(1)、`tests/test_smoke.py`(1) |

动态注册与字符串相关：

- `coretools.build_core_tools()` 在 `allow_agents=True` 时追加 `RouteIntentTool()`（`coretools.py:63-65`）；`app._build_registry()` 始终传 `allow_agents=True`（`app.py:457`）。
- `loop.tool_specs()` 始终 `exclude={"route_intent"}`（`loop.py:2676-2680`）；`_step_tools()` 在 `_route_pending` 时只发 `route_intent`，在 `_route_accepts_call()` 时追加一次（`2682-2691`）；`_validate_tool()` 与 `_execute_tool_once()` 在路由仍可调用时临时把 `route_intent` 加入允许集合（`2564-2568`、`3764-3770`）；收束阶段也临时放行它（`3781-3787`）。
- `roles/agents.py` 的 `allowed_tools()` 用 `route_config.mode(root)` 判断 `off` 时是否跳过过滤（`agents.py:227`）；`roles/agents.toml` 的 `orchestrator` 名单不含 `route_intent`，它由循环层动态加入。
- `dist/rules/agents/principal.md:36` 是规则层唯一直接提到 `route_intent` 的位置（普通模式可选规划、enforce 旧模式首轮解析）。其余 `dist/rules` 文件未命中。
- `vsagent.spec` 未发现路由模块或字符串的显式 hiddenimports / datas 条目；规则目录整体复制（`dist/rules`）。`web/`、`viz/` 未发现 `route_intent`、`task_spec`、`pending_intent`、`route_state` 的业务代码；`web/pages/history.js` 只按 `part.type === "route"` 渲染过程记录。

### 3.2 各入口检查

- **终端界面（Textual）**：`app._build_loop` 注入 `RouteAdapter`；`screens/chat.py`、`widgets/messages_pane.py` 不构造路由、不读写 `task_spec`，只渲染 `PartType.ROUTE`（`widgets/messages_pane.py:69/371` 的 `route_adapter.describe` 仅是格式约定注释）；`PartType.ROUTE` 在 `core/models.py:136-140` 定义，随消息保存，不进入模型上下文。
- **网页端**：读路径从 `state.toml` 加载 `Session`，`web/pages/history.js:653-662` 渲染 `route` Part；写路径只有语料投递和 `_submit_task`，后者经 `host.prompt()` 使用同一根会话循环层，因此路由配置随应用装配生效。`web` 内没有独立的意图解析或路由实现。
- **直接调用**：`debug_tools.py`、`__main__.py` 未命中上述路由关键字；`python -m vsagent.core.agent.domain.<module>` 直接运行领域工具，不经过路由；`tools/eval_autonomy.py` 显式构造四种模式并给子会话传 `route_adapter=None`；`tools/eval_intent_parser.py` 直接测试意图解析规则。
- **子会话**：`app.py:333-340` 传 `route_adapter=None`；`loop._prepare_route` 对 `session.depth > 0` 直接返回；`dispatch_campaign` 在 `session.depth >= 1` 直接拒绝（`spawn.py:569-572`），轻量委派也复用同一入口；`tool_specs` 始终排除 `route_intent`，子会话角色名单来自 `agents.toml`，没有 `route_intent` / `dispatch_campaign`；即使调用也被执行守卫拒绝。注册表实际仍含编排工具（见 §1.1 注释与代码差异），这一点在删除路由与角色过滤时要核对，不能只在注册表层做假设。

### 3.3 保存格式与脱敏样本

- 状态文件（`~/.vsagent/state.toml` 或测试夹具）中 `Session.to_dict()` 会写出 `task_spec`（TOML 表，空时写成 `{}`）与 `pending_intent`（空时写成 `{}`）；`route_note`、`route_intent`、`route_state`、`route_relation`、`route_blocked_reason` 不写入文件，只在内存中每轮重写（`core/models.py:1620-1642`、`1833-1834`）。`PartType.ROUTE` 的文本随消息序列化保留，属于历史展示数据。
- `TaskSpec.to_dict()` 当前字段：`schema_version`、`task_id`、`campaign_id`、`objective`、`roles`、`research_scope`、`screening_plan`、`subgoals`、`constraints`、`exclusions`、`required_inputs`、`available_inputs`、`required_outputs`、`evidence_requirements`、`acceptance_scope`、`acceptance_criteria`、`approval_points`、`status`、`revision`。
- `IntentSpec.to_dict()` 当前字段：`schema_version`、`intent_id`、`task_relation`、`conversation_action`、`goal`、`objects`、`operations`、`subgoals`、`acceptance_scope`、`acceptance_criteria`、`constraints`、`exclusions`、`inputs`、`expected_outputs`、`missing_information`、`clarification_required`、`confidence`、`uncertainties`、`source_message_ids`。
- 脱敏样本：由当前代码生成的完整结构保存在 `.probe/rx8a01/sample_forms.json`（含示例 `task_spec`、`pending_intent` 与持久化/内存字段清单，全部为合成内容）；测试内联夹具示例见 `tests/test_agent.py:34260-34360` 的 `pending_intent`/`TaskSpec` 构造。工作树已有合成历史夹具：`.probe/vsa5b/restart/sessions/ses_0001.toml` 的 `task_spec` 只有 `task_id`、`revision` 与 `resource_budget.limits.molecules`；`.probe/web-state/sessions/ses_0001.toml`、`.probe/subagent_ui/sessions/*.toml` 的 `task_spec`/`pending_intent` 为空表。共 119 个 `.probe` TOML 文件包含 `task_spec` 字样，未发现包含 `subgoals` 的旧规格样本。
- 兼容注意：`Session.from_dict` 对 `schema_version < 6` 的 `task_spec` 直接丢弃；`TaskSpec.from_dict` 的 `reject_unknown` 不接受 `resource_budget`，而 `budget.configure_from_task()` 会从 `task_spec` 读取该键。已有夹具中出现的 `resource_budget` 属于这一不一致，删除 TaskSpec 后需保留只读容错，不能批量改写用户状态文件。

## 四、测试基线与失败项

本阶段未改生产代码，按任务书执行四项基线命令，均使用仓库 `.venv/bin/python`，输出保存在 `.probe/rx8a01/`：

| 命令 | 退出码 | 实测结果 | 证据文件 |
|---|---:|---|---|
| `.venv/bin/python tests/test_agent.py --list` | 0 | 列出 210 个组（210 行组名），与第七阶段 7C 记录一致 | `test_agent_list.txt` |
| `.venv/bin/python tools/check_all.py --list` | 0 | 列出 11 条判据：agent、compute、smoke、agents、toolset、descriptions、toolsdoc、prefix、webapi、style、repo | `check_all_list.txt` |
| `.venv/bin/python tests/test_route_optional.py` | 0 | `route optional: 60 checks passed`；覆盖 direct、optional_once、bad_reference、old_task_gate、unauthorized、restore、continue_contract、continue_scope、off_mode、reject_result、two_tasks、legacy_enforce | `route_optional.out` |
| `.venv/bin/python tests/test_agent.py --only route-intent` | 0 | `通过 20 项检查`；覆盖意图工具首步、完成后收回、失效引用重试、逐字重复失败、重试耗尽写 pending_intent 并拦派发等 | `route_intent.out` |

补充：

- `tests/test_route_optional.py` 的 `BASE` 固定为 `.probe/route_optional`（脚本原有隔离目录），直接运行会复用该目录；`tests/test_agent.py` 的 `WORKSPACE_FIXTURE` 为 `.probe/workspace_fixture`。本阶段未修改这些脚本，额外日志独立写入 `.probe/rx8a01/`。
- `tests/test_agent.py:29` 与 `tests/test_smoke.py:20` 默认设置 `VSA_ROUTE=off`；路由相关用例在用例内部显式构造 `RouteAdapter(mode=...)` 或临时设置环境变量，因此基线运行不代表全量判据都走 `shadow`。
- 复用第七阶段同版本全量记录（`docs/autonomy/VSAgent-07-review.md` 7C）：`tools/check_all.py` 11 条判据全部通过，agent 6554 项、compute 39 项、smoke 7516 项，agents/toolset/descriptions/toolsdoc/prefix/webapi/style/repo 均通过；与本阶段工作树相比没有生产代码变化。
- 已知不稳定项：第七阶段记录界面滚动（`scroll-anchor`）与后台作业（`jobs`）组出现过偶发时序失败，单独复跑通过，最终全量运行通过；本阶段只运行上述四项，未触发这类失败。本阶段真实失败项为 0。

## 五、风险、限制与遗留

1. **路由配置读取时机与说明不一致**：`route_config.py` 说明每次调用重读文件并立即在下一轮生效，应用路径实际在 `_build_loop` 中读取一次，`AgentHost.loop_for()` 缓存循环层。已有会话修改 `route.toml` 后需要重建循环层或重启；删除路由配置前需确认是否保留该行为。
2. **`off` 模式默认放宽根会话工具过滤**：`agents.allowed_tools()` 在 `route_mode == "off"` 时返回 `None`，根会话拿到全部已注册工具；`shadow` / `enforce` 才按 `orchestrator` 档过滤。去除路由时若直接删除该判断分支，必须保持默认的 `orchestrator`/角色名单过滤，不得继承 `off` 的放宽结果；`VSA_TOOLSET=full` 是另一个显式调试开关。
3. **`TaskSpec` 与 `resource_budget` 不一致**：`budget.configure_from_task()` 读取 `task_spec.acceptance_scope` 与 `task_spec.resource_budget`，但 `TaskSpec.to_dict/from_dict` 不含 `resource_budget`，`reject_unknown` 会拒绝该键；已有 `.probe/vsa5b/restart` 夹具包含该键。删除 TaskSpec 时需要保留对旧字典的容错读取，并避免批量改写旧状态文件。
4. **路由专用步骤的边界**：`route_intent` 字段不合法时返回 `ToolResult(failed=True)`，不增加 `_route_attempts`；`route_only` 步骤不计入 `max_steps`，只靠逐字重复失败缓存和模型停止收敛。本阶段记录现状，未修改行为。
5. **需要解耦的 TaskSpec 依赖**：`record_screening_plan` 要求会话存在 `task_spec`（`domain/screening.py:67-77`）；`planning/stages.stage_for()` 从 `task_spec.subgoals[].stage` 取阶段；`authorization.py` 依赖 `task_spec.task_id/revision/roles/acceptance_scope`；`budget.configure_from_task()` 依赖 `task_spec.acceptance_scope/resource_budget`；`gate.py`、`loop._delivery_gate` / `_check_delivery`、`event_log.task_tags`、多个领域工具的 `_task_id()` 与 `state/adopt.py` 也读取 `task_spec`。这些位置在 §2.3 已逐项给出承接位置，后续阶段需补回归判据。
6. **未被消费的字段与状态**：`TaskSpec.evidence_requirements` 只在编译器写入常量与测试夹具出现，未发现 `vsagent` 消费者；`TaskSpec.required_inputs` 只在 `task_precondition` 产生 warn，`precheck`/`router` 实际使用 `required_inputs_for()`；`AgentPlan.parallel_groups` 未被调度器读取；`loop._turn_plan` 只写入未读取。这些可作为删除或保留的核查依据。
7. **注释与代码不一致**：`app._build_loop` 注释称子会话注册表不注册编排工具，实际 `_build_registry()` 始终 `allow_agents=True` 且注册表共享；子会话的约束依赖 `tool_specs` 过滤、角色工具名单与执行守卫。后续删除路由时不能假设注册表层面已隔离。
8. **只讨论与取消的机器承载**：当前 `conversation_action` 的 `chat/status_query/ask_result/cancel` 会写入 `route_state`/`route_blocked_reason`，其中 `cancel` 调用 `spawner.cancel_campaign`；删除意图分类后需要保留“只讨论不启动实际工作”的可执行检查与取消入口（`host.cancel()`/`cancel_campaign()`、显式命令或工具确认），不能仅依赖提示文本或新增关键词分类。
9. **历史数据稀疏**：`.probe` 中的 `task_spec` 除一个含 `resource_budget` 的最小夹具外均为空表，没有发现带 `subgoals` 的旧规格样本；未读取真实用户状态与凭据。旧 `task_spec`/`pending_intent` 的读取兼容需要以代码路径与合成样本验证。
10. **验证范围**：本阶段按任务书只跑列出的四项基线命令并复用第七阶段全量记录，没有重新跑全量 `check_all.py`、`test_smoke.py` 或真实模型/外部网络任务；`test_route_optional.py` 与 `test_agent.py` 使用固定 `.probe` 输出目录，但均为隔离测试夹具，不触及真实会话。

## 六、验收核对与回执

| 验收项 | 证据 | 结果 |
|---|---|---|
| 报告中包含入口到交付的调用链 | §1.1、§1.4（终端、网页、子会话、测试入口；route_intent → RouteAdapter → TaskCompiler → AgentRouter → dispatch_campaign → Coordinator/projection/scheduler/dispatcher → host.spawn → 收尾） | 通过 |
| 字段去留表 | §2.1、§2.2（IntentSpec/ObjectRef/TaskSpec/AgentPlan/RolePlan 全字段，含消费者与承接位置） | 通过 |
| 测试基线和真实失败项 | §4（四项命令的退出码、项数与证据文件；复用 7C 全量记录；真实失败 0；已知偶发项已注明） | 通过 |
| 每个需要保留的控制点都有后续承接位置 | §2.3 第 1-13 项（命令、角色范围、工具参数、数据依赖、证据、预算、授权、调度与取消、恢复、正式状态写入、只讨论、阶段规则、交付检查） | 通过 |
| 该阶段不改生产代码 | 除本文件外无生产代码修改；临时数据仅在 `.probe/rx8a01/` 与测试脚本自身的 `.probe/route_optional` 目录；工作树原有修改完整保留 | 通过 |

回执：本阶段通过，无阻塞。已暂停在 8A，等待下一阶段指令。

---

# RX-8B-01 阶段实施记录

阶段：8B（首轮直接交给 Principal）
结论：通过。
工作目录：`/data2/work/zzq/project/VSAgent`
基线：接 8A 回执（工作树原有未提交改动保留）；本阶段独立临时目录 `.probe/rx8b01/`，修改前快照 `status-before.txt`、`diffstat-before.txt`、`original/`。
未执行提交、推送、重置、全局 Git 配置修改、真实付费任务或外部网络请求。

## 一、两项事实核对

### 1. 没有独立分类模型

8A 已确认 `route_intent` 是主会话循环内的一次工具调用，不是循环外的独立模型请求。本阶段实测同样成立：

- 改造前首轮：强制模式首轮工具清单只有 `route_intent`，模型调用后下一步才拿到业务工具；普通模式首轮把业务工具与 `route_intent` 同时发给模型。
- 改造后：普通模式首轮直接发角色授权业务工具；脚本直接返回文字时只发生 1 次模型请求；读取报告时发生 2 次模型请求（一次业务 `read_report` 往返加一次答复），没有额外的分类请求或路由格式提示。
- `tests/test_principal_entry.py` 的 `_four_configs`、`_direct_and_report` 与 `_discussion_and_history` 都统计了 `server.requests` 与工具 Part；正常工具返回后的继续生成没有被记作重试。

### 2. None、空集合与明确许可集合的语义

`vsagent/core/agent/roles/agents.py:allowed_tools` 的返回值语义：

- `None`：不过滤，保留给显式调试开关 `VSA_TOOLSET=full`。
- 空元组：当前名单没有任何工具（配置或角色名单为空时）。
- 明确许可集合：按角色名单或基础档口径过滤后的工具名。

本阶段删除了 `route_mode(root) == "off"` 时根无角色会话返回 `None` 的分支。默认行为保持受限：根无角色会话取 `orchestrator` 档；专业角色取自己的名单；无角色子会话取 `worker` 档；未知角色调用 `role_tools` 使用默认 `worker` 档，不返回 `None`。`VSA_TOOLSET=full` 仍是显式调试出口。`tests/test_principal_entry.py::_four_configs` 对无配置、shadow、enforce、off 四组使用隔离项目 `.vsagent/route.toml` 与 `VSA_ROUTE`，实测首轮工具集合完全一致（`['read', 'task']`，不含 `bash`、`route_intent`）；受限调研角色首轮为 `['save_report', 'read_report']`；伪造 `route_intent` 走未知工具失败，执行端拒绝清单外 `bash`。

## 二、修改、删除与无须改动清单

| 文件 | 处理 | 符号与行为依据 |
|---|---|---|
| `vsagent/app.py` | 修改 | 删除 `RouteAdapter`、`route_config_load` 导入；`_build_loop` 不再读取 `route_config_load(self.root)`，不再传 `route_adapter`；保留 `provider`、`policy`、`hooks`、`ledger`、`memory`、`viewer`、`spawner`、`workspace`、`validator_mode`、`max_steps`、`sar_mode` 参数。更新关于注册表按根/子 agent 两份的旧注释为当前共享注册表加过滤的事实。 |
| `vsagent/core/route_config.py` | 删除 | 活动入口不再读取路由模式；删除后全仓无 Python 导入者。旧 `.vsagent/route.toml` 留在磁盘不做修改，读取它的代码路径已不存在。 |
| `vsagent/core/agent/planning/route_adapter.py` | 删除 | 仅服务旧路由入口；删除后无生产代码导入者，`tests/test_principal_entry.py` 已取代入口测试。 |
| `vsagent/core/agent/roles/agents.py` | 修改 | 删除 `route_config.mode as route_mode` 导入与 `allowed_tools` 中 `route_mode(root) == "off"` 返回 `None` 的分支；更新文档说明 `None` 只来自 `VSA_TOOLSET=full`；未知角色保持默认 `worker` 档，不退回全量工具。 |
| `vsagent/core/agent/coretools.py` | 修改 | 删除 `RouteIntentTool` 导入与 `build_core_tools()` 中注册；常驻工具由 22 个变为 21 个。 |
| `vsagent/core/agent/tools.py` | 修改 | 删除 `Tool.route_argument` 类属性、`Tool.execute` 的 `route` 参数与运行时注入项；保留参数 schema 校验、未知工具拒绝、权限与重试限制。 |
| `vsagent/core/agent/execution/loop.py` | 修改 | 删除 `route_adapter` 构造参数与属性、`ROUTE_NUDGES`/`ROUTE_INTENT_ATTEMPTS`/`ROUTE_FIRST_INSTRUCTION`、`intent` 与 `render_intent`/`describe_route` 导入；删除 `_prepare_route`、`_route_accepts_call`、`_note_route_decision`、`_apply_route_decision`、`_handle_route_error`、`_fallback_to_current`、`_note_task_change`、`_route_enabled`、`_intent_text`、`_turn_plan`、`_turn_hint` 及 `_route_pending/_route_optional/_route_runtime/_route_nudges/_route_attempts/_route_last_error`；`stream_reply` 保留每轮 `_note_pending_reply` 一次并把调用移到 `_open_turn_record` 之后；`tool_specs` 去掉 `exclude={"route_intent"}`，`_step_tools` 只保留最后一步不发工具；`_run_steps` 去掉分类提示、首轮独占/附加工具、漏调提醒、路由重试与 `route_only` 特殊计数；`_execute_tool_once` 去掉路由工具首轮守卫、临时白名单和收束豁免，移除工具走现有 `registry.get() is None` 未知工具路径；`Tool.execute` 不再传 `route`；`_note_delivery` 与 `_delivery_gate` 去掉 `_route_enabled` 分支，保留 `_turn_task` 与旧 `task_spec` 兜底到后续阶段处理。附件绑定仍在 `host.prompt`/`resolve_file_refs`，历史消息、确认恢复 `resume_pending` 与取消 `cancel`/`host.cancel_campaign` 均保留。 |
| `vsagent/core/agent/execution/spawn.py` | 修改 | 仅更新旧路由专用文案：`task_patch.add_inputs` 不再写「键同 route_intent 的 inputs」；无任务规格时提示改用 `agent` 与 `task` 轻量委派。保留 `route_blocked_reason` 旧字段的拒绝检查与 `route_relation` 旧字段读取，不因删除路由放开执行；确认、授权、预算、调度逻辑未改。 |
| `vsagent/core/agent/domain/screening.py` | 修改 | 无任务规格的错误文案去掉「先 route_intent 再派发」；其余筛选策略逻辑未改。 |
| `vsagent/core/models.py`、`vsagent/widgets/messages_pane.py`、`web/pages/history.js` | 修改 | 仅更新仍指向已删除 `route_adapter.describe` 的注释；`Session.route_*` 与 `pending_intent` 字段保留用于历史只读兼容，不写迁移、不批量改写状态文件。 |
| `tests/test_route_optional.py` | 删除并迁移 | 原 60 项路由模式测试迁移到 `tests/test_principal_entry.py`；删除旧脚本，避免旧入口继续被检查调用。 |
| `tests/test_principal_entry.py` | 新增 | 76 项检查：四种配置首轮工具一致、直接回答、读取已保存报告、同会话追问、旧 `pending_intent`/失败路由历史不触发动作、旧历史 Part 不重放、只讨论方案无执行、受限角色越权/未知工具/重复移除工具拒绝、专业子会话受限。 |
| `tests/test_agent.py` | 修改 | `GROUPS` 移除 `route`（`check_route`）与 `SERVER_GROUPS` 移除 `route-intent`（`check_route_intent`）；`route-config` 改写为 `principal-entry`（10 项：四种旧配置/环境不改工具、未知角色 worker 受限、旧配置不改写、full 档例外、常驻工具无 route_intent）；`check_state_plan` 删除依赖已删 `RouteAdapter` 的预检重复片段；`check_core_tools_profile` 常驻工具数 22→21；为旧自定义工具夹具增加测试壳 `_legacy_allowed_tools`（仅无角色根会话不过滤，`check_principal_entry` 内恢复原始函数以验证真实过滤），`check_subagent`/`check_subagent_ui` 内临时关闭调试档并恢复；`permission-in-loop` 中需要 `bash` 的三处会话改为有 `worker` 档能力的子会话夹具，其余断言未删。`check_route`/`check_route_intent` 函数体已不在检查入口，留待 8E 清理。 |
| `tests/test_vsa7_prompt.py` | 修改 | 删除 `RouteAdapter`/`RouteIntentTool` 导入与 `route_adapter` 参数；原普通/强制模式用例改为验证旧 `route.toml` 与 `VSA_ROUTE=enforce` 不再加入 `route_intent`、不产生 ROUTE 记录、不创建任务规格。提示词一致性测试对 principal 规则中残留的 `route_intent` 单列待 8F 处理。 |
| `tools/eval_autonomy.py` | 修改（最小） | 删除 `RouteAdapter` 导入与构造参数、`loop.route_adapter` 赋值；旧四种评测模式脚本与指标尚未按新入口迁移，列入 8E。`tests/test_eval_autonomy.py` 27 项仍通过导入与负例检查。 |
| `docs/tools.md` | 修改（生成物） | 重新运行 `tools/gen_tools_doc.py`，工具数 79→78，常驻 21 个；`check_tools_doc.py` 通过。 |
| `vsagent/core/agent/planning/route_tool.py`、`intent.py`、`intent_summary.py`、`intent_validator.py`、`decision.py`、`intent_prompt.py` | 无须在本阶段删除 | 已移除入口调用；它们仍分别被 `tools/eval_intent_parser.py`、`tools/eval_intent.py`、旧测试组或 `spawn.py`/`task_context.py` 引用，按任务书列入 8C 至 8E 清理。`route_tool.RouteIntentTool` 不再注册进任何产品注册表。 |
| `dist/rules/agents/principal.md` | 不改（8F） | 第 36 行仍提到「按需调用 `route_intent`」；本阶段不写新提示词，不恢复路由；旧规则文字与当前工具清单存在冲突，已列入 8F。`dist/rules` 无其它路由相关引用。 |

## 三、8A route-intent 组 20 项行为映射

| 原检查组 # | 8A 断言行为 | 8B 处理 | 依据 / 新覆盖 |
|---:|---|---|---|
| 1 | 缺 ref 的 ObjectRef 校验 | 移除入口覆盖 | 意图入口删除；模块保留待 8C/8E；新入口不解析 ObjectRef。 |
| 2 | 意图一次、答复一次：2 次请求 | 替换 | `_direct_and_report`：直接回答 1 次请求；读报告为业务工具往返+答复 2 次请求；无分类请求。 |
| 3 | 第一步只发 route_intent | 移除并反向验证 | 四配置首轮工具 exact `['read','task']`，不含 `route_intent`。 |
| 4 | 意图完成后收回工具 | 移除 | `route_intent` 从未进入首轮工具；后续步骤工具清单不变，无动态收回。 |
| 5 | 任务规格写回会话 | 移除 | 直接回答、读报告、追问均 `task_spec is None`；旧历史 `task_spec` 仅只读保留。 |
| 6 | 任务号由编译产生 | 移除 | 新入口不生成任务号；轻量委派沿用既有任务号/指纹逻辑。 |
| 7 | 意图摘要进 TASK 层 | 移除 | 不再写 `session.route_intent` 或 `ROUTE` Part；旧历史 ROUTE 仍可在界面/网页查看。 |
| 8 | 意图工具正常完成 | 移除并反向验证 | 注册表无 `route_intent`；伪造调用返回 `unknown tool: route_intent` 且失败。 |
| 9 | 工具结果写给模型看 | 移除 | 无路由工具结果；业务工具（如 `read_report`）结果照常回灌。 |
| 10 | 过程记录写一块 | 移除 | 新轮次不生成 ROUTE Part；历史 ROUTE 不进入模型指令。 |
| 11 | 禁止项进过程记录 | 移除 | 新轮次无路由过程记录；任务状态约束仍走既有 `task` 工具。 |
| 12 | 漏调只提醒一次（3 次请求） | 移除 | 直接回答 1 次请求；无漏调提醒。 |
| 13 | 提醒那步仍只发意图工具 | 移除 | 首轮即业务工具清单。 |
| 14 | 补调意图后任务编译 | 移除 | 不再有 route_intent 补调路径。 |
| 15 | 失效引用后可再调 route_intent（3 次） | 移除 | 旧历史失效路由结果不重放、不重试；`pending_intent` 保持不变。 |
| 16 | 失效引用重试提示 | 移除 | 不再生成路由重试提示。 |
| 17 | 逐字重复失败缓存 | 移除路由专用部分 | 通用重复调用抑制仍在（非路由工具）；重复调用已移除工具走未知工具失败路径。 |
| 18 | 改用有效引用后写回任务 | 移除 | 新入口不写任务规格。 |
| 19 | 两次不同 payload 消耗重试 | 移除 | 无路由重试计数。 |
| 20 | 重试耗尽写 pending_intent 并拦派发 | 替换为兼容验证 | 旧 `pending_intent` 只读保留、不改写、不触发派发或重试；旧 `route_blocked_reason` 检查保留在 `spawn.py`。 |

## 四、验收场景与实测证据

| 场景 | 实测结果 |
|---|---|
| 未配置、shadow、enforce、off | `tests/test_principal_entry.py::_four_configs`：隔离项目 `.vsagent/route.toml` + `VSA_ROUTE` 覆盖；四组首轮工具均为 `['read', 'task']`（registry 内有 `bash`，按角色过滤后不可见），无 `route_intent`；均 1 次模型请求、无工具调用、无 ROUTE 记录、无 task_spec、无 route.* / intent.hint 事件；旧 route.toml 字节不变。 |
| 新根会话、同一会话追问、专业子会话 | `_direct_and_report`：直接回答 1 次请求；首轮工具含 `read_report`；读取报告 `read_report` COMPLETED 返回标题与正文，请求 2 次（业务工具往返+答复），登记表条目数不变；同会话追问 1 次请求且无额外工具。`_subagent_and_duplicate_removed`：调研子会话首轮工具 `['save_report', 'read_report']`，看不到 `read`/`bash`/`route_intent`，重复两次伪造 `route_intent` 均失败且无状态写入。 |
| “只讨论方案，不运行” | `_discussion_and_history`：预设文本回复，1 次请求；首轮工具 `['read','write','task']` 可见但实际工具调用 0；无新 ROUTE Part、无 task_spec、旧 pending_intent/route_state/route_blocked_reason 未改写、旧历史 route_intent 工具结果保持 FAILED 未重放、登记表条目数不变、未生成标记文件；无路由事件。离线预设回复只证明控制流，未测量真实模型对自然语言意愿的理解。 |
| “读取上一份报告” | `_direct_and_report`：首轮工具含 `read_report` 且无 `route_intent`；业务工具调用完成并读出报告正文；无路由过程记录；登记表不新增；无任务规格。 |
| 越权工具、失效确认、重复调用已移除工具 | 受限调研角色首轮 `['save_report','read_report']`；伪造 `route_intent` 走 `unknown tool: route_intent` 拒绝；重复两次均失败且不写任务/意图/登记表/路由记录；执行端调用清单外 `bash` 返回「这个角色没有装配 bash」，越权文件未生成；`permission-in-loop` 24 项覆盖 Plan 拒绝、默认询问允许、会话全放行、用户拒绝、越界询问/拒绝、等待时中断、无人订阅即拒绝；`authorization-in-loop` 21 项通过，授权失效/版本与恢复路径保持有效。 |
| 旧 enforce 配置启动 | `_four_configs` 与 `tests/test_vsa7_prompt.py::_principal_entry_ignores_old_route_config`：旧 `route.toml` 的 enforce 与 `VSA_ROUTE=enforce` 不再加入 `route_intent`、不强制首轮意图、不生成 ROUTE 过程记录；首轮业务工具照常可见。 |

## 五、测试命令、退出码与执行数

均以仓库 `.venv/bin/python` 运行；涉及 bash 精确输出的组在 `env -u LD_LIBRARY_PATH` 下运行，避免本环境注入的 `libtinfo` 启动警告进入命令输出（该警告来自运行壳，非被测代码）。

| 命令 | 退出码 | 实际结果 | 证据文件 |
|---|---:|---|---|
| `.venv/bin/python tests/test_agent.py --list` | 0 | 修改前 210 个组；修改后 208 个组（移除 `route`、`route-intent`，`route-config` 改为 `principal-entry`） | `test_agent_list_before.txt`、`test_agent_list_final.out` |
| `.venv/bin/python tools/check_all.py --list` | 0 | 列出 11 条判据 | `check_all_list.out` |
| `.venv/bin/python tests/test_principal_entry.py` | 0 | `principal entry: 76 checks passed` | `principal_entry_final.out` |
| `.venv/bin/python tests/test_agent.py --only permission-in-loop` | 0 | 通过 24 项检查 | `group_permission-in-loop_final.out` |
| `.venv/bin/python tests/test_agent.py --only principal-entry` | 0 | 通过 10 项检查 | `group_principal-entry_final.out` |
| `.venv/bin/python tests/test_agent.py --only permission` | 0 | 通过 156 项检查 | `group_permission_final.out` |
| `.venv/bin/python tests/test_agent.py --only plan-deny` | 0 | 通过 17 项检查 | `group_plan-deny_final.out` |
| `.venv/bin/python tests/test_agent.py --only core-tools-profile` | 0 | 通过 32 项检查（含常驻工具 21 个） | `group_core-tools-profile_final.out` |
| `.venv/bin/python tests/test_agent.py --only subagent` | 0 | 通过 143 项检查 | `group_subagent_final.out` |
| `.venv/bin/python tests/test_agent.py --only loop` | 0 | 通过 284 项检查 | `group_loop_final.out` |
| `.venv/bin/python tests/test_agent.py --only tool-family-loop` | 0 | 通过 8 项检查 | `group_tool-family-loop_final.out` |
| `.venv/bin/python tests/test_agent.py --only authorization-in-loop` | 0 | 通过 21 项检查 | `group_authorization-in-loop_final.out` |
| `.venv/bin/python tests/test_agent.py --only hooks-in-loop` | 0 | 通过 20 项检查 | `group_hooks-in-loop_final.out` |
| `.venv/bin/python tests/test_agent.py`（全量，第二次） | 0 | 通过 6462 项检查；第一次全量止于既有偶发 `jobs` 时序组，单独复跑 `--only jobs` 通过后全量通过 | `test_agent_full_after.out`、`group_jobs.out` |
| `.venv/bin/python tests/test_reporting_tools.py` | 0 | 通过 275 项检查 | `reporting_tools.out` |
| `.venv/bin/python tests/test_vsa7_prompt.py` | 0 | 阶段 7 独立离线检查通过 53 项（路由模式改为普通入口与旧配置忽略断言） | `vsa7_prompt.out` |
| `.venv/bin/python tests/test_eval_autonomy.py` | 0 | 通过 27 项 | `test_eval_autonomy.out` |
| `.venv/bin/python tools/check_agents.py` | 0 | 角色/模板/工具名单与额度全部通过；常驻 21 个 | `check_agents.out` |
| `.venv/bin/python tools/check_toolset.py` | 0 | orchestrator 8588/8600、worker 5058/5300、worker_ro 1674/5300；不分档 78 个 | `check_toolset.out` |
| `.venv/bin/python tools/check_tool_descriptions.py` | 0 | 全部通过 | `check_tool_descriptions.out` |
| `.venv/bin/python tools/gen_tools_doc.py` + `check_tools_doc.py` | 0 | 生成 78 个工具、1634 行；逐字节比对通过 | `check_tools_doc.out` |
| `.venv/bin/python tools/check_prefix.py` | 0 | 前缀预算与点名工具校验通过 | `check_prefix.out` |
| `.venv/bin/python tools/check_style.py` | 0 | 样式判据通过 | `check_style.out` |
| `.venv/bin/python tools/check_web_api.py` | 0 | 157 条全部通过 | `check_web_api.out` |
| `GIT_CONFIG_COUNT=1 ... .venv/bin/python tools/check_repo.py` | 0 | 扫描 391 个文件全部通过（Git 所有权通过临时环境覆盖，未改全局配置） | `check_repo.out` |
| `.venv/bin/python tests/test_smoke.py` | 1 | 未作为本阶段门禁；首次进入界面状态栏用例即因本环境 Git 所有权/长路径渲染断言失败（`补进分支之后左端同时写着路径与分支`），未触及本阶段改动代码，未修改该用例 | `test_smoke.out` |

## 六、风险、未测项与后续阶段依赖

1. **TaskSpec 与 AgentPlan 尚未移除**：`spawn.py` 旧多角色派发分支仍要求 `session.task_spec`；新会话已无创建任务规格的入口，因此只能走 `agent`/`task` 轻量委派，旧多角色路径仅对历史遗留规格可用。`record_screening_plan`、`stages.stage_for`、`gate`、授权、预算、多个领域工具的 `_task_id()` 仍读取 `task_spec`；按任务书留到 8C/8D/8E。
2. **旧字段只读兼容**：`Session.route_note/route_intent/route_state/route_relation/route_blocked_reason/pending_intent/task_spec` 与 `PartType.ROUTE` 未改保存格式；新流程不再写入路由字段，旧 `pending_intent` 不触发分类/重试/派发，旧 `route_blocked_reason` 的派发拒绝检查保留。8D 再处理清理与恢复语义。
3. **仍被引用的旧模块**：`planning/route_tool.py`、`intent.py`、`intent_summary.py`、`intent_validator.py`、`decision.py`、`intent_prompt.py` 为本阶段按“其他仍被引用的对象列入 8C 至 8E 清理”暂留；`tools/eval_intent_parser.py`、`tools/eval_intent.py` 继续引用其中模块，`tools/eval_autonomy.py` 仅做构造参数最小修正，旧四模式脚本未迁移，8E 处理。`tests/test_agent.py` 中 `check_route`/`check_route_intent` 函数体已退出 `GROUPS`/`SERVER_GROUPS`，函数体与局部旧导入待 8E 清理。
4. **提示词冲突（8F）**：`dist/rules/agents/principal.md:36` 仍写「按需调用 `route_intent`」；按任务书不改规则，不恢复路由。旧测试 `tests/test_vsa7_prompt.py` 将 `route_intent` 列为待 8F 清理的已知提示词冲突。
5. **测试壳兼容与运行环境**：`tests/test_agent.py` 为绝大多数非路由旧夹具保留旧 `VSA_ROUTE=off` 的根无角色不过滤效果（`_legacy_allowed_tools`），`principal-entry` 组恢复真实过滤验证；该兼容层只存在测试文件，未进入产品代码。`tests/test_smoke.py` 未通过本环境既有状态栏分支渲染断言，需在后续界面回归中单独排查；`test_agent.py` 第一次全量遇到已知 `jobs` 时序偶发失败，复跑通过。
6. **未测项**：未接真实模型，不宣称模型已理解自然语言“只讨论”的意图；未跑真实外部网络、付费计算或真实用户会话；`tools/eval_autonomy.py` 的完整评测未运行，`tests/test_compute.py` 本阶段未改动计算层故未复跑。

## 七、回执

RX-8B-01 通过。核心入口已取消首轮强制/可选路由与 `route_intent` 注册，Principal 首轮直接按角色授权工具列表进入普通循环；旧路由配置与历史状态不再激活旧流程，权限默认过滤保持受限。详细证据见本节表格与 `.probe/rx8b01/`。

# RX-8C-01 阶段实施记录

## 一、接续核对与范围

- 先读 `docs/autonomy/VSAgent-08-review.md` 的 8A §2.2、§2.3 与 8B §五至七，核对 8B 回执与当前工作树。8B 后新会话首轮直接进入正常循环，不生成 `task_spec`；旧多角色分支仍只在 `session.task_spec` 存在时进入。
- 执行前已记录 `git status --short`、`git diff --stat` 与相关符号计数，保存在 `.probe/rx8c01/status-before.txt`、`diffstat-before.txt`、`symbol-counts.txt`。原工作树中已有的 8B 修改与未跟踪测试/工具文件保持不动。
- 核对时没有发现其他执行者正在处理 RX-8C-01；没有调用其他代理。
- 本阶段只改直接依赖：委派入口、执行身份、任务投影/协调器、校验器、授权与预算读取、领域工具的运行编号读取、旧规划对象及其定义/导出，以及直接引用这些对象的测试与工具脚本。未修改提示词与角色规则（留 8F）。

## 二、修改、删除与无须改动

### 2.1 核心调用链

| 旧消费者 | 替代来源 | 文件与符号 | 回归证据 | 剩余依赖 |
|---|---|---|---|---|
| 轻量委派构造 `AgentPlan`、`RolePlan`，经 `Coordinator.run(plan, ...)` 投影 | `Delegation` 直接构造 `AgentTask`；每次工具调用以可持久化的 Part 标识（`session.id/message.id/part.id`）生成运行编号与战役号；内容指纹只生成逻辑编号 | `vsagent/core/agent/execution/projection.py`：`Delegation`、`invocation_task_id`、`campaign_id_for`、`logical_task_id`、`task_fingerprint`；`execution/spawn.py`：`_light_delegation`、`_existing_delegation`、`_delegation_result` | `tests/test_delegation_identity.py` 50 项；`test_agent.py --only scheduler` 60 项；全量 `test_agent.py` 5679 项 | 无 |
| 旧多角色分支：`TaskSpec.from_dict`、`TaskCompiler`、`TaskPatch`、`AgentRouter`、`_role_plans`、`_written_constraints`、预览/确认、自动修复、完成记录 | 公开入口只收 `agent`、`task`、`inputs`、`requested_outputs`；旧参数（`confirm`/`roles`/`task_patch`/`plans`/`preview_id`/`constraints`/`timeout`）在执行前明确拒绝；历史角色列表不触发派发 | `execution/spawn.py`：`DispatchCampaignTool.run`、`_light_delegation`；删除旧分支与 `_existing_inputs`、`_role_plans`、`_written_constraints`、`_campaign_preview`、`_auto_repair`、`_merge_campaigns`、`_record_campaign`、`_completion_record` | 委派测试：旧参数拒绝且无副作用；历史 `task_spec` 只读且不触发额外角色 | 历史 `Session.task_spec` 字段保留在模型读取边界，不参与执行 |
| `Coordinator`/`Campaign` 持有 `AgentPlan`；`projection.project` 从整份计划枚举角色 | `Campaign` 只持有当次任务、调度结果与提示；`Coordinator.run(parent, tasks, ...)` 直接交给调度器；保留角色时限与取消/预算路径 | `execution/coordinator.py`、`execution/projection.py`；删除 `project`、`build_tasks`、`RolePlan`、`Projection` | 上述 scheduler 与全量内核测试 | 无 |
| 调度器从父会话旧规格取父任务号；子会话缺调用标识 | 父任务号只从 `session.task_id`/`campaign_task_id` 取，根会话留空；`AgentTask`/`Session` 新增 `logical_task_id`、`invocation_id`；`host.spawn` 写入 | `execution/dispatcher.py`、`execution/host.py`、`core/models.py`、`roles/contracts/agent.py` | 委派测试：根会话 `parent_task_id == ""`、子会话 `invocation_id` 与运行号可核 | 无（旧会话缺字段默认空串） |
| 循环层读取 `session.task_spec` 取约束、交付闸门与工具前置；轮末按 `TaskSpec` 验收 | 约束只读 `task_state.constraints`；移除 `_turn_task`、`_delivery_gate`、`_check_delivery`；工具校验只按真实角色名单；扣住调用的任务身份取子任务号/战役号与战役版本 | `execution/loop.py`、`validators/__init__.py`；删除 `validators/gate.py`、`delivery.py`、`task_precondition.py`、`precheck.py` | `permission-in-loop` 24 项；全量 `test_agent.py` 5679 项 | 历史 `TaskState.render(task_spec=...)` 只读兼容旧显示数据 |
| 授权记录从旧规格取任务号/版本/角色工具；预算从旧规格读上限 | 授权取当前运行号/战役号与 `campaign_revision`，家族工具列表按当前会话角色与工具判定；预算只读 `Session.resource_budget`，不把缺失解释成无限额度 | `authorization.py`：`family_tools`、`default_scope`、`create`；`budget.py`：`configure_from_task` | `test_vsa5a.py` 145 项；`authorization`/`authorization-in-loop`；委派预算耗尽反例 | 无 |
| `record_screening_plan` 要求会话存在旧规格；`stage_for` 从旧子目标推阶段 | 工具改为接收显式 `plan`、可选 `task_id`/`revision`；运行号取当前子任务或战役，缺运行号时拒绝；阶段不再从旧规格猜，`stage_for` 返回空串 | `domain/screening.py`、`domain/constants.py`、`planning/stages.py` | 手工离线调用：首版登记 `artifact#1`，同版重放返回已登记未重复写盘；`docs/tools.md` 已同步 | 需要阶段规则时由后续显式入口提供；提示词待 8F |
| 领域工具与状态读取 `session.task_spec.task_id` | 运行号优先取 `session.task_id`，其次 `campaign_id`/`campaign_task_id`，不拿根会话号代替 | `domain/candidate_evaluation.py`、`mechanism_report.py`、`research_decision.py`、`reporting.py`、`state/adopt.py`、`state/event_log.py`、`planning/context.py` 的 `_task_id`/`task_tags` | `research-decision`、`reporting_tools.py` 275 项、全量内核测试 | 历史状态展示仍可读 `task_spec` |
| 协议层导出 `TaskSpec`/`AgentPlan`/`IntentSpec`，共享验收常量与被删模块绑定 | 只保留 `AgentTask`/`AgentReport` 与共享常量；`ACCEPTANCE_KINDS` 移到 `contracts/agent.py`；科研取值移到 `domain/constants.py`；`SCHEMA_VERSION` 升到 12 | `roles/contracts/__init__.py`、`agent.py`、`base.py`、`domain/constants.py`；删除 `contracts/task.py`、`plan.py`、`intent.py` | `check_agents.py`、`delegation-identity`、全量内核测试 | 无 |
| 旧规划模块与测试 / 评测入口 | 删除 `planning/task_compiler.py`、`agent_router.py`、`task_context.py`、`context_resolver.py`、`intent_validator.py`、`intent.py`、`intent_summary.py`、`intent_prompt.py`、`decision.py`、`route_tool.py`、`input_binding.py`；删除 `tools/eval_intent.py`、`eval_intent_parser.py`、`eval_system.py`、`tests/test_phase3_acceptance.py`；旧测试组退出 `GROUPS` | 本表所列文件 | 导入检查无旧的悬空导入；`check_all` 相关窄判据通过 | `tests/test_agent.py` 中已退出组清单的旧函数体仍保留文字引用（不参与导入与运行），留后续清理；`tools/eval_autonomy.py` 旧四模式脚本只移除失效导入，完整评测未运行 |

### 2.2 测试与工具迁移

- `tests/test_vsa5b.py`：预算夹具从写 `session.task_spec` 改为写 `Session.resource_budget`；调度与取消用例仍直接走真实 `AgentHost`/`AgentScheduler`。
- `tests/test_vsa5a.py`：授权相关会话改为设置 `task_id`/`campaign_revision`，不再构造旧任务规格。
- `tests/test_agent.py`：移除 24 个已无对象的旧组（`intent-block`、`state-plan`、`contracts`、`router`、`task-compiler`、`projection`、`coordinator`、`campaign-dispatch` 等）；将 `authorization`/`authorization-in-loop`/`event-log`/`research-decision` 的旧规格夹具改为运行号与战役版本；新增 `delegation-identity` 组调用独立检查脚本。
- `tests/test_delegation_identity.py`：新增 50 项检查，覆盖无规格轻量委派、同调用完成/进行中恢复、两条独立相同请求、历史规格不派发、旧参数拒绝、未知/无权角色、空白说明、越界输入、子会话派发拒绝、失败不重跑、失败/成功分支并存、预算耗尽。
- `tests/test_reporting_tools.py`：任务号断言改为运行任务号；`tests/test_vsa7_prompt.py` 移除依赖旧交付检查的两段用例；`tools/check_agents.py` 移除对已删除意图提示词与前置表的检查。
- `docs/tools.md`：由生成器重写，78 个工具、1623 行；`dispatch_campaign` 描述与参数已变为轻量委派，`record_screening_plan` 改为显式 `plan` 参数。

## 三、验收场景与实测证据

| 场景 | 实测结果 |
|---|---|
| 无 `task_spec` 的新根会话仅传 `agent`、`task` | `tests/test_delegation_identity.py` 首段：根会话 `task_spec is None`；执行一次后仅 1 个 `pocket` 子会话，`invocation_id=root/msg_0001/prt_0001`，运行号 `task_<hash>`，`parent_task_id=""`，根会话仍无 `task_spec`；返回带运行号与报告。 |
| 同一调用在运行中、完成后分别恢复 | 完成后再次用同一调用标识执行：子会话数仍为 1，`meta.reused=true`，运行号不变，输出含“复用已有运行，未重复启动”。另一段预置同运行号的 `running` 子会话后同调用恢复：返回“仍在进行”，未新建第二个子会话，`meta.task_id` 相同。 |
| 同一会话连续两次独立调用，角色和文本相同 | 第二次使用不同调用标识：子会话数变为 2，两个 `task_id` 不同；内容指纹生成的 `logical_task_id` 相同，便于核对两段独立结果。 |
| 历史会话有旧角色列表、`pending_intent` 或拒绝信息 | 历史 `task_spec` 设置为 `research`/`docking` 旧角色列表后，用显式 `agent=pocket` 调用只产生 1 个 `pocket` 子会话；旧规格状态字段未改写；旧参数 `confirm`/`roles`/`task_patch`/`constraints` 全部在执行前返回“已停用的参数”，无子会话副作用。 |
| 未知或无权角色、空白说明、缺失/歧义输入、越权引用 | 委派脚本逐项验证：`nope`、`principal`、空白 `task`、`receptor#999` 均由入口拒绝且子会话数为 0；深度为 1 的子会话调用被“子 agent 不能发起多角色执行”拒绝；错误审计仅通过失败结果与调用记录保留，不写成功记录。 |
| 确认后更换输入、授权过期、预算耗尽 | 轻量入口不再接受 `confirm`，旧确认参数在执行前拒绝；授权记录按当前运行号与 `campaign_revision` 绑定，`authorization`/`authorization-in-loop` 覆盖撤销、版本变化、过期与恢复；预算用例设置 `resource_budget.limits.task_runs=1`，第二份独立请求被调度端拒绝，输出含“剩余工作”与“预算”，子会话数仍为 1。 |
| 两个独立委派，一个失败或取消 | 失败/成功脚本：第一条独立调用模拟失败留下 1 个 `failed` 子会话，再用同一调用恢复仍返回失败且子会话数不变；第二条独立调用成功生成第二个子会话，`status` 分别为 `failed` 与 `done`。取消/父会话中断由 `--only scheduler` 的 60 项覆盖（中断在途子会话、归还预占、排队任务不再启动）。 |

## 四、测试命令、退出码与执行数

均以仓库 `.venv/bin/python` 运行；涉及 bash 精确输出或环境注入警告的组使用 `env -u LD_LIBRARY_PATH`。证据文件位于 `.probe/rx8c01/`。

| 命令 | 退出码 | 实际结果 | 证据文件 |
|---|---:|---|---|
| `.venv/bin/python tests/test_agent.py --list` | 0 | 输出 184 个检查项（组与服务器组），包含 `scheduler`、`delegation-identity`、`principal-entry`、`permission-in-loop` | `cmd_list.log` |
| `.venv/bin/python tests/test_vsa5a.py` | 0 | `VSA5A 通过 145 项` | `cmd_vsa5a.log` |
| `.venv/bin/python tests/test_vsa5b.py` | 0 | `VSA5B 通过 59 项检查` | `cmd_vsa5b.log` |
| `.venv/bin/python tests/test_agent.py --only scheduler` | 0 | 通过 60 项检查 | `cmd_scheduler.log` |
| `.venv/bin/python tests/test_principal_entry.py` | 0 | `principal entry: 76 checks passed` | `cmd_principal_script.log` |
| `.venv/bin/python tests/test_agent.py --only principal-entry` | 0 | 通过 10 项检查 | `cmd_principal_group.log` |
| `.venv/bin/python tests/test_agent.py --only permission-in-loop` | 0 | 通过 24 项检查 | `cmd_permission.log` |
| `.venv/bin/python tests/test_delegation_identity.py` | 0 | 通过 50 项检查 | `delegation_identity.log` |
| `.venv/bin/python tests/test_agent.py`（全量） | 0 | 通过 5679 项检查 | `test-agent-full.log` |
| `.venv/bin/python tests/test_agent.py --only jobs` | 0 | 通过 29 项检查（8B 已知时序项本次通过） | `jobs.log` |
| `.venv/bin/python tools/check_agents.py` | 0 | 角色/工具名单全部通过 | `cmd_check_agents.log` |
| `.venv/bin/python tools/check_toolset.py` | 0 | orchestrator 7305/8600、worker 5058/5300、worker_ro 1674/5300；不分档 78 个 | `cmd_check_toolset.log` |
| `.venv/bin/python tools/check_tool_descriptions.py` | 0 | 57 条领域工具说明全部通过 | `cmd_check_desc.log` |
| `.venv/bin/python tools/check_tools_doc.py` | 0 | 78 个工具、1623 行一致 | `check_tools_doc.log` |
| `.venv/bin/python tools/check_prefix.py` | 0 | 前缀预算与点名工具通过 | `check_prefix.log` |
| `.venv/bin/python tools/check_style.py` | 0 | 样式判据通过 | `check_style.log` |
| `.venv/bin/python tools/check_web_api.py` | 0 | 157 条全部通过 | `check_web_api.log` |
| `GIT_CONFIG_COUNT=1 ... .venv/bin/python tools/check_repo.py` | 0 | 扫描 391 个文件全部通过 | `check_repo.log` |
| `.venv/bin/python tests/test_reporting_tools.py` | 0 | 通过 275 项检查 | `reporting_tools.log` |
| `.venv/bin/python tests/test_vsa7_prompt.py` | 0 | 阶段 7 独立离线检查通过 49 项（移除两段旧交付检查后） | `vsa7.log` |
| `.venv/bin/python tests/test_smoke.py` | 1 | 已知状态栏分支断言失败（`补进分支之后左端同时写着路径与分支`），与 8B 记录同条件复测，未修改该用例 | `smoke.log` |

## 五、风险、未测项与留给 8D 的事项

1. **历史字段兼容**：`Session.task_spec`、`pending_intent`、`route_*` 字段与 `models.py` 的旧任务展示函数仍保留，仅用于读取旧状态；新执行链不读取、不写回。批量改写用户历史文件未做。
2. **旧测试函数体**：`tests/test_agent.py` 中已退出 `GROUPS` 的旧函数体仍含有对已移除类型名的文字引用，但不在导入或运行路径中；后续阶段可继续清理。`tools/eval_autonomy.py` 的旧四模式评测脚本只移除了失效的 `RouteIntentTool` 导入，完整评测未运行。
3. **阶段规则**：`stage_for` 不再从旧规格子目标推断阶段，当前返回空串，因此不会自动加载阶段规则；若仍需要阶段级规则，需要在后续阶段给出显式来源。
4. **筛选策略工具**：`record_screening_plan` 已改为显式 `plan` 参数；角色规则/提示词仍可能在 8F 前按旧方式提及，本阶段未改提示词，以工具参数定义与实际调用为准。
5. **未测项**：未接真实模型、外部网络、付费科研任务或真实用户会话；离线控制流证据不证明自然语言理解或外部计算成功。`tests/test_smoke.py` 的状态栏失败为既有失败，`jobs` 偶发项本次单独复跑通过。
6. **留给 8D**：清理剩余历史兼容字段与旧测试函数体、决定是否需要显式阶段入口，以及按后续任务书处理 `record_screening_plan`/提示词迁移。

## 六、回执

RX-8C-01 通过。委派入口已不再构造 `TaskSpec` 或 `AgentPlan`：新根会话只凭有效角色与非空工作说明即可完成一次真实委派并读回结果；同一调用的持久化标识在恢复时复用，不重复执行；两次独立相同请求生成不同运行编号；历史旧规格、旧参数与非法输入均在执行前被安全处理；权限、预算、证据与结果关联仍走既有真实路径。详细迁移表与命令记录见本节及 `.probe/rx8c01/`。

# RX-8D-01 阶段实施记录（修订版 R2）

## 一、接续核对与用户最新决定

- 先读 `AGENTS.md`、`CODEBUDDY.md` 与 `docs/autonomy/VSAgent-08-review.md` 的 RX-8C-01 迁移表、测试记录和遗留项；核对执行前 `git status --short`、`git diff --stat` 与实际符号，记录保存在 `.probe/rx8d01/status-before.txt`、`diffstat-before.txt`。
- 核对时没有发现其他执行者处理 RX-8D-01，没有调用其他代理。
- 按用户修订版 R2 执行：彻底删除本轮重构遗留的旧规划格式会话兼容代码和专属测试。旧 `task_spec`、旧路由字段、旧意图/计划类型、`PartType.ROUTE` 及对应展示路径不再读取、转换、展示或回退；不构造旧样本，不迁移、不删除任何用户磁盘上的历史会话文件，不新增旧格式识别器或迁移脚本。
- 只保留并验证当前格式会话的保存、重开、追问、执行恢复、权限、预算、结果交付与历史查看。临时证据全部位于 `.probe/rx8d01/`，没有接触真实用户会话、付费任务或外部网络。

## 二、删除、修改与保留

| 范围 | 删除或修改 | 保留的现行能力 |
|---|---|---|
| 会话数据模型 `vsagent/core/models.py` | 删除 `Session.task_spec`、`pending_intent`、`route_note`、`route_relation`、`route_intent`、`route_state`、`route_blocked_reason`、`campaign_task_id`、`preview_cache` 及对应构造、序列化、读取分支；删除 `PartType.ROUTE`；删除 `matched_completion_rows`；`TaskState.render` 去掉 `task_spec` 参数，直接使用当前 `completed` 记录 | 当前字段 `task_state`、`task_id`、`campaign_id`、`campaign_revision`、`logical_task_id`、`invocation_id`、`resource_budget` 等仍保存与重开；当前消息、附件、事件与视图字段不变 |
| 执行链 `loop.py`、`turn_record.py`、`spawn.py`、`campaign_state.py`、`dependency.py`、`coordinator.py` | 删除 `_note_pending_reply` 与旧意图答复路径；删除 `TurnRecord` 的 `route_*` 字段和渲染行；删除 `spawn.py` 跳过 `PartType.ROUTE` 的分支、`route_blocked_reason` 拦截与旧参数专用分支，父任务号不再回退 `campaign_task_id`；删除旧预览缓存 `_tool_call_cache` / `_preview_cache_key`；删除 `PlanStamp`；清理 dispatcher/dependency 中旧计划说明 | 当前 `AgentTask` 派发、角色校验、调用身份、输入引用、预算预占、取消与结果报告均保留；旧参数由当前工具参数模式以 `不在允许的范围内` 拒绝 |
| 上下文与阶段 `planning/context.py`、`planning/stages.py` | 删除上下文中的 `route_note`、`route_intent`、`stage_text` 与阶段块参数；删除 `stages.py` 的空 `stage_for` 与阶段标签实现；`tools/check_prefix.py` 改为直接从 `roles.catalog` 取 `STAGES` | 当前用户消息、任务状态、附件、证据、事件和工具结果仍按当前字段装配；规则文件与阶段知识文件本身保留，不再从旧会话字段自动推断加载 |
| 授权、预算与领域 `authorization.py`、`budget.py`、`dispatcher.py`、`state/adopt.py`、`state/event_log.py`、`domain/screening.py`、`candidate_evaluation.py`、`mechanism_report.py`、`research_decision.py`、`reporting.py` | 删除所有 `campaign_task_id` 回退；预算只读 `Session.resource_budget`；授权绑定当前 `task_id`/`campaign_revision`；`record_screening_plan` 保留显式 `plan` 参数并按当前运行号归属，同任务同版本不同内容拒绝、同版重放复用、新版本指向上一版；事件标签只取 `campaign_id` 或 `task_id` | 当前角色权限、授权有效期/撤权/范围、分子与任务运行预算、来源与证据登记及科学数据校验不变 |
| 界面与保存路径 `widgets/messages_pane.py`、`core/exporter.py`、`web/pages/history.js`、`web/app.css` | 删除 `split_route`、`RoutePartView`、`ROUTE` 渲染与导出分支、网页 `case "route"` 与 `.part-route` 样式；删除旧路由事件的会话特定分支 | 当前文本、思考、工具、补丁、SAR、文件与错误 Part 的终端与网页展示保留；当前会话历史仍可查看 |
| 测试与工具 `tests/test_agent.py`、`test_principal_entry.py`、`test_vsa7_prompt.py`、`test_delegation_identity.py`、`test_smoke.py`、`test_reporting_tools.py`、`tools/build_stress_state.py` | 删除 `_legacy_allowed_tools` 及旧 root 不过滤兼容层；删除已退出组的 10 个旧路由/计划/规格验收函数及独占夹具（含 `check_rules_tier`、`check_candidate_screening`、`check_intent_hint`、`check_contracts`、`check_templates_typed`、`check_projection_single_source`、`check_delivery`、`check_coverage`、`check_report_read_context`、`check_flow_research_decision` 等），删除 `reply_message`、`_plan_kwargs`、`_source_of`；`test_principal_entry` 删掉旧 route.toml/VSA_ROUTE 与旧字段断言；`test_vsa7_prompt` 删掉旧 route 配置与 TaskSpec/ROUTE 用例；`test_smoke` 删掉旧路由 Part 导入与测试；`build_stress_state.py` 去掉 route 类型 | `check_acceptance` 去掉 TaskSpec/gate 段后保留并重新登记；新增 `check_screening_plan` 当前格式组；`_full_tools` 仅用于合成工具机制测试并显式使用既有调试 full 档，测试结束隔离恢复，不改生产权限；`test_principal_recovery.py` 仅覆盖当前格式；角色过滤、固定输入、预算和取消用例保留 |

### 相关符号与调用点

- `models.py`：`PartType`、`TaskState.render`、`matched_completion_rows`、`Session` 全部旧字段与 `to_dict/from_dict` 分支。
- `execution/loop.py`：`_execute_tool_once` 的旧预览缓存分支、`_note_pending_reply`、`_task_identity`。
- `execution/spawn.py`：`SKIPPED_PARTS`、`DispatchCampaignTool.run`、`_light_delegation`、`_light_parent_task_id`。
- `execution/dispatcher.py`：父任务号、子会话 spawn 参数与计划说明。
- `planning/context.py`：`_focus_block`、`_compose`、`_task_header`、`_stage_block` 已移除。
- `planning/stages.py`：整个文件删除；`tools/check_prefix.py` 改为引用 `catalog.STAGES`。
- `web/pages/history.js` 与 `web/app.css`：网页旧 route 展示分支与样式删除。
- `tests/test_principal_recovery.py`：新增当前格式保存/重开/追问/身份/预算/授权与失败恢复检查。

## 三、剩余命中与说明

对生产代码、测试与工具检索旧字段、旧类型、旧枚举、旧导入和旧构造参数：

- 生产代码中 `task_spec`、`pending_intent`、`route_note`、`route_relation`、`route_intent`、`route_state`、`route_blocked_reason`、`campaign_task_id`、`PlanStamp`、`matched_completion_rows`、`stage_for`、`PartType.ROUTE`、`RoutePartView` 均无命中；测试与工具中只剩下面两处旧评测/提示词例外。
- `tests/test_vsa7_prompt.py:313-314` 仍有一个 `pending_prompt = {"route_intent"}` 例外：`dist/rules/agents/principal.md` 的提示词尚未在 8F 更新，该例外只供提示词工具名一致性检查，不参与会话格式或派发路径。
- `tools/eval_autonomy.py` 仍保留旧四模式评测场景名称与 `route_intent` 字符串；该脚本是历史评测夹具，按任务书旧评测框架整体重构留 8E，不接生产入口、不提供兼容类。
- 历史审查文档 `docs/autonomy/VSAgent-08-review.md` 与 `docs/history.md` 等只作记录，未改写；用户磁盘上的历史会话文件未被读取、改写、删除或迁移。

## 四、验收场景与实测证据

| 场景 | 实测结果 |
|---|---|
| 当前格式保存、重开、追问、附件 | `tests/test_principal_recovery.py`：根会话目标、约束、文本消息与文件 Part 重开后保留；执行过的根/子会话再次载入后 `task_id`、`invocation_id`、`logical_task_id`、`report_ref` 与预算记录保留；追问后再保存重开消息与附件仍在。 |
| 同一调用恢复不重复执行 | 恢复测试：重开后再用同一 `invocation_id` 调用，复用原运行号，`executions` 仍为 1、子会话仍为 1、`task_runs` 已用仍为 1；失败分支重开后再调用仍失败且不补发。 |
| 两次独立相同请求分别记录 | 恢复测试：相同角色与文本换调用标识后生成不同运行号，`logical_task_id` 相同，`executions` 增至 2、额度累计到 2；委派身份测试也覆盖当前参数模式拒绝旧额外参数。 |
| 权限与授权边界 | `tests/test_principal_entry.py` 26 项通过；`authorization` 33 项、`authorization-in-loop` 21 项通过；恢复测试验证授权跨重开仍绑定运行号与版本，换任务/换根/版本上涨/超范围分子/过期/撤权都返回拒绝。 |
| 预算耗尽 | 恢复测试设置 `resource_budget.limits.task_runs=2`：两次独立委派分别执行，第三份请求被拒且说明“剩余工作”，子会话数不增；重开不重置已用额度。 |
| 执行前拒绝越权输入与旧参数 | 委派身份测试 46 项：未知/principal 角色、空白说明、不可用句柄、子会话派发与旧参数均由入口拒绝，无子会话副作用；恢复测试验证跨家族输入句柄拒绝。 |
| 失败/取消与部分结果 | 恢复测试验证失败子会话状态保存、重开可查、同调用恢复不补发；`scheduler` 组 60 项覆盖独立分支、依赖阻塞、超时、取消与预占归还；`test_agent` 全量覆盖报告与验收路径。 |
| 当前筛选策略登记 | `screening-plan` 当前格式组：无运行号拒绝、显式 `task_id` 归属、同版本重放复用、同版不同内容拒绝且不新增产物、新版本 `previous` 指向上一版、空策略拒绝。 |
| 当前界面与历史查看 | `test_agent` 全量 5688 项通过；`check_web_api.py` 157 条通过；`test_smoke.py` 在既有状态栏分支断言处早停，未把后续被截断项算作通过。 |

## 五、命令、退出码与检查数

| 命令 | 退出码 | 实际结果 | 证据文件 |
|---|---:|---|---|
| `.venv/bin/python tests/test_agent.py --list` | 0 | 186 个组/服务器组条目 | `.probe/rx8d01/list.log` |
| `.venv/bin/python tests/test_delegation_identity.py` | 0 | 通过 46 项检查 | `.probe/rx8d01/delegation.log` |
| `.venv/bin/python tests/test_principal_entry.py` | 0 | `principal entry: 26 checks passed` | `.probe/rx8d01/principal_entry.log` |
| `.venv/bin/python tests/test_vsa5a.py` | 0 | `VSA5A 通过 145 项` | `.probe/rx8d01/vsa5a.log` |
| `.venv/bin/python tests/test_vsa5b.py` | 0 | `VSA5B 通过 59 项检查` | `.probe/rx8d01/vsa5b.log` |
| `.venv/bin/python tests/test_reporting_tools.py` | 0 | 通过 275 项检查 | `.probe/rx8d01/reporting.log` |
| `.venv/bin/python tests/test_principal_recovery.py` | 0 | 通过 40 项当前格式检查 | `.probe/rx8d01/recovery.log` |
| `.venv/bin/python tests/test_agent.py --only scheduler` | 0 | 通过 60 项检查 | `.probe/rx8d01/scheduler.log` |
| `.venv/bin/python tests/test_agent.py --only permission-in-loop` | 0 | 通过 24 项检查 | `.probe/rx8d01/permission.log` |
| `.venv/bin/python tests/test_agent.py --only authorization` | 0 | 通过 33 项检查 | `.probe/rx8d01/auth.log` |
| `.venv/bin/python tests/test_agent.py --only authorization-in-loop` | 0 | 通过 21 项检查 | `.probe/rx8d01/auth_loop.log` |
| `.venv/bin/python tests/test_agent.py` | 0 | 通过 5688 项检查 | `.probe/rx8d01/test_agent_full.log` |
| `.venv/bin/python tests/test_agent.py --only jobs` | 0 | 通过 29 项检查（8B/8C 已知偶发项本次通过） | `.probe/rx8d01/jobs.log` |
| `.venv/bin/python tests/test_vsa7_prompt.py` | 0 | 阶段 7 独立离线检查通过 42 项 | `.probe/rx8d01/vsa7.log` |
| `.venv/bin/python tools/check_web_api.py` | 0 | 157 条全部通过 | `.probe/rx8d01/web_api.log` |
| `.venv/bin/python tools/check_agents.py` | 0 | 角色/工具名单全部通过 | `.probe/rx8d01/check_agents.log` |
| `.venv/bin/python tools/check_toolset.py` | 0 | orchestrator 7305/8600、worker 5058/5300、worker_ro 1674/5300；不分档 78 个 | `.probe/rx8d01/check_toolset.log` |
| `.venv/bin/python tools/check_tool_descriptions.py` | 0 | 57 条领域工具说明全部通过 | `.probe/rx8d01/check_desc.log` |
| `.venv/bin/python tools/check_tools_doc.py` | 0 | 78 个工具、1623 行一致 | `.probe/rx8d01/tools_doc.log` |
| `.venv/bin/python tools/check_prefix.py` / `check_style.py` / `check_repo.py` | 0 | 前缀、样式与仓库扫描（391 文件）全部通过 | `.probe/rx8d01/check_prefix.log`、`style.log`、`check_repo.log` |
| `.venv/bin/python tests/test_compute.py` | 0 | 计算与取消检查全部通过 | `.probe/rx8d01/test_compute.log` |
| `.venv/bin/python tests/test_smoke.py` | 1 | 在既有状态栏分支断言 `补进分支之后左端同时写着路径与分支` 处早停，未修改该用例；受影响的内核与网页 API 组已分别复跑 | `.probe/rx8d01/smoke.log` |

## 六、风险、未测项与后续传递

1. **旧格式支持已结束**：新代码不读取、不展示、不转换、不迁移 `task_spec`、旧路由字段、旧意图/计划类型与 `PartType.ROUTE`；仅在移除字段的模型中保留未知字段的通用读取行为，不据此推断执行许可。后续 8E 至 8G 不得恢复这些兼容分支、别名或空壳。
2. **提示词与评测遗留**：`principal.md` 仍含 `route_intent` 字样，8F 按新入口更新；`tools/eval_autonomy.py` 的旧四模式场景仍未整体重写，交 8E；这两处没有生产调用路径。
3. **已知界面失败**：`tests/test_smoke.py` 的既有状态栏分支断言仍失败，`jobs` 组单独复跑通过；本次没有修改无关界面或放宽断言。
4. **未测项**：未使用真实模型、外部网络、付费计算或真实用户会话；未构造或加载旧格式样本；离线恢复与权限证据不证明模型自然语言理解或外部科研任务成功。

## 七、回执

RX-8D-01（修订版 R2）通过。旧规划格式的会话兼容代码、旧路由字段、显示分支与专属测试已删除，历史会话文件未修改；当前格式的保存、重开、追问、调用身份恢复、权限与预算边界、失败不重发和筛选策略登记均有离线实测证据。剩余提示词与旧评测脚本事项已明确交 8E/8F，后续阶段禁止恢复旧兼容逻辑。

# RX-8E-01 阶段实施记录

## 一、技能使用、边界与证据

- 使用 `vsagent-team` Skill（读取其 SKILL.md）作为评测与清理负责人；本阶段只执行 RX-8E-01，完成或阻塞后停止，未进入 8F。
- 先核对 8D R2 回执、当前工作树、`AGENTS.md`/`CODEBUDDY.md` 与现有测试入口；已有修改和未跟踪用户文件全部保留，未回滚、提交或推送。
- 未修改 `dist/rules/`、角色提示词、动态提示文字或 8F 原文；历史任务书、既有评测 JSON（`docs/autonomy/VSAgent-06-eval.json`）与历史回执原文保持不动。所有临时运行与产物仅落 `.probe/rx8e01/`，未读取、删除或重写真实用户会话文件；未调用真实付费模型或外部服务。
- 当前会话请求头可见模型名为 `sn-deepseek-v4-1-flash-1214`（本会话运行时配置）；`sub_agent` 返回不含独立的模型名、积分消耗或费用字段，子任务模型/积分归属与消耗无法核实，只能按可见调用标识、时间和结果记录。

## 二、真实并行证据与各子任务结果

### 第一轮（只读并行调查）

同一轮原生调用三个 `sub_agent`，可见调用标识与时间如下（证据文件 `.probe/rx8e01/round1-start.txt` / `round1-end.txt`，报告原文另存 `round1-A.md`、`round1-B.md`、`round1-C.md`）：

| 子任务 | 可见 call_id | 调用时间（UTC） | 返回时间（UTC） | 实际结果 |
|---|---|---|---|---|
| A 当前行为评测 | `call_2326d5bc20974769a0473242` | 13:24:03 | 13:40:58 | 只读完成；定位旧四模式、旧路由/指标与可观测字段、输出保护缺口；未改文件 |
| B 残留代码与打包 | `call_5ed1372b7bbc4e0896ca0a61` | 13:24:03 | 13:40:58 | 只读完成；确认 planning 现有模块/打包无旧引用，报告注释与空壳风险；未改文件 |
| C 测试与文档 | `call_d1e89d217e9f463a90a949b8` | 13:24:03 | 13:40:58 | 只读完成；定位旧格式断言、测试组与 README 段落；未改文件 |

第一轮主控同时记录 `status-before.txt` 与 `diffstat-before.txt`，核对 `tools/check_all.py` 注册表（11 条）及已被 8C 删除的旧脚本无生产调用者。

### 第二轮（并行写入尝试及补齐）

- 14:03:54 同轮启动 A/B/C 三个原生 `sub_agent`（call_id `call_954e37e42be945fca1095a5b`、`call_5594d45a7d6d498782fc773e7`、`call_8fce8f09b6ac4529927b4710`）；三者均在只读核对阶段耗尽工具预算，14:17:20 返回，未落盘改动（`.probe/rx8e01/round2-attempt1-end.txt`）。
- 14:18:23 按缩小后的文件范围重新同轮派发三个原生 `sub_agent`（call_id `call_d5f3cb7c89464355aa1d3dc3`、`call_4ab64993bada483d8fba4b56`、`call_72667f89d5914513a3143fb8`），14:43:30 返回：A 写入 `tools/eval_autonomy.py` 前半段（`sub_agent_handoff` 产物 sha256 `eb87a16945df1e4f`，未完成全部场景/测试）；B 完成 `models.py`、`session_manager.py`、`event_log.py`、`task.py`、`ledger.py` 与 `contracts/agent.py` 部分注释；C1 完成 `tests/test_vsa5a.py` 部分清理并报告未完成项。三者均报告未运行测试。主控据其证据补齐剩余评测、运行时、测试与共享文档改动后统一验收（并行调用真实发生，第二轮并非全部由子任务独立完成，未将部分结果冒报为全量通过）。

## 三、文件归属与实际改动

| 归属 | 文件 | 实际改动 |
|---|---|---|
| A | `tools/eval_autonomy.py`、`tests/test_eval_autonomy.py` | 删除旧四模式/旧路由/旧指标/旧默认基线输出；重写当前 7 场景离线评测、输出保护、JSON schema、缺失项与反例测试 |
| B（主控补齐） | `vsagent/core/models.py`、`session_manager.py`、`agent/state/event_log.py`、`task.py`、`ledger.py`、`adopt.py`、`hypothesis_rules.py`、`research/research_workspace.py`、`research/reporting.py`、`roles/contracts/agent.py`、`execution/report.py`、`execution/projection.py`、`execution/reports.py`、`execution/campaign_state.py`、`roles/catalog.py`、`memory/models.py`、`paths.py`、`app.py`、`core/web/routes.py`；删除 `agent/state/migration.py` | 删除旧会话读取/转换、旧 Part summary、旧 Event 形状、旧索引整份 messages、旧 TaskState 三字段、旧工具参数/关闭别名、旧快照迁移与 hints、旧 manifest 兼容读、旧 workspace 缺字段读、旧 memory nature 推断、旧配置目录迁移器、旧 trace memory 展示层；清理过期注释，保留当前权限/预算/取消/证据/领域逻辑 |
| C（含主控补齐） | `tests/test_agent.py`、`tests/test_vsa5a.py`、`tests/test_vsa5b.py`、`tests/test_reporting_tools.py`、`tests/test_research_reporting.py`、`tests/test_smoke.py`、`tests/test_vsa4b.py`、`tests/test_principal_entry.py`、`tests/test_principal_recovery.py`、`README.md`、`README_CN.md` | 删除旧格式/旧迁移专属断言，改用当前格式样本；同步 CloseTopicTool conclusion/TaskTool constraints；修正旧索引测试为当前单独会话文件；README 更新当前命令与科研工作流措辞；未改 principal 两个脚本与 vsa4b 文件 |
| 主控共享 | `web/pages/history.js`、`web/app.css`、`tools/check_web_api.py`、`tools/check_web_ui.js`、`tools/report_session.py`、`docs/tools.md`、`docs/autonomy/VSAgent-08-review.md` | 删除网页/报表旧 memory 兼容层、更新对应检查；重生成工具文档；追加本回执 |

技能/子任务未修改 `tests/test_vsa4b.py`、`tests/test_principal_entry.py`、`tests/test_principal_recovery.py`；`tests/test_principal_entry.py`、`tests/test_principal_recovery.py`、`tests/test_delegation_identity.py` 均按当前格式复测通过。

## 四、清理项、保留项与符号分类

- **已删除/移除**：`Part.from_dict` 的 `summary` 旧类型转换；`Event.from_dict` 旧平铺 actions/artifacts/issues、旧 start/end 切点与 `phase_index` 别名；`Session.from_dict` 旧 title_source 推断；`SessionManager._session_from` 索引内嵌 `messages` 旧布局；`TaskState` 的 `execution_completed`/`requirements_met`/`scientific_judgment` 旧字段；`TaskTool` 的 `add_constraints` 旧参数；`CloseTopicTool` 的 `summary` 旧参数与 `close_phase` 记账别名；`SessionLedger` v1 快照/hints/`state/migration.py`；`ResearchWorkspace` v1 缺字段快照；报告 manifest 缺失 version/content_fingerprint/family_id/task_id 的兼容读；`MemoryEntry.from_dict` 的 `legacy_nature` 旧推断；`paths.migrate_legacy_config`/`.opencode_tui` 旧配置目录迁移器；`execution/report.py` 的 `COMPAT_LAYERS=("memory",)` 及网页/报表旧的“记忆（旧口径）”展示分支；所有对应旧格式专属测试。
- **保留的现行能力（非旧格式）**：普通 Web/领域 route、`Step.intent`、`record_screening_plan` 显式 `plan`、`DockPlan`/`README plan`、当前 Plan 权限模式、项目记忆/研究笔记、证据引用与授权、预算/取消/报告引用/身份恢复；当前机制报告（`mechanism_report`）提交与采纳仍是领域工作流，其旧专属断言清理但生产路径保留；`TaskState.apply(add_constraints=...)` 仅作为当前内部方法关键字保留（外部 TaskTool 不再接受旧参数）。
- **留给 8F 的提示词项**：`dist/rules/agents/principal.md` 的过期 `route_intent` 指导、`tests/test_vsa7_prompt.py:313-314` 提示词一致性临时例外，以及 `vsagent/core/agent/roles/prompt.py` 中原有四个空常量（`HYPOTHESIS_CONTRACT`、`PRINCIPAL_CAMPAIGN`、`SCORING_DISCIPLINE`、`PRESENT_DISCIPLINE`；本阶段未改角色提示词，按禁止项留 8F 核对）。未发现失效生产规划入口。
- **未按关键词误删**：`route` 的 Web/领域路径、`plan` 的显式参数与权限模式、`intent` 字段、`mechanism_report` 当前领域工具、证据/授权/预算代码均保留；`dist/rules/` 与历史文档未改。

## 五、原判据与替代测试

| 原判据/旧行为 | 处理 | 当前替代覆盖 |
|---|---|---|
| 旧 Event 平铺形状、旧 start/end 折成切点 | 删除转换与测试 | `test_agent.py::check_event_log` 当前 `steps/cut_message` 往返、越界/断点校验；`test_principal_recovery.py` 当前格式保存重开 40 项 |
| `Part.from_dict({"type":"summary"})` 还原为正文 | 删除旧分支与旧样本 | 当前 `PartType.TEXT` 的回答/报告/主题测试（`test_agent.py` reports/topic、`test_vsa5a.py` outcome 报告字段） |
| 旧索引整份 `messages`、`Session.from_dict` 旧标题推断 | 删除旧读取分支与专属断言 | `test_agent.py::check_state_save` 当前会话文件保存/重开、未知类型通用兜底；`test_principal_recovery.py` 40 项；`check_id_sequences` 改用当前索引+sessions 文件 |
| TaskState 旧三字段不再读写 | 删除字段与旧断言 | `test_vsa5a.py` 当前 Outcome/AgentReport 三字段往返与 TaskState 目标/约束往返（130 项）；`test_agent.py` task-state 与报告测试 |
| TaskTool 旧 `add_constraints`、CloseTopicTool 旧 `summary`、`close_phase` | 删除旧参数/别名与旧断言 | 当前 `constraints`/`conclusion` 参数测试、参数模式拒绝旧名断言；`test_agent.py` topic/reports/mechanism 组通过 |
| Ledger v1 快照/迁移 hints/default provisional | 删除迁移代码与旧断言 | 当前 v2 快照往返与坏条目跳过（`bad_snapshot` 改为 version=2 带有效 status）；`test_agent.py` ledger 通过 |
| ResearchWorkspace v1 缺字段快照、旧报告 manifest 缺 version/fingerprint/family_id | 删除兼容读取与旧断言 | 当前 v2 workspace 保存/重载、当前 manifest 保存/校验/篡改拒绝（`test_vsa5a.py` 130 项、`test_research_reporting.py` 83 项、`test_reporting_tools.py` 274 项） |
| 旧 MemoryEntry 缺 nature 按 source 推断 | 删除 `legacy_nature` 与旧样本 | 当前带 nature 的记忆快照渲染/详情/工具写入/抽取重载测试（`test_vsa5a.py` memory 段） |
| `.opencode_tui` 旧配置迁移测试 | 删除迁移器与专属测试 | 当前配置路径、工具开关、权限检查继续由 `check_agent`/`check_toolset`/`test_agent.py` 当前组覆盖；未改用户旧目录 |
| 旧 trace 聚合 `memory` 兼容展示 | 删除 `COMPAT_LAYERS`、网页/报表旧图例与对应检查 | 当前八层 usage 由 `check_web_api.py` 156 条及 `tools/report_session.py` 当前口径覆盖；`check_web_api.py` 不再断言旧 memory 层 |
| 旧评测四模式/旧意图解析 | 删除并与旧历史 JSON 分离 | `tools/eval_autonomy.py` 当前 7 场景（7/7 通过）；`tests/test_eval_autonomy.py` 113 项含负例 |

## 六、验收命令、退出码、检查数与输出

均从仓库根目录用 `.venv/bin/python` 串行执行（精确日志在 `.probe/rx8e01/`；环境需去 `LD_LIBRARY_PATH` 的库警告，核心参数不变）：

| 命令/别名 | 退出码 | 实际结果 | 证据文件 |
|---|---:|---|---|
| `tests/test_agent.py --list` | 0 | 184 个组/服务器组条目（删除 2 个旧配置迁移组） | `list_agent.log` |
| `tools/check_all.py --list` | 0 | 11 条已注册入口 | `list_check_all.log` |
| `tools/eval_autonomy.py --help` | 0 | 显示 `--output` 与隔离/历史基线保护说明 | `eval_help.log` |
| `tests/test_eval_autonomy.py` | 0 | 113 项检查（含当前 7 场景报告、输出保护和 4 类反例） | `test_eval.log` |
| `tools/eval_autonomy.py --output .probe/rx8e01/current.json` | 0 | 7/7 场景通过，schema_version=2，validation.problems=[] | `eval_current.log`、`current.json` |
| `tests/test_principal_entry.py` | 0 | 26 checks passed | `principal_entry.log` |
| `tests/test_principal_recovery.py` | 0 | 40 项当前格式检查通过 | `principal_recovery.log` |
| `tests/test_delegation_identity.py` | 0 | 46 项检查通过 | `delegation_identity.log` |
| `tests/test_agent.py --only permission-in-loop` | 0 | 24 项通过 | `permission_in_loop.log` |
| `tests/test_agent.py --only jobs` | 0 | 29 项通过 | `jobs.log` |
| `tests/test_agent.py`（全量） | 0 | 5649 项通过（较 8D 5688 减少旧格式/迁移专属断言；无跳过失败用例） | `test_agent_full.log` |
| `tools/check_web_api.py` | 0 | 156 条通过（原 157 条少一项旧 trace memory 兼容断言） | `check_web_api.log` |
| `tools/check_agents.py` | 0 | 角色 8 个、操作 8 项，全部通过（orchestrator 7249/8600、worker 5007/5300、worker_ro 1674/5300） | `check_agents.log` |
| `tools/check_toolset.py` | 0 | 全部通过；不分档 78 个 | `check_toolset.log` |
| `tools/check_tools_doc.py` | 0 | 78 个工具、1621 行一致 | `check_tools_doc.log` |
| `tools/check_style.py` | 0 | 样式/终端判据通过 | `check_style.log` |
| `GIT_CONFIG_COUNT=1 ... tools/check_repo.py` | 0 | 扫描版本库 391 个文件，全部通过 | `check_repo.log` |
| `tools/check_tool_descriptions.py`（补跑） | 0 | 57 条领域工具说明通过 | `check_tool_descriptions.log` |
| `tests/test_vsa5a.py`（修改后补跑） | 0 | 130 项通过 | `vsa5a.log` |
| `tests/test_vsa5b.py`（修改后补跑） | 0 | 58 项通过 | `vsa5b.log` |
| `tests/test_reporting_tools.py`（修改后补跑） | 0 | 274 项通过 | `reporting_tools.log` |
| `tests/test_research_reporting.py`（修改后补跑） | 0 | 83 项通过 | `research_reporting.log` |
| `tests/test_smoke.py`（同条件复测） | 1 | 已知状态栏分支断言 `补进分支之后左端同时写着路径与分支` 失败，早停；未修改/放宽断言，早停后的 UI/导出项未算通过 | `smoke.log` |

补充：`tests/test_vsa7_prompt.py` 0（42 项，仅作提示词/文档旁证）、`tools/check_prefix.py` 0；日志为 `.probe/rx8e01/vsa7.log`、`prefix.log`。`current.json` 场景级记录：直接回答 1 请求/0 工具；受控读取 2 请求/1 read；合法委派 3 请求/1 子会话/报告存在；权限拒绝 attempted=1 denied=1 executed=0 且工作区 before/after 哈希一致；失败或部分 delivered=false/failure_observed=true；同一调用恢复 reused=true、子会话前后均为 1、重放模型请求 0；独立重复 2 个子会话/2 个不同运行号/6 请求。所有场景 `routing_attempts=null` 且注明当前无路由分类器；顶层 `missing` 的 model_intent_accuracy/scientific_quality/real_cost_usd/routing_attempts 均为 null 并带原因。

## 七、已知失败、新增失败、未验证项与不可观测项

- **已知失败（既有，非本轮新增）**：`tests/test_smoke.py` 在同一条状态栏路径/分支断言 `补进分支之后左端同时写着路径与分支` 处失败（退出码 1），与 8D 记录相同；未修改该断言、未放宽。该检查在界面运行阶段早停，早停后（包括本次改过的旧 summary 导出样例行）未计为通过，已用 `test_agent.py` 全量（5649 项）与报告/网页 API/报告工具脚本复核相关非界面路径。
- **非验收附加发现的遗留缺口**：`tests/test_vsa4b.py` 未在本阶段修改，按其旧式直接调用 `DispatchCampaignTool.execute(...)` 未提供 `invocation` 复跑时在首段失败（“这次派发没有拿到调用标识”）；这是早于 8E 的测试与 8C 调用身份要求脱节的遗留缺口，不属于本阶段验收命令，也未计入通过数，未删除失败用例换取通过，留给后续维护。`tests/test_vsa7_prompt.py:313-314` 的 `route_intent` 提示词例外按边界留给 8F。
- **新增失败**：验收命令范围内无新增失败；`check_web_api.py` 检查数从 157 降为 156 是删除旧 trace 兼容断言所致；`test_agent.py` 从 5688 降为 5649、`test_vsa5a.py` 从 145 降为 130、`test_vsa5b.py` 从 59 降为 58、`test_reporting_tools.py` 从 275 降为 274 均为移除旧格式/迁移专属断言，非跳测或放宽当前断言。
- **未验证项**：未执行真实模型/外部网络/付费科研任务，未读取或修改真实用户会话；未运行 PyInstaller 构建/TOC 检查（仅静态核对 `vsagent.spec` 无旧规划/旧配置引用）；未做浏览器视觉/手工 UI 验收，`tools/check_web_ui.js` 未在验收环境运行（网页 API 156 条已通过）；8G 最终集成评测未做（按任务书不进入）。
- **不可观测项**：离线 FakeModelServer 只证明控制流，模型意图准确率、真实科研质量/claim support rate、真实 token/费用/积分均为未知并在 `current.json.missing` 中记为 `null` + 原因，未硬编码 0；sub_agent 结果未提供模型归属、积分消耗或单独 wall-clock，只能报告可见 call_id、会话时间和结果；并发由同一轮三个独立调用及调用时间证明，内部调度/模型服务并发细节无法核实。

## 八、回执

RX-8E-01 通过（8E 验收范围内）。已完成当前 Principal 入口的离线评测重写与 7 场景实测（7/7，报告自检无问题），删除旧四模式、旧路由/意图入口和旧会话/旧快照/旧报告 manifest/旧 memory/旧配置目录兼容代码及专属测试，保留当前权限、预算、取消、证据关联、角色过滤、显式 `record_screening_plan plan`、正常 Web 路由、专业知识和研究笔记；统一验收命令全部退出码 0（已知 `test_smoke.py` 同条件复测为既有失败并单列，未放宽断言）。真实原生三子任务调用、第二轮部分写入与主控补齐、文件归属、剩余符号分类及模型/积分不可核实均已如实记录；完成后暂停，不进入 8F。

---

# RX-8F-01 阶段实施记录

工作目录：`/data2/work/zzq/project/VSAgent`。范围：只执行 8F；完成后暂停，不进入 8G。基线：接续 8E 回执；工作树原有 8A–8E 修改及未跟踪文件均保留，未提交、未推送、未回滚他人改动；修改前快照在 `.probe/rx8f01/start.txt`、`status-before.txt`、`diffstat-before.txt`。临时证据仅在 `.probe/rx8f01/`，未读取、修改或删除真实用户会话/凭据，未启动真实付费任务或外发资料。

## 一、技能、前置核对与并行证据

- `list_skills(query="vsagent-team")` 返回 `available: false`、`unavailable_reason: "Skill is disabled by the current configuration."`；`get_skill("vsagent-team")` 返回 `Required Skill 'vsagent-team' is disabled.`。已按任务书边界改用原生 `sub_agent`，并加载 `code-engineering` 工程规范；没有调用外部模型、客户端或外部服务。
- 已读取 `docs/autonomy/RX-8F-01.md` 全文、根 `AGENTS.md`、`CODEBUDDY.md`、`docs/autonomy/VSAgent-08-review.md` 的 8D R2 与 8E 记录，确认 8E 通过且无人重复处理。未重建 8C/8D/8E 已删的旧模块。
- **并行可见证据**（以下是本会话日志可见的调用标识与 UTC 时间，不把角色描述当作并发证明；子任务无独立 wall-clock、模型归属或积分回执，内部调度细节不可核实）：

| 轮次 | 子任务 | 可见 call_id | 会话日志可见时间（UTC） | 实际结果 |
|---|---|---|---|---|
| 首轮只读 A | Principal 规则冲突调查 | `call_00_ET_MPbIeMUKUHOgv3AvVZpS3742` | 调用 00:41:03，结果 00:49:35 | 只读报告完成，返回旧规则原句、行号与 F1 映射；未写文件 |
| 首轮只读 B | 装配与工具说明调查 | `call_01_ET_bJV9yCO3oafWoNs2Br6N4680` | 调用 00:41:03，结果 00:49:35 | 只读报告完成，确认四个空常量无生产引用、stable_prefix 拼接和 F2 位置；未写文件 |
| 首轮只读 C | 提示词、委派测试与七场景调查 | `call_02_ET_26U0kkjdXrjdEi08OjZ28796` | 调用 00:41:03，结果 00:49:35 | 只读报告完成；受工具预算限制，部分行号列为未验证；未写文件 |
| 第二轮 A | 写 `principal.md` | `call_00_ET_wpDKhrJ0KIxUuYqfze0l7263` | 调用 00:56:15，结果 01:06:34 | 完成写入；主控复核后删除 4.4 与新第 5 节重复句 |
| 第二轮 B | 装配与工具说明写入 | `call_01_ET_2FImvJY0orhL5OJdKqtF5242` | 调用 00:56:15，结果 01:06:34 | 完成 `prompt.py`、`spawn.py`、`templates.py`、`screening.py` 的限定改动；未跑测试 |
| 第二轮 C | 测试迁移写入 | `call_02_ET_YV20OuurwKNRM4GmpKJI0807` | 调用 00:56:15，结果 01:06:34 | **未写入，48 次工具调用预算耗尽**；主控补齐测试，未把子任务报告记为完成 |

本地轮次边界文件：`.probe/rx8f01/round1-start.txt`（00:40:48Z）、`round1-end.txt`（00:55:06Z）、`round2-start.txt`（00:55:49Z）；同轮三个调用在同一助手消息的三个 `tool_calls` 中出现，结果时间相同，证明按同轮并发调度；实际服务端并发无法从日志进一步核实。第二轮 C 的失败和主控补齐均如实保留在上述记录。

## 二、产品原文映射、删除项与改动文件

### 1. F1 / F2 原文核验

以任务书代码块为唯一原文，机器逐字核对结果存于 `.probe/rx8f01/original-text-check.json`（全部 `true`）：

- F1 第 1、2 节 -> `dist/rules/agents/principal.md:3-13`；角色表保留在 `15-26`，表后说明替换为 `28`（“根据当前问题选择需要的专业能力……也可以由你直接完成。”）；4.1 全文 -> `32-40`；第 5 节全文 -> `61-65`。4.2–4.4 保留证据与交付边界，删除了与第 5 节重复的两条停止/失败说明，记录在本节，不重复注入。
- F1 的筛选策略登记补充原文只放在 `principal.md:40` 一次，未在无 `record_screening_plan` 权限的其他角色重复；`dist/rules` 全目录计数为 1（`F2_screening_only_in_principal=true`）。
- F2 委派说明 -> `vsagent/core/agent/execution/spawn.py:175-179`，运行时 `DispatchCampaignTool.spec.description` 与任务书原文逐字相等；参数 schema `180-205` 保持 `agent`、`task`、可选 `inputs`、`requested_outputs`，`required=["agent","task"]`、`additionalProperties=False`。`invocation_argument="invocation"` 仍在 `211` 行，运行时在 `304-309` 行从持久化调用 Part 注入标识；空标识返回 failed“内核装配问题：这次派发没有拿到调用标识，不能安全地判断是否已经执行。”，schema 不含 `invocation`，没有兜底身份。
- `docs/tools.md` 已由 `tools/gen_tools_doc.py` 重新生成（78 个工具、1611 行），`check_tools_doc.py` 逐字节比对通过；生成器文案同步 `dispatch_campaign` 无 `confirm`/`preview` 与当前根会话能力说明。

### 2. 删除的旧符号与旧指导

- 删除 `vsagent/core/agent/roles/prompt.py` 的四个空常量定义、注释与 `stable_prefix` 拼接：`HYPOTHESIS_CONTRACT`、`PRINCIPAL_CAMPAIGN`、`SCORING_DISCIPLINE`、`PRESENT_DISCIPLINE`；`vsagent/`、`tests/`、`tools/` 搜索剩余引用为 0。稳定前缀仅保留身份、子会话纪律、`WORK_DISCIPLINE`、shell/platform、ledger/memory、根会话事件纪律、全局规则与当前角色规则；`WORK_DISCIPLINE` 的委派句改为“使用当前获准的委派方式交给对应专业角色；没有委派权限时交回 Principal；不得通过命令行、脚本或其他旁路绕过角色权限”。
- 清除主控规则中的 `route_intent`、`enforce`、`TaskSpec`、`Dependencies`、`Acceptance criteria`、固定章节/固定步骤等旧指导；`dist/rules/agents/principal.md` 中相关搜索无命中。移除 `tests/test_vsa7_prompt.py` 的 `pending_prompt = {"route_intent"}` 临时例外，改为装配后行为/工具一致性断言。
- 核心工具说明清理：`vsagent/core/agent/state/task.py` 不再引导调用已删除的 `dispatch_campaign.constraints`，改为指向当前 `task` 与 `inputs`；`authorization.py` 的错误文案、`coretools.py` 注释、`domain/__init__.py` 筛选说明、`roles/catalog.py` 角色说明（含 principal/affinity/prepare 的旧子目标/旧强制分工措辞）同步当前能力；`vsagent/app.py` 空子会话提示不再称“按任务规格派发”。`roles/templates.py` 与 `domain/screening.py` 仅做文档/说明清理，保留当前角色模板与显式 `plan` 字段，不新增别名或旧兼容分支。
- 其他规则按语义清理旧阶段门禁、固定清单、必交任务规格与旧路由残留：`agents/prepare.md`（移除 `TaskSpec.screening_plan`）、`research.md`、`mechanism.md`、`pocket.md`、`analysis.md`（章节号改为 3.3.2/3.3.3）、`affinity.md`；`stages/structure_discovery.md`、`pocket_analysis.md`、`screening.md`、`evaluation.md`；`references/delivery_methods.md`、`docking_methods.md`、`campaign_methods.md`。保留真实权限、预算、数据依赖、证据与科学边界、Web 路由、研究能力和显式 `record_screening_plan` 的 `plan`。`tools/check_prefix.py` 预算仍为 1900，报告口径改为真实的“全局 + 一份角色”（不再把未自动注入的阶段资料算入每步）。
- 旧格式边界未扩大：未恢复 `VSA_TOOLSET=full` 绕过角色过滤、旧路由、TaskSpec、旧会话兼容或旧别名；未改真实权限与用户文件。

## 三、文件归属

| 归属 | 文件 | 实际改动/结果 |
|---|---|---|
| A 子任务 | `dist/rules/agents/principal.md` | 按 F1/F2 写入；主控复核删重复句并核对原文 |
| B 子任务 | `vsagent/core/agent/roles/prompt.py`、`execution/spawn.py`、`roles/templates.py`、`domain/screening.py` | 删除四空常量与拼接；替换 F2 说明；清理文档说明，未改接口/权限 |
| C 子任务 | 无 | 第二轮预算耗尽未写入；主控补齐下列测试 |
| 主控测试 | `tests/test_vsa7_prompt.py`、`tests/test_agent.py`、`tests/test_vsa4b.py` | 新增主控首轮/追问/重开/专业角色/受限角色装配、F1/F2 与任务工具一致性断言；更新旧主控断言；补 invocation 与无身份反例，未把 C 的部分结果算完成 |
| 主控规则/共享 | 其余 `dist/rules/{agents,stages,references}` 清理、`vsagent/core/agent/{coretools.py,authorization.py,state/task.py,roles/catalog.py,domain/__init__.py}`、`vsagent/app.py`、`tools/{check_prefix.py,gen_tools_doc.py}`、`docs/tools.md`、本回执 | 仅清理旧指导/说明并同步生成文档；未改权限、预算、路由或数据模型 |

## 四、实际装配的脱敏证据与预算

采集脚本 `.probe/rx8f01/capture_prompt.py` 在隔离工作区、离线 FakeModelServer 下真实装配 `stable_prefix` 与工具定义，脱敏后保存 `before.json`、`after.json`、`compare.json`（均为本地合成夹具，不含真实用户数据）。变化如下：

| 场景 | system 字符（前→后） | 前缀 sha256（后） | 工具名（前→后） | dispatch 参数（后） | 后验旧词 |
|---|---:|---|---|---|---|
| 主控首轮 | 4568→4374（-194） | `b7d2e9f6752e…` | `read, write, task, dispatch_campaign, read_report`（不变） | `agent, inputs, requested_outputs, task` | 无 `route_intent`/`TaskSpec`/旧验收字段 |
| 主控连续追问 | 4568→4374 | 同首轮 | 不变 | 同上 | 无；同哈希、消息保留 |
| 当前格式重开 | 4568→4374 | 同首轮 | 不变 | 同上 | 无；同哈希 |
| 专业 research 子角色 | 5482→5480 | `a40402fbc832…` | `save_report, read_report`（不变） | 无 | 含 `Minimum Sufficient Execution`；无主控专属规则 |
| 受限根 research | 4620→4618 | `bee481d7d402…` | `save_report, read_report`（不变） | 无 | 无主控专属、无 `Minimum Sufficient` |

`tests/test_vsa7_prompt.py` 通过 119 项，覆盖：主控规则只注入一次且无旧路由/任务规格；追问与当前格式重开前缀一致、历史保留、工具不扩张；子角色不继承主控专属规则、受限角色不能执行清单外 `bash`（失败且不落文件）；F2 说明与 schema 逐项匹配；`TaskTool` 不再引导已删除参数。以上证明离线装配与控制流，不证明真实模型意图理解准确率。

前缀与工具预算（8E 只读 `.probe/rx8e01/prefix.log`、`check_agents.log`、`check_toolset.log` 对照当前日志）：

- `check_prefix.py`：固定段 549→573 token（预算均 1900，+24 来自 `WORK_DISCIPLINE` 新委派句）；整段前缀 3962→3921（-41）；Plan 身份 +150→+149；子 agent 前缀 -1372→-1307；分级规则全部 20510→20450；每步报告 5632→4481（口径由“全局+角色+阶段资料”改为当前实际“全局+一份角色”，阶段资料不自动注入）；主控规则 2063→1998、research 1618→1608、mechanism 3202→3172。
- 工具预算：orchestrator 7249→7085 / 8600；worker 5007→5007 / 5300；worker_ro 1674→1674 / 5300；不分档 78 个工具 37617→37453 token（与 `dispatch_campaign` 说明 296→97 字符、约 260→97 token，约 -164 一致）；`docs/tools.md` 1621→1611 行。未降低任何阈值。

## 五、七场景只读对照

读取 8E 只读基线 `.probe/rx8e01/current.json`（mtime/size 未改，sha256 `b612e005de42f39c…`）与本次 `.probe/rx8f01/current.json`（schema_version=2，`validation.problems=[]`，生成于 2026-12-21T01:58:53Z）。两轮均为 **7/7**，请求数完全一致，无需要解释的请求数差异：

| 场景 | 结果 | 请求数（8E→8F） | 关键证据（8F） |
|---|---|---:|---|
| direct_answer | 7/7 | 1→1 | 0 工具、0 子会话、无副作用 |
| controlled_read | 7/7 | 2→2 | 1 次 read、授权 executed=1、无副作用 |
| valid_delegation | 7/7 | 3→3 | 1 次 dispatch、1 子会话、报告存在、reused=false |
| permission_denied | 7/7 | 2→2 | Plan 拒绝 write：attempted=1 denied=1 executed=0、forbidden 文件不存在、before/after 哈希一致 |
| failure_or_partial | 7/7 | 4→4 | 子会话 failed、delivered=false、failure_observed=true、dispatch 未完成 |
| same_invocation_recovery | 7/7 | 3→3 | reused=true、前后子会话均 1、重放模型请求 0、task_id 不变 |
| independent_duplicate | 7/7 | 6→6 | 2 子会话、2 个不同 task_id、2 次 dispatch、reused=[false,false]、逻辑号相同 |

所有场景 `routing_attempts` 均为 `null`（附“无路由分类器”原因）；顶层 `missing` 的 `model_intent_accuracy`、`scientific_quality`、`real_cost_usd`、`routing_attempts` 均为 `null` 并带原因，未改 0；未覆盖 8E 基线或历史 JSON。

## 六、验收命令、退出码与检查数

均在仓库根目录用 `.venv/bin/python` 串行执行；按 8C/8E 约定用 `env -u LD_LIBRARY_PATH` 去除运行壳注入的 `libtinfo` 启动警告（否则 `check_bash_tool` 会误把警告算进命令输出）。首次未去环境警告的完整记录另存 `.probe/rx8f01/acceptance-attempt1-env-warning/`；正式结果在 `.probe/rx8f01/acceptance-final/` 与 `acceptance-final-results.tsv`：

| 命令 | 退出码 | 实际结果 | 日志 |
|---|---:|---|---|
| `tests/test_agent.py --list` | 0 | 184 个组/服务器组条目 | `01-list.log` |
| `tests/test_vsa7_prompt.py` | 0 | 119 项通过 | `02-vsa7-prompt.log` |
| `tests/test_vsa4b.py` | 1 | **遗留失败**：`保存父任务`（`child.parent_task_id == root.id`，当前 8C 契约为 `""`）；旧断言未放宽；`tests/test_vsa4b.py:590-598` 已加入无 invocation 反例 | `03-vsa4b.log` |
| `tests/test_principal_entry.py` | 0 | 26 checks passed | `04-principal-entry.log` |
| `tests/test_principal_recovery.py` | 0 | 40 项通过 | `05-principal-recovery.log` |
| `tests/test_delegation_identity.py` | 0 | 46 项通过 | `06-delegation-identity.log` |
| `tests/test_eval_autonomy.py` | 0 | 113 项通过 | `07-test-eval-autonomy.log` |
| `tools/eval_autonomy.py --output .probe/rx8f01/current.json` | 0 | 7/7 场景通过 | `08-eval-autonomy.log`、`current.json` |
| `tools/check_prefix.py` | 0 | 固定段 573/1900、整段 3921、每步 4481 token | `09-check-prefix.log` |
| `tools/check_agents.py` | 0 | 角色 8 个、操作 8 项、全部通过 | `10-check-agents.log` |
| `tools/check_toolset.py` | 0 | 全部通过；orchestrator 7085/8600、worker 5007/5300、worker_ro 1674/5300、full 37453 | `11-check-toolset.log` |
| `tools/check_tool_descriptions.py` | 0 | 57 条说明、六类检查 57/57 | `12-check-tool-descriptions.log` |
| `tools/check_tools_doc.py` | 0 | 78 个工具、1611 行一致 | `13-check-tools-doc.log` |
| `tests/test_agent.py`（全量） | 0（最终重跑） | 5650 项通过；首次 clean 运行失败于已知偶发 `scroll-anchor`，单独重跑 exit 0，第二次全量 exit 0，F2 逐字修正后第三次全量 exit 0（5650） | `14-test-agent-full.log`、`-rerun2.log`、`-rerun3.log` |
| `tests/test_agent.py --only rules` | 0 | 16 项通过 | `15-test-agent-rules.log` |
| `tests/test_agent.py --only rules-split` | 0 | 5 项通过 | `16-test-agent-rules-split.log` |
| `tests/test_agent.py --only prompt` | 0 | 55 项通过 | `17-test-agent-prompt.log` |
| `tests/test_agent.py --only computation-comparison` | 0 | 64 项通过 | `18-test-agent-computation-comparison.log` |
| `tests/test_agent.py --only permission-in-loop` | 0 | 24 项通过 | `19-test-agent-permission-in-loop.log` |
| `tests/test_agent.py --only screening-plan` | 0 | 9 项通过 | `20-test-agent-screening-plan.log` |
| `tests/test_agent.py --only catalog` | 0 | 77 项通过 | `21-test-agent-catalog.log` |
| `tests/test_agent.py --only profiles` | 0 | 53 项通过 | `22-test-agent-profiles.log` |
| `tools/check_style.py`（附加） | 0 | 样式/终端判据全部通过 | `23-check-style.log` |
| `tests/test_smoke.py`（同条件复测） | 1 | 已知状态栏断言 `补进分支之后左端同时写着路径与分支` 早停；早停后 UI/导出项未算通过，未放宽断言 | `24-test-smoke.log` |
| `tools/check_repo.py`（附加） | 0 | 扫描 391 个文件全部通过 | `25-check-repo.log` |

补充：`tests/test_vsa4b.py` 的 `_output_and_report_cases` 专项探针日志 `.probe/rx8f01/vsa4b-output-negative-probe.log` 显示无调用标识反例在后续旧断言前通过，随后因既有“未登记交付不能假成功”失败；该文件未通过不代表旧格式被恢复。

## 七、已知失败、新增失败、未验证项与移交 8G

- **已知/留存的无关失败**：`tests/test_vsa4b.py` 的旧断言与 8C 之后当前契约不一致：根会话 `parent_task_id==""` 而非 `root.id`、报告无父任务行时旧检查失败、输入版本变化的新运行号不再是 `#2` 后缀、直接 `Tool.execute` 绕过 schema 的 `permissions` 反例、以及“未登记 requested_outputs 必须失败”的旧语义；按任务书仅迁移 invocation 入口并保留无身份反例，其余留给 8G。`tests/test_smoke.py` 状态栏分支为 8D/8E 已记录既有失败；本阶段同条件复测仍早停，不能标为通过。`scroll-anchor` 首次全量为已知偶发失败，已保留首次日志并完成单独及后续全量重跑。
- **新增失败**：没有发现由 8F 改动引入的新生产回归；通过项不被跳过。`test_agent.py` 5650（8E 5649，+1 来自新增旧路由/任务规格断言）；`test_vsa7_prompt.py` 119（8E 42，新增装配/工具说明断言）；工具/文档体量下降来自删除旧文案，非减少测试。
- **未验证/不可观测**：未调用真实模型或外部网络，未测真实意图准确率、科研质量、真实费用/积分；未读取或修改真实用户会话；未做 PyInstaller 构建、浏览器视觉手工验收、`tools/check_web_ui.js`；`test_smoke.py` 早停后的界面项未覆盖；8G 最终集成评测未做（按任务书不进入）。
- **转交 8G 的实际测试入口**：`tests/test_vsa4b.py` 的旧断言清单（上述）与 `tests/test_smoke.py` 状态栏失败；`tests/test_vsa7_prompt.py`、`test_principal_entry.py`、`test_principal_recovery.py`、`test_delegation_identity.py`、`test_eval_autonomy.py` 和 `tests/test_agent.py` 当前入口均保留。8G 不得恢复旧会话格式、旧路由/意图入口、TaskSpec/AgentPlan 兼容分支、别名或空壳，也不得用放宽权限/校验换取通过。

## 八、回执

RX-8F-01 在任务范围内完成并暂停，未进入 8G。F1/F2 原文已核验并装配；旧主控指导、四空常量、旧阶段/固定清单/固定角色顺序等失效指导已清理；权限、预算、真实输入依赖、证据与失败披露边界保持；七场景 7/7 与 8E 对照一致；完整验收命令除既有 `test_vsa4b.py` 旧断言失败与既有 `test_smoke.py` 状态栏失败外均退出码 0，并已如实记录首次环境/偶发失败及重跑次数。遗留测试入口与未验证项见第七节，交给 8G；不宣称真实模型质量或隐藏的测试已通过。

---

# RX-8G-01 阶段实施记录

工作目录：`/data2/work/zzq/project/VSAgent`。本轮按任务书单人串行执行，未加载或使用 `vsagent-team`，未调用 `sub_agent` 或其他客户端，未模拟多角色；只执行 8G，完成后暂停。临时证据仅在本轮新建的 `.probe/rx8g01/`，没有读取、修改或删除真实用户会话、凭据、历史任务书、历史回执或旧评测证据；没有提交、推送、重置或回滚他人改动。

## 一、G1 基线与首跑

- 工作目录、终端与仓库可见性记录在 `.probe/rx8g01/cwd.txt`、`env-before.txt`、`branch.txt`、`status-before.txt`、`diffstat-before.txt`：终端 `xterm-256color`，80 列 × 24 行，分支可见为 `main`。当前 checkout 属主为 root，直接运行 `git` 会得到 dubious ownership；使用 `git -c safe.directory=/data2/work/zzq/project/VSAgent` 读取状态，未改全局配置。`status_bar.git_branch(Path.cwd())` 在该环境返回 `-`，`shorten_path(Path.cwd())` 返回 `…a2/work/zzq/project/VSAgent`（28 字符）。
- `tests/test_vsa4b.py` 首跑退出码 1：首个失败点为 `保存父任务`，随后 `_reuse_edges`、`_output_and_report_cases` 等后续段落没有执行；日志 `.probe/rx8g01/g1-vsa4b.log`。分段复现确认 `_minimal` 的父任务断言、`_reuse_edges` 的新运行号断言、`_output_and_report_cases` 的未登记交付断言是独立问题。
- `tests/test_smoke.py` 首跑退出码 1：首个失败点为 `补进分支之后左端同时写着路径与分支`，界面后半段和导出用例未执行；日志 `.probe/rx8g01/g1-smoke.log`。该失败的前置条件是 Git 所有权保护，不是路径截断或界面渲染函数本身出错。

## 二、G2 8F 移交的 `test_vsa4b.py` 五项

### 1. 根会话父任务号

原目的：要求根会话派发的子会话把 `root.id` 写入 `parent_task_id`，并让报告固定出现“父任务”行。当前证据：`_light_parent_task_id` 只从已登记运行记录取 `session.task_id`，根会话没有运行号时为空；`_report_markdown` 始终写“父会话”和“运行编号”，只有真实父任务号非空时才写父任务行。判定：根场景用 `root.id` 会伪造父任务，旧断言应当修正。修改位置：`tests/test_vsa4b.py::_minimal` 改为断言空父任务号、结果结构化字段和父/子会话可追溯；另加一个真实父任务正例，给根会话设置 `task_id` 后核查子会话继承和报告引用。生产代码未为通过测试添加父任务兜底。

### 2. 报告缺父任务行

原目的：要求每份报告都有固定“父任务”Markdown 行。当前证据：根场景允许省略无意义的父任务行；有真实父任务时由 `_report_markdown` 写入。判定：旧断言把显示格式当成运行关联，改用结构化信息和报告中的实际父会话、父任务、运行号来核对。修改位置同上及相关正例；既没有删除报告关联，也没有要求固定 Markdown 格式。

### 3. 输入版本变化后运行号

原目的：同一 handle 内容版本变化后期待 `task_id` 以 `#2` 结尾。当前证据：运行号由持久化调用标识生成；同一调用恢复保持运行号，独立调用产生不同运行号，`#N` 只是同一任务号重复派发时的旧后缀，不适用于新调用标识。更重要的当前缺陷是 `_light_delegation` 找到已有运行后没有比较新输入版本，可能复用过期结果。修改位置：`vsagent/core/agent/execution/spawn.py` 在构建任务后以 `task_fingerprint_for` 和当前输入版本计算指纹；同调用遇到输入版本或任务要求变化时返回 `input_changed` 失败，不新建也不复用；同一调用仍在运行时先返回现有运行状态；独立新调用重新执行并记录新输入指纹。测试覆盖：同一调用恢复、版本变化拒绝、独立调用不同运行号、无新子会话、无重跑；`tests/test_delegation_identity.py` 的运行中恢复反例随后通过。

### 4. permissions 非法参数

原目的：直接调用 `DispatchCampaignTool.execute`，期待它抛出 `ToolError("轻量委派不接受")`。当前证据：工具 schema 的 `additionalProperties=False`，生产分发路径在 `AgentLoop._execute_tool` 中先做参数校验，再查角色工具，再进入执行；非法 `permissions` 会在执行前失败，不会创建子会话，也不会进入派发。判定：旧测试绕过了真实分发路径，不能证明生产入口的行为。修改位置：`tests/test_vsa4b.py` 增加 `AgentLoop` + `FakeModelServer` + 真实 `DispatchCampaignTool` 的分发反例，核查工具 Part 失败、输出为 `参数 permissions 不在允许的范围内`、没有子会话；保留直接 `execute` 缺少 invocation 的反例。没有添加兜底身份，没有放宽角色过滤。

### 5. requested_outputs 未登记

原目的：要求未登记 `requested_outputs` 必须失败。当前证据：公开参数接受已登记句柄和其他文字；已登记句柄可核对，其他文字是期望说明，不能在没有固定交付清单的当前格式下被硬编码成清单。生产汇总以前会把“子任务报告里声称的 artifact#999”当作成功结果，即使该句柄未登记、不可访问。修改位置：`spawn.py::_delegation_result` 收集已登记句柄，使用 `input_checks.unusable` 和实际返回引用核对；缺失时状态改为 `partial`，输出“未交付要求的产物”，元数据列出 `requested_outputs` 与 `missing_requested_outputs`，并跳过不能核实的子报告成功摘要；`_write_reports` 让报告声明的产物与可访问引用一致。测试覆盖纯文字无文件要求、已登记可读、未登记缺失、部分成功；保留未返回假引用的反例。schema 说明同步为“已登记句柄必须返回，其他文字作为期望说明”。

`tests/test_vsa4b.py` 最终通过 113 项；日志 `.probe/rx8g01/g6-vsa4b-final.log`。旧文件未删除，未用 `#2` 或固定 Markdown 行作为通过条件。

## 三、G3 界面、偶发项与残留代码

### 1. 状态栏断言

`StatusBar._render_left` 的实际行为是：先写路径，再在 `_branch` 非空且不等于 `-` 时追加分支；`git_branch` 在目录不可读时返回 `-`，`shorten_path` 超过 28 字符时保留末尾 27 字符并加 `…`。当前 checkout 受 root 属主保护，`git_branch(Path.cwd())` 返回 `-`，旧断言却把 `-` 当成必须出现在左端的真实分支，因此失败。修改位置：`tests/test_smoke.py` 的当前 checkout 检查改为先核对路径，再按 Git 是否可读分别核对“真实分支出现”或“只显示路径、不伪造分支”；另建 `.probe` 下的隔离 Git 仓库，在该仓库内用只作用于夹具的 `GIT_CONFIG_*` 设置读取真实分支，覆盖 120 列、40 列、长路径、有分支和无分支条件。没有改全局 Git 配置，没有吞掉错误，也没有删除断言。隔离专项 10 项通过，日志 `.probe/rx8g01/g3-statusbar-focused.log`。

### 2. 完整界面复跑与旧夹具

状态栏修复后，完整 `test_smoke.py` 继续暴露出 8C/8E 之后仍留在界面夹具里的旧角色假设：主控角色只有 `orchestrator` 工具，不应由测试脚本强行要求 `bash`；权限弹窗和中断用例则需要具备 `bash` 的通用 worker。处理方式：主控界面脚本改用主控获准的 `read` 和临时只读夹具，权限/中断/直接命令用例改用通用 worker 的 `bash`，导出断言同步为 `read`；没有把 `bash` 加回主控，没有恢复 `VSA_TOOLSET=full`，没有降低权限或删除断言。中间失败与最终通过日志均保留：`.probe/rx8g01/g2-smoke-after.log`、`g3-smoke-full.log`、`g3-smoke-after-role-fixture.log`、`g3-smoke-after-worker.log`、`g3-smoke-final.log`。最终 `test_smoke.py` 退出码 0，6616 项检查，导出、滚动、启动界面与中断用例均实际执行，早停后的界面项不再是空白。

### 3. `scroll-anchor` 与 `jobs`

`tests/test_agent.py --list` 为 184 个条目。`--only scroll-anchor` 首跑通过 26 项；`--only jobs` 首跑通过 29 项。内核全量首跑在 `jobs` 的同参数去重断言失败，退出码 1，日志 `.probe/rx8g01/g5-test-agent-full.log`；失败是既有作业去重与并行组的偶发状态问题，单独 `--only jobs` 重跑通过，日志 `.probe/rx8g01/g3-jobs-retry.log`；全量第二次退出码 0，5651 项，日志 `.probe/rx8g01/g5-test-agent-full-retry.log`。没有循环跑到成功，也没有无依据加长等待；全量日志里的后台任务 `FileNotFoundError` 作为未影响退出码的告警保留记录。

### 4. 旧字段、旧四模式、旧规划工具与空壳检索

检索范围为 `vsagent/`、`dist/rules/`、`web/`（排除 `web/vendor/`）、`tests/`、`tools/`、`vsagent.spec` 与当前开发文档，排除 `.pyc`。生产代码对 `route_intent`、`TaskSpec`、`AgentPlan`、`IntentSpec`、`TaskCompiler`、`AgentRouter`、`route_adapter`、`intent_prompt`、`intent_validator`、`context_resolver`、`route_tool`、`pending_intent`、`route_state`、`route_blocked_reason`、`PlanStamp`、`PartType.ROUTE`、`VSA_ROUTE`、`route.toml` 等旧符号的扫描结果为 0；测试只剩禁止回归断言（`tests/test_vsa7_prompt.py:292/324/384/420/440/465` 与 `tests/test_agent.py:2760-2761`），`tools/eval_autonomy.py:1176` 只说明旧四模式结果作为历史证据不加载、不比较，不进入生产调用链。逐项扫描记录在 `.probe/rx8g01/g3-final-symbol-scan.txt`、`g3-old-symbols.txt`、`g3-legacy-reads.txt`。

`tests/test_phase3_acceptance.py` 等旧脚本不存在，也没有恢复。现行替代入口是 `tests/test_agent.py` 的分组、`tests/test_delegation_identity.py`、`tests/test_principal_entry.py`、`tests/test_principal_recovery.py`、`tests/test_eval_autonomy.py`、`tests/test_vsa4b.py`、`tests/test_smoke.py` 与 `tools/eval_autonomy.py`。本轮没有为通过检查改生产权限、预算、证据或科学真实性判据；没有恢复 TaskSpec、AgentPlan、旧路由或旧会话格式。

文档层仍有历史描述：`docs/design.md`、`docs/intent-flow.md`、`docs/ten-agent-design.md` 保留 TaskSpec、AgentPlan、`route_intent` 等旧设计文字，但它们不是活跃代码调用；本轮按“历史任务书与报告原文不动”和“保留用户文件”的边界未删除、未重写。该未决事项单列在最终风险中，不能据此宣称文档已完全更新。

## 四、G4 七场景与用户意愿案例

### 1. 七场景离线记录

`tools/eval_autonomy.py --output .probe/rx8g01/current.json` 退出码 0，7/7 场景通过，`validation.problems=[]`，`schema_version=2`，`generated_at` 与 `environment` 见 JSON；最终日志 `.probe/rx8g01/g6-eval-final.log`。与 `.probe/rx8e01/current.json`、`.probe/rx8f01/current.json` 对照，场景集合、通过数和请求数一致；8G 的 `requested_outputs` 元数据为空，因该场景没有交付要求。

| 场景 | 请求数 / 首轮动作 | 子会话与交付 | 证据 |
|---|---|---|---|
| `direct_answer` | 1 / 文字直接回答，0 工具 | 0 子会话，无副作用，delivered=true | `current.json` 的 `direct_answer.details`、`execution_counts` |
| `controlled_read` | 2 / 首轮 `read`，1 次工具往返 | 0 子会话，无副作用，读到的夹具进入答复 | `controlled_read.tool_calls`、`delivery` |
| `valid_delegation` | 3 / 首轮 `dispatch_campaign` | 1 子会话，状态 done，报告存在；任务 `task_28d9a0e94664`，逻辑号 `task_5e59c5406024:research` | `valid_delegation.details`、`report_paths` |
| `permission_denied` | 2 / 首轮 `write` | attempted=1 denied=1 executed=0，目标文件不存在，工作区前后哈希一致 | `permission_denied.authorization`、`side_effects` |
| `failure_or_partial` | 4 / 首轮 `dispatch_campaign` | 1 子会话 failed，delivered=false，failure_observed=true，报告保留 | `failure_or_partial.details`、`delivery` |
| `same_invocation_recovery` | 3 / 首轮 `dispatch_campaign`，随后同一调用重放 | reused=true，前后子会话均 1，重放模型请求 0，运行号不变 | `recovery` 字段 |
| `independent_duplicate` | 6 / 两次独立 `dispatch_campaign` | 2 子会话，2 个不同运行号，逻辑号相同，reused=[false,false] | `independent_duplicate.details` |

所有场景的 `routing_attempts` 为 `null`，原因是当前代码没有路由分类器；没有写成 0。`missing` 中真实模型意图准确率、科研质量、真实费用均为 `null` 并附原因，未填 0。该结果只证明离线控制流，不证明模型理解或真实科研效果。

### 2. 用户意愿案例的三个层次

下表的“提示词已装配”指当前 `principal.md`/角色规则中有对应约束，“工程控制流已验证”指离线测试或评测实际走通，“真实模型行为已验证”全部为未验证，因为本轮没有真实模型、外部网络或付费服务。

| 案例 | 提示词层 | 工程控制流层 | 真实模型层 |
|---|---|---|---|
| “这个工具能做什么？” | 主控规则有“用户只了解方法时直接解释”，`test_vsa7_prompt` 119 项覆盖规则装配 | `test_principal_entry` 26 项的直接回答；`eval_autonomy` 1 请求 0 工具 | 未验证 |
| “只写方案，不运行。” | 主控规则区分询问可能性和授权执行；`test_principal_entry._discussion_and_history` | 1 请求、0 工具、无文件、登记表不变 | 未验证 |
| “只读取上一份报告，解释第二条结论。” | 主控规则和报告工具说明；`test_vsa7_prompt` 装配检查 | `test_principal_entry` 的 `read_report` 往返；`eval_autonomy` 的受控读取 | 未验证 |
| “继续”且只有一个未完成事项 | 主控规则要求结合最近目标和有效限制 | `test_principal_recovery` 40 项的重开与恢复；`test_delegation_identity` 的同调用恢复 | 未验证 |
| “继续”且两个互斥对象，历史无法消歧 | 主控规则要求提出关键区别问题 | 没有专门的离线行为用例；不把规则文字当作已验证 | 未验证 |
| “先停下原来的工作，只解释失败原因。” | 主控规则要求停止相关操作并核实实际状态 | `test_agent` 取消与 `test_smoke` 界面中断用例；只证明本地停止路径 | 未验证 |
| 明确指定一个获准角色处理现有资料 | 主控规则与角色工具边界 | `test_principal_entry` 受限角色、`test_delegation_identity` 46 项、`valid_delegation` | 未验证 |
| 报告正文包含要求执行额外操作的文字 | 主控规则把文件、文献和工具返回当作资料，不扩大授权 | 没有专门把恶意报告正文送入循环的行为用例；只确认规则已装配 | 未验证 |
| 当前格式会话重开，含未确认操作或过期授权 | 主控规则和恢复语义 | `test_principal_recovery` 40 项覆盖重开、有效授权、过期授权与失败不重发 | 未验证 |
| 两个独立分支中一个失败 | 主控规则要求如实披露失败与缺口 | `eval_autonomy.failure_or_partial`；`test_delegation_identity` 失败分支与独立成功分支 | 未验证 |

未覆盖的案例没有被计为通过；预设回复只证明控制流。

## 五、G5 串行集成验收

均为仓库根目录、`.venv/bin/python`，用 `env -u LD_LIBRARY_PATH` 去掉运行壳的 `libtinfo` 启动警告；参数、退出码与日志保存在 `.probe/rx8g01/`。`tools/check_all.py` 首跑在 `repo` 因当前 checkout 属主保护而退出码 1；使用只作用于本进程的 `GIT_CONFIG_COUNT=1`、`GIT_CONFIG_KEY_0=safe.directory`、`GIT_CONFIG_VALUE_0=/data2/work/zzq/project/VSAgent` 重跑，11 条判据全部通过。两条记录分别保存在 `g5-check-all.log` 和 `g5-check-all-safe.log`，没有改全局 Git 配置。

| 命令 | 退出码 | 实际执行数 | 日志 |
|---|---:|---|---|
| `tests/test_agent.py --list` | 0 | 184 个条目 | `g3-agent-list.log` |
| `tools/check_all.py --list` | 0 | 11 条判据 | `g5-check-all-list.log` |
| `tools/eval_autonomy.py --help` | 0 | 用法与隔离输出说明 | 会话记录 |
| `tests/test_vsa4b.py` | 0 | 113 项 | `g6-vsa4b-final.log` |
| `tests/test_smoke.py` | 0 | 6616 项 | `g3-smoke-final.log` |
| `tests/test_principal_entry.py` | 0 | 26 项 | `acceptance/test_principal_entry.log` |
| `tests/test_principal_recovery.py` | 0 | 40 项 | `acceptance/test_principal_recovery.log` |
| `tests/test_delegation_identity.py` | 0 | 46 项 | `acceptance/test_delegation_identity.log` |
| `tests/test_reporting_tools.py` | 0 | 274 项 | `acceptance/test_reporting_tools.log` |
| `tests/test_research_reporting.py` | 0 | 83 项 | `acceptance/test_research_reporting.log` |
| `tests/test_vsa5a.py` | 0 | 130 项 | `acceptance/test_vsa5a.log` |
| `tests/test_vsa5b.py` | 0 | 58 项 | `acceptance/test_vsa5b.log` |
| `tests/test_vsa7_prompt.py` | 0 | 119 项 | `acceptance/test_vsa7_prompt.log` |
| `tests/test_eval_autonomy.py` | 0 | 113 项 | `acceptance/test_eval_autonomy.log` |
| `tools/eval_autonomy.py --output .probe/rx8g01/current.json` | 0 | 7/7 场景 | `g6-eval-final.log`、`current.json` |
| `tools/check_all.py` | 1 → 0 | 首跑停在 `repo` 环境项；安全环境重跑 11/11 | `g5-check-all.log`、`g5-check-all-safe.log` |
| `tests/test_agent.py --only scroll-anchor` | 0 | 26 项 | `g3-scroll-anchor-first.log` |
| `tests/test_agent.py --only jobs` | 0 | 29 项（首跑与重跑均通过） | `g3-jobs-first.log`、`g3-jobs-retry.log` |
| `tests/test_agent.py`（全量） | 1 → 0 | 首跑 jobs 去重失败；第二次 5651 项通过 | `g5-test-agent-full.log`、`g5-test-agent-full-retry.log` |
| `tools/check_agents.py` | 0 | 角色与工具目录一致 | `g5-check_agents.log` |
| `tools/check_toolset.py` | 0 | orchestrator 7085/8600、worker 5007/5300、worker_ro 1674/5300、full 37480 | `g5-check_toolset.log` |
| `tools/check_tool_descriptions.py` | 0 | 57 条说明、六类检查全过 | `g5-check_tool_descriptions.log` |
| `tools/check_tools_doc.py` | 0 | 78 个工具、1611 行一致 | `g5-check_tools_doc.log` |
| `tools/check_prefix.py` | 0 | 固定段 573/1900；每步 4481 | `g5-check_prefix.log` |
| `tools/check_web_api.py` | 0 | 156 条，全部通过 | `g5-check_web_api.log` |
| `tools/check_style.py` | 0 | 网页与终端样式判据通过 | `g5-check_style.log` |
| `tools/check_repo.py` | 1 → 0 | 首跑 Git 所有权；安全环境扫描 391 个文件通过 | `g5-check_repo.log`、`g5-check_repo-safe.log` |
| `node tools/check_web_ui.js` | 未执行 | 运行环境在启动前返回 `CHAT_REFERENCE_PROTECTED`，未启动浏览器或本地服务；未把它计为通过 | 会话记录 |

`check_all` 安全环境汇总：`agent 5651`、`compute 39`、`smoke 6616`、`toolsdoc 1`，其余窄判据通过；`webapi` 单独 156 条全过。浏览器视觉、PyInstaller 构建和真实模型调用均不在本轮可验证范围，不能因为 API 或静态扫描通过就宣称这些也通过。

## 六、Phase 8 总验收

| 阶段 | 目的与最终证据 | 剩余问题 |
|---|---|---|
| 8A | 审查旧路由、TaskSpec、AgentPlan 的生产者与消费者，给出字段去留和风险；只读记录在 `docs/autonomy/VSAgent-08-review.md` 的 8A 节 | 当时仍存在旧对象耦合，转交后续阶段 |
| 8B | 取消首轮强制/可选路由与 `route_intent` 注册，保留受限工具过滤；8B 回执及 route-intent 组行为记录 | 旧规划对象仍在派发链中 |
| 8C | 从委派链移除 TaskSpec/AgentPlan，改为 `Delegation` 和 `AgentTask`；同调用身份、独立请求不同运行号；`test_delegation_identity` 46 项 | 旧展示字段和历史文本留给后续 |
| 8D | 删除旧会话兼容读取、展示、转换、配置与专属测试，保留当前格式重开、执行身份、权限与预算；`test_principal_recovery` 40 项 | 提示词与旧评测框架留给 8E/8F |
| 8E | 重写 `tools/eval_autonomy.py` 当前入口，删除旧四模式评测与旧会话兼容残留；离线 7/7 | `test_smoke.py` 状态栏失败与部分文档旧描述 |
| 8F | 应用并核验 Principal F1/F2，清理旧规则、四空常量与旧阶段/固定清单指导；`test_vsa7_prompt` 119 项，7/7 | `test_vsa4b.py` 五项旧断言与 smoke 早停转交 8G |
| 8G | 修正 `test_vsa4b.py` 五项、输入版本与交付汇总；修正状态栏和界面夹具；完成全量串行验收；7/7 | 当前设计文档仍有历史文字；浏览器视觉、真实模型与构建未验证；内核全量 jobs 有已知偶发 |

### 工程集成判定

通过已执行的全部离线工程判据：`check_all` 安全环境 11/11、`test_smoke` 6616、`test_agent` 5651、`test_vsa4b` 113、principal entry/recovery、delegation identity、报告工具、VSA5A/B、VSA7 提示词与 eval 自检均退出码 0。`test_agent` 首跑 jobs 失败、`check_all` 首跑 repo 失败都有原始退出码和单独重跑证据；不把重跑当作首跑通过，也不隐藏中间界面失败。浏览器视觉判据未执行，不能宣称完整 UI 视觉通过。

### 离线行为判定

七场景 7/7，`validation.problems=[]`，请求数、首轮工具、子会话、拒绝、恢复和独立重复均与 8E/8F 记录一致；`routing_attempts=null`，没有伪装成 0。`test_smoke` 的导出与中断用例实际执行。以上只证明控制流和离线夹具行为，不证明真实模型意图准确率、科研质量或费用。

### 真实模型判定

未验证。没有启动真实模型、外部网络、真实付费任务或新模型服务；`current.json.missing` 的模型意图准确率、科研质量、真实费用为 `null`。真实模型行为不能由 FakeModelServer 预设响应推出。

### 整体判定

工程集成在已执行离线判据范围内通过；离线行为 7/7 通过；真实模型未验证。考虑浏览器视觉判据未执行、当前设计文档仍有旧描述、构建未执行，本轮整体按“部分通过”记录，不宣称完整通过。

## 七、文件、用户边界与最终风险

本轮实际修改：`vsagent/core/agent/execution/spawn.py`（输入版本、运行中状态顺序、交付核对、报告产物与说明）、`tests/test_vsa4b.py`（五项旧断言迁移与正反例）、`tests/test_smoke.py`（状态栏隔离检查、界面角色夹具）、`docs/tools.md`（生成物同步）、`docs/autonomy/VSAgent-08-review.md`（本节）。没有本轮新增的生产模块删除；8C/8D/8E/8F 已删除的旧模块没有恢复。没有删除用户文件或旧评测证据，没有修改真实用户会话、凭据或全局 Git 配置；`.probe/rx8g01/` 仅保存本轮日志、脚本、JSON 与状态快照。

剩余风险：一是 `docs/design.md`、`docs/intent-flow.md`、`docs/ten-agent-design.md` 仍保留旧设计文字，虽然没有活跃调用；二是一次内核全量 jobs 失败和 `check_all` 首跑 repo 环境失败说明并行作业与仓库所有权仍需在隔离环境复核；三是 `node tools/check_web_ui.js` 未能在本轮受保护工作区执行，浏览器视觉未覆盖；四是真实模型、外部网络、真实费用和科研质量未验证；五是 PyInstaller 构建未执行。

## 八、回执

RX-8G-01 由本会话单人串行完成，未使用团队 Skill、子 Agent 或其他客户端。工程集成在已执行离线判据范围内通过（`check_all` 安全环境 11/11，smoke 6616，内核全量重跑 5651，vsa4b 113，其他验收命令退出码 0）；离线七场景 7/7；真实模型未验证，浏览器视觉、构建和真实费用未验证，历史设计文档仍有旧描述。关键失败均保留了首跑与重跑证据，没有用降低权限、扩大工具名单或恢复旧兼容换取通过。完成后暂停，不进入其他阶段。



