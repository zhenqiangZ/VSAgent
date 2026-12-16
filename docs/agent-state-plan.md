# 路由、任务状态与报告注入修复计划

日期：2026-12-16

依据：

- `ses_0001` 第 9 轮「开始微调」的会话记录：20 个 step、26 次工具调用、0 次派发
- `ses_0001` 日志中的 `validator.delivery`、自动修复与失效记录
- `ses_0018` 第 2 轮中 `artifact#6` 的登记与读取异常
- 先前关于 `AgentReport`、`TaskCheckpoint`、意图分类、`ProgressGuard`、`resolve_inputs`、上下文分层与效率评测的改造方案

先前方案中的 `vsagent/core/agent/domain/route_intent.py` 路径不存在，路由工具入口是 `vsagent/core/agent/planning/route_tool.py`。

## 一、问题归并

| 问题组 | 会话证据 | 代码位置 |
| --- | --- | --- |
| 路由失败后无法在同一轮重试 | `route_intent` 引用失效的 `artifact#12` 后返回澄清，`_route_pending` 被清空，后续工具集不再包含 `route_intent`；模型多次在推理中准备重新调用，实际只能继续调用 `task`、`registry`、`grep`、`read` | `planning/intent_validator.py`、`planning/context_resolver.py`、`planning/route_tool.py`、`execution/loop.py` |
| 交付闸门与自动修复留下矛盾状态 | `repair_round=8`、`campaign_state=critical_review`；`artifact#12`、`receptor#14`、`artifact#33`、`artifact#34`、`artifact#4` 失效，`completed` 记录带 `stale_reason="交付闸门未通过"`，`task_state.done` 仍显示这些内容已完成 | `validators/output_contract.py`、`execution/repair.py`、`execution/spawn.py`、`models.py` |
| 进展保护被状态更新打断 | 第 9 轮包含 9 次 `task` 更新和 16 次查询核对，`idle_streak` 被 `task` 更新反复重置，最终 20 步没有产出 | `execution/loop.py` |
| 跨轮报告信息不足 | `_completion_record()` 不保留报告摘要与路径，`TaskState.render()` 不显示结论、限制与未决问题，主控只能重新读取报告 | `execution/spawn.py`、`models.py`、`planning/context.py` |
| 同角色新增子目标复用判断不准确 | `active_roles()` 按角色名做减法，`continue` 增加同一角色的新子目标时，旧完成记录可能遮蔽新子目标 | `planning/decision.py`、`planning/route_adapter.py`、`planning/task_context.py` |
| 输入前置条件缺少统一预检 | `prepare` 产物说明中的 `ligand.pdb` 要求未进入路由前校验；失效对象、不兼容受体到派发阶段才暴露 | `planning/input_binding.py`、`validators/inputs.py`、`validators/task_precondition.py`、`planning/agent_router.py` |
| 产物登记后内容变化 | `ses_0018` 的 `artifact#6` 被 registry 标为「文件在，内容与登记时不同」，明细读取失败 | `state/ledger.py`、`domain/listing.py` |
| 主题封存摘要丢失关键信息 | 封存后的主题只保留截断摘要，原文退出 RECENT，后续追问需要重新调用 `recall_event`、`registry` 或 `read` 找回 handle、路径与关键数字 | `state/event_log.py`、`planning/context.py` |

## 二、P0：解除阻断链

### 2.1 `route_intent` 支持失败后重试

涉及文件：

- `vsagent/core/agent/planning/context_resolver.py`
- `vsagent/core/agent/planning/intent_validator.py`
- `vsagent/core/agent/planning/route_tool.py`
- `vsagent/core/agent/execution/loop.py`

修改要点：

1. `ContextBundle` 增加对象状态映射，记录每个 handle 的状态，包括可用、失效、被替代、待重新验证。当前 `ledger.entries()` 默认只返回可用条目，验证器无法区分「失效」与「不存在」。
2. `IntentValidator._references()` 输出结构化问题：`handle`、状态、同类可用候选与建议动作。对象失效时返回明确提示，例如「`artifact#12` 已失效，可用候选为 `artifact#32`；使用 3POZ 时可用 `receptor#11` 重新定义口袋」。
3. `loop._apply_route_decision()` 在澄清与校验失败时保留有限次数的重试状态，下一步继续向模型提供 `route_intent`，重试次数用完后才关闭并给出阻塞说明。
4. 后续步骤提示写明「请使用有效对象重新调用 `route_intent`，剩余重试 N 次」，避免继续显示「第一步调用」。
5. 对重复的相同无效调用执行参数级去重，结果说明为何被跳过以及可改哪些参数。

验收：

- 首次路由引用失效 handle 后，下一步仍能调用 `route_intent`。
- 使用有效 `receptor#11`、`ligandset#1` 重试后，任务规格编译成功并完成派发。
- 重试耗尽时直接进入阻塞答复，不出现 20 步查询与状态更新循环。

### 2.2 验收、失效与任务状态保持一致

涉及文件：

- `vsagent/core/agent/validators/output_contract.py`
- `vsagent/core/agent/execution/repair.py`
- `vsagent/core/agent/execution/spawn.py`
- `vsagent/core/models.py`

修改要点：

1. 交付闸门缺少某个交付物时，只让受影响的目标角色与验收项进入阻塞，停止反复失效无关上游产物。
2. `TaskState.invalidate_completed()` 与 `TaskState.render()` 同步显示失效状态；带 `stale_reason` 的记录不再以普通完成项出现在 `done` 区域。
3. `task_state.done` 从完成记录派生或在校验时对齐，减少自由文本与 `completed` 记录不一致。
4. 自动修复达到上限后写入明确的待用户决定项，同一失败指纹不再重复触发失效与重派。
5. `research_scope`、`available_inputs`、`input_bindings` 写入前核对当前可用条目；失效 handle 不再作为可用输入展示。

验收：

- 自动修复流程不会把 `artifact#12`、`receptor#14`、`artifact#33` 等上游产物成组失效。
- 失效记录在下一次任务渲染中明确显示，主控不会继续把它们当作有效输入。
- `AffinityModel` 缺失只阻塞对应交付项，任务保留在可解释的 `critical_review` 状态。

### 2.3 无进展状态更新计入空闲保护

涉及文件：

- `vsagent/core/agent/execution/loop.py`

修改要点：

1. `task` 调用没有改变目标、约束、完成项或阻塞项时，以及重复拦截的调用，计入 `idle_streak`。
2. 连续无进展的 `task` 更新触发已有的 `IDLE_FORCE_CLOSING` 与 `IDLE_EXIT` 控制。
3. 路由重试步骤单独计数，不挤占业务工具步数预算。

验收：

- FakeModelServer 连续发出无变化 `task` 调用时，流程在 5 至 7 个空闲步内收束。
- 正常完成任务后的单次状态写入不受影响。

## 三、P1：跨轮状态、复用与报告消费

### 3.1 报告摘要进入完成记录

涉及文件：

- `vsagent/core/agent/execution/spawn.py`
- `vsagent/core/models.py`
- `vsagent/core/agent/planning/context.py`
- `vsagent/core/agent/roles/contracts/agent.py`

修改要点：

1. 复用现有 `AgentReport` 字段，在 `_completion_record()` 中补充 `report_path`、精简 `summary`、`limitations`、`unresolved_questions`、`suggested_followups`、`report_status` 与 `report_revision`。
2. 摘要沿用 `_cap_report()` 的截断预算，不另写一套截断实现。
3. 完整报告继续保存在 `runs/reports/` 与登记表中；完成记录只保存结构化摘要与路径。
4. `TaskState.render()` 展示当前任务最近完成角色的摘要、报告路径、未决问题与失效标记。
5. 报告正文不整体写入 `TaskState` 或上下文；需要细节时通过 `read` 或 `registry` 查询。

验收：

- 任务完成后，`task_state.completed` 中存在摘要与报告路径。
- 下一轮上下文能够直接看到上轮结论摘要，普通追问不需要反复读取报告。
- `partial`、`failed`、`cancelled` 报告保留阻塞信息，不作为可复用完成记录。

### 3.2 报告注入上下文的保留与移除规则

注入位置固定在上下文的 TASK 层，渲染来源是当前任务的有效完成记录。完整报告不进入上下文。

| 场景 | 处理方式 |
| --- | --- |
| `new` 新任务 | 旧任务报告摘要立即移出上下文；报告文件与历史事件保留 |
| `modify` 修改任务 | 按 `goal_id` 与输入指纹保留仍适用的摘要；不再匹配当前子目标的摘要移出上下文 |
| `continue`、`resume` 延续任务 | 保留当前任务有效摘要，不重复复制；同一角色与 `goal_id` 重新完成后用新摘要替换旧摘要 |
| 完成记录失效，或 `stale_reason`、`invalidated` 出现 | 立刻移除摘要正文，上下文只保留一行失效标记与阻塞说明，避免旧结论继续被引用 |
| 子目标被删除、替换，或任务版本变化后不再匹配 | 下一次装配上下文时移除对应摘要 |
| 同一角色同一 `goal_id` 有新完成记录 | 仅保留最新 `revision` 与指纹对应的摘要，旧摘要退出上下文 |
| `close_topic` 封存主题 | 当前任务未结束时保留有效摘要；任务已经结束或终止时，摘要压缩为一行报告引用，正文退出 TASK 层 |
| TASK 层预算不足 | 先按有效性与所需度排序，将较早条目的正文降为一行报告路径引用；仍超出预算时移出 TASK 层，完整报告仍可按路径或 handle 查询 |
| 会话压缩或手动清理 | 按与 TASK 层相同的规则重建；当前任务的有效摘要保留，旧任务与失效摘要合并为路径引用 |
| 失败、部分完成报告 | 只保留阻塞与下一步摘要；同一角色重新完成、任务切换或失效后移除 |

约束：

- TASK 层是固定保留层，报告摘要必须设置条数上限与 token 上限；建议上限为 4 条、合计 1200 token，单条沿用 `_cap_report()` 预算，超出时依次降级为路径引用与移出 TASK 层。
- 上下文移除只影响模型可见内容，不删除 `runs/reports/`、登记表和会话状态中的追溯记录。
- `EVENT` 层主题摘要保持现有封顶规则，不复制报告摘要正文。

验收：

- 新任务、修改任务、失效记录、重复完成、封存主题与上下文压缩分别验证摘要退出或替换。
- 旧任务摘要不会出现在新任务的 TASK 层。
- 失效报告的结论正文不再进入上下文。

### 3.3 跨轮任务检查点与复用

涉及文件：

- `vsagent/core/agent/planning/decision.py`
- `vsagent/core/agent/planning/route_adapter.py`
- `vsagent/core/agent/planning/task_context.py`
- `vsagent/core/agent/planning/task_compiler.py`
- `vsagent/core/agent/execution/spawn.py`

修改要点：

1. 继续使用 `TaskSpec` 与 `TaskState` 保存任务规格与进度；跨轮检查点作为这些状态的序列化字段，包含当前 `goal_id`、输入绑定、指纹、阻塞项、下一步与报告引用，不再新建一套并行状态。
2. `TaskSpec.subgoals` 增加稳定 `goal_id`；目标文字改写或任务版本变化时沿用已有 `goal_id`。
3. `completed_roles()` 与 `active_roles()` 按 `goal_id`、角色、输入指纹与任务版本判断复用；`continue` 出现同角色新子目标时重新派发该角色。
4. `RouteAdapter.wire()` 与 `dispatch_campaign` 使用同一套复用规则，`task_patch.affected_roles` 仅在明确修改对应子目标时剔除旧记录。

验收：

- `continue` 增加同角色新子目标时重新派发。
- 未变化角色继续复用已有记录。
- 目标文字改写后不会因 `missing_subgoal` 被误判为验收失败。

### 3.4 产物登记完整性与读取

涉及文件：

- `vsagent/core/agent/state/ledger.py`
- `vsagent/core/agent/domain/listing.py`
- `vsagent/core/agent/execution/spawn.py`
- 亲和力模型产物登记与摘要读取模块

修改要点：

1. 子 agent 写入完成后统一核对指纹再登记；登记后继续改写同一路径时返回产物完整性错误。
2. registry 摘要读取按产物 `kind` 分派读取器，为 `kind=model` 等产物提供 manifest 约定或专用摘要读取。
3. 批量 `handles` 与 `detail` 的行为统一：要么逐项展开，要么明确要求单个 handle 并一次返回完整状态。

验收：

- 模拟登记后修改文件时，registry 返回一致性错误并阻止下游将其作为有效输入。
- `kind=model` 产物能够通过 registry 读取摘要。
- 批量查询失败时返回完整的状态列表。

### 3.5 主题封存的结构化输出与最近主题保留

涉及文件：

- `vsagent/core/agent/state/event_log.py`
- `vsagent/core/agent/planning/context.py`
- `vsagent/core/agent/state/topics.py`

修改要点：

1. `close_topic` 从自由文本改为结构化主题输出：模型填写 `conclusion`、`limits`、`open_issues`、`handoff`；内核从本主题步骤自动补齐产物 handle、报告路径、失败工具、关键计数与未决状态，模型摘要漏掉这些事实时由内核追加，不额外发起模型请求。
2. `Event` 保存结构化字段与完整主题记录；`context._event_lines()` 把 handle、路径、关键数字、未决项分别成行并各自设置预算，叙述文字沿用现有单行截断。完整记录保留在事件文件中，`recall_event` 支持按 handle、路径、关键词检索。
3. 最近两个已封存主题在 EVENT 层以高细节档显示结构化输出与关键步骤结果摘要，原始工具输出不整段进入上下文；单个主题设置 token 上限，超出时先压缩叙述文字，再改为报告路径与 handle 引用。
4. 新主题封存后滑动替换最旧的高细节主题；当前任务依赖的主题已在 TASK 层显示时只渲染一份，比最近两个主题更早但被当前任务依赖的主题继续保留在 TASK 层。
5. 与 §3.2 的报告摘要规则共用排序与压缩顺序：先压缩叙述，再改为路径引用，最后移出 TASK 层；`EVENT` 层主题摘要保持现有封顶规则，不复制完整报告正文。

验收：

- 封存包含多个产物与失败工具的主题后，后续上下文直接包含结论、产物 handle、路径、关键数字与未决项，无需额外 `recall_event` 或 `registry` 查询。
- 连续封存三个以上主题时，最近两个主题保留高细节输出，更早主题变为一行引用；当前任务依赖的旧主题仍可见且没有重复渲染。
- 长主题输出触发 token 上限时按规则压缩，完整事件记录与按 handle、路径、关键词检索保持可用。

## 四、P2：输入预检、能力声明与上下文边界

### 4.1 统一确定性输入预检

涉及文件：

- `vsagent/core/agent/planning/input_binding.py`
- `vsagent/core/agent/validators/inputs.py`
- `vsagent/core/agent/validators/task_precondition.py`
- `vsagent/core/agent/planning/agent_router.py`
- `vsagent/core/agent/execution/spawn.py`

修改要点：

1. 复用现有输入与前置检查，整理成统一结果：是否存在、状态、指纹、角色要求、替代候选与必须补充的前置角色。
2. 在 `RouteAdapter.wire()` 编译前后调用一次，在 `dispatch_campaign` 预览与确认前再调用一次。
3. 将 `ligand.pdb`、共晶配体、亲和力模型适用范围等限制加入输入要求，返回可执行动作，例如「使用 `ligand=03P:A:1023` 重新准备受体」。
4. 定义错误码：`missing`、`invalidated`、`stale`、`needs_prepare`、`incompatible_receptor`，写入工具结果与任务阻塞项。

验收：

- 失效输入、不兼容受体与缺失共晶配体在派发前返回确定性错误与修复建议。
- 路由阶段与派发阶段使用同一份检查结果。

### 4.2 角色与工具的机器可读能力信息

涉及文件：

- `vsagent/core/agent/roles/agents.toml`
- `vsagent/core/agent/roles/catalog.py`
- `vsagent/core/agent/domain/` 各工具声明
- `vsagent/core/agent/planning/agent_router.py`

修改要点：

1. 在现有角色与工具配置中补充输入种类、输出种类、前置角色与限制字段，供预检与路由直接读取。
2. 字段覆盖受体共晶配体要求、亲和力训练模型与数据范围、对接输入要求。
3. 保持工具说明四段格式与工具 token 预算；修改后运行 `python tools/gen_tools_doc.py`，再运行 `tools/check_tools_doc.py`。

验收：

- 路由不依赖工具名称或正则表达式推断输入输出。
- `tools/check_agents.py`、`tools/check_toolset.py`、`tools/check_tools_doc.py` 通过。

### 4.3 主控上下文与职责边界

涉及文件：

- `vsagent/core/agent/planning/context.py`
- `vsagent/core/agent/planning/intent_prompt.py`
- `dist/rules/agents/principal.md`

修改要点：

1. 保持现有 `LAYER_ORDER` 分层结构；TASK 层展示任务状态、失效标记、最近报告摘要与预检阻塞项。
2. 主控常规科研流程优先查看任务状态、registry 摘要与预检结果；文件级 `read`、`grep` 用于内容核验。
3. 调试用途作为显式模式处理，调试操作与科研任务派发分离。

验收：

- 典型跨轮追问减少对大量 `read`、`grep` 的依赖。
- 失效对象与未完成子目标在 TASK 层直接可见。

## 五、实施顺序与判据

1. 先完成 2.1、2.2、2.3，解除路由重试、状态矛盾与空转问题。
2. 再完成 3.1、3.2、3.3、3.4、3.5，补齐报告注入生命周期、跨轮复用、产物完整性与主题封存输出。
3. 最后完成 4.1、4.2、4.3，统一预检、能力元数据与主控上下文边界。
4. 在 `tests/test_agent.py` 增加判据并登记到末尾 `GROUPS`：
   - 失效 handle 后 `route_intent` 可重试并成功派发
   - 重复 `task` 更新触发空闲保护
   - 自动修复不再批量失效无关上游
   - 同角色新子目标重新派发、旧子目标复用
   - 完成记录保存摘要与路径，下一轮上下文包含摘要
   - 新任务、失效、替换与预算不足时报告摘要按规则退出
   - 预检拦截失效输入与缺失 `ligand.pdb`
   - `kind=model` 产物能够读取且登记后改写会被拦截
   - 封存主题的结构化输出包含产物 handle、路径与未决项，最近两个主题高细节保留且超出预算按规则压缩
5. 完成后运行 `python tools/check_all.py`、`python tests/test_agent.py`、`python tests/test_smoke.py`；修改 compute 相关代码时补跑 `python tests/test_compute.py`。
