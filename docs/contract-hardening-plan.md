# 显式约定与故障收束修复计划

> 方案稿，2026-12-25。基于 `ses_0091`、`ses_0095`、`ses_0096` 的复盘修订。相关背景见 `campaign-reliability-plan.md`、`agent-state-plan.md`。本文尚未实施。

## 1. 背景与判定

09:13 与 09:22 两次主控失败不是三个独立 bug，而是四个缺失约定的集中表现：

| 问题 | 当前机制 | 表现 |
| --- | --- | --- |
| 执行进度模型是隐式的 | `idle_streak`、`forced_closing`、`_read_only_step` 启发式 | 成功查询、权限失败、被收束拦下、其他失败被混成一类，原因只能靠提示文本区分 |
| 登记约定是“被拒才知道” | 校验器内散落的文件、manifest、parents 要求 | 模型唯一的学习方式是失败；文档是手抄副本，必然漂移且不全 |
| 任务交接没有约定 | `inputs` 只收句柄，自由文本 `task` 可以塞宿主路径 | 上游未登记时没有确定性出路，主控创建 `prepare(2)` 去访问不存在的工作区 |
| 轮次生命周期不持久 | 取消和异常退出缺少 `turn.done`，等待状态只在内存 | 外部取消或进程重启后父子会话停在 `running`，没有终态 |

根本解法是把这四件事从“提示词 + 报错试错”变成机器可查、可校验、可恢复的约定：

1. 每一步的进度类型和收束原因进入 `turn record`，可观测、可回放。
2. 产物登记契约有唯一数据来源，工具说明、参考、校验器缺项和预检入口都由它生成。
3. 委派只认已登记句柄或受控输入，缺口停在缺口，不靠跨工作区补登记。
4. 每条轮次退出路径都有终态事件，等待状态持久化并在重启后可判定。

## 2. 当前工作树基线

当前工作树中存在一批未提交改动，按本计划归并，不把其中的临时修补当作最终方案：

- `execution/loop.py` 已加入 `forced_closing` 复位和 `_closing_idle`，但仍用两个布尔和一个混合启发式，不能区分 `denied`、`read_only`、`blocked`、`failed`。
- `domain/registration.py` 的 `DESCRIPTION` 和 `dist/rules/references/preparation_methods.md` 已手抄一版登记要求；本计划改为单一契约源生成，删除重复维护。
- `roles/prompt.py` 已把脚本纪律扩展到 `prepare`，但仍是按角色名判断；本计划改为按 `bash_available and python_available` 能力判断。
- `tests/test_agent.py` 中“被收束拦下仍按空转计数直到上限”的新测试与新约定冲突，需改为验证 `blocked` 不改变计数。
- 上一轮已有未提交候选修复：`execution/loop.py` 的 `_mark_answer`（跳过 SAR 等过程段）、`execution/pocket_scope.py` 的根会话报告读取范围、`execution/spawn.py` 的报告提示、`domain/listing.py` 的登记路径提示，以及 `tests/test_answer_report_access.py`。这些按“待评审基线”处理，不视为已验收。
- 复核时发现旧 `.probe/workspaces` 可能残留旧版 `inputs.json`；回归验收应使用干净的 `VSA_WORKSPACES_ROOT`，避免把夹具残留误判为功能回归。
- 保留工作树中与 RT5 上下文、计量相关的无关改动，不回退、不混入本次计划。

## 3. 工作流与优先级

| 优先级 | 工作流 | 主要目标 |
| --- | --- | --- |
| P0 | 正式回答标记与子报告可读 | 防止 SAR 等过程段把正文降级；父会话能读取本家族子任务报告全文 |
| P0 | 执行循环显式进度状态机 | 用可观测的步类型和单一 `closing_reason` 消除误收束 |
| P1 | prepare 脚本优先执行纪律 | 多个可预见步骤写成一个可重复脚本，减少连续内联探测 |
| P1 | 登记契约单一来源、预检、路径容错 | 算之前知道契约，失败一次报全，路径按任务语义解析 |
| P1 | 交接只认句柄，禁止跨任务宿主路径 | 未登记产物不能跨任务补登记，缺口停在缺口 |
| P1 | 任务环境登记路径提示 | 任务会话不把不可读宿主路径当作可读文件展示 |
| P1 | 任务范围与步数预算（需产品确认） | 防止简单调研请求被默认扩成重型计算并耗尽步数 |
| P2 | 轮次终态、启动恢复、等待心跳 | 取消/异常/重启后父子都有明确终态和可恢复等待状态 |
| P2 | 完成声明与状态一致性 | 固定 `finish_task`、正文、交付物与 `partial/blocked` 的判定矩阵 |

前置阶段：先把 `reason`、步类型和指标字段写入 `turn record`，让验收指标先可测，再改行为。

---

## 4. P0-3：执行循环显式进度状态机

涉及文件：

- `vsagent/core/agent/execution/turn_record.py`
- `vsagent/core/agent/execution/loop.py`
- `vsagent/core/agent/execution/report.py`
- `vsagent/core/agent/execution/runtime_metrics.py`（按需记录事件）

### 4.1 步类型与记录结构

在 `turn_record.py` 增加：

```text
StepKind:
  progress   新产物/新句柄、变化的 task、成功的非只读调用
  read_only  成功且无新产物的只读查询
  denied     权限失败（角色未装配工具、越界路径、用户拒绝）
  blocked    被收束名单拦下
  failed     其他失败
```

新增 `StepOutcome`：

```text
step: int
kind: StepKind
tool_names: tuple[str, ...]
counts: dict[str, int]        # 各类型调用数量
reason: str                   # 具体原因，供报告与提示使用
closing_reason: str           # "" | "budget" | "idle"
```

`TurnRecord` 增加：

- `steps: list[StepOutcome]`
- `closing_reason: str`
- 保留 `exit_reason`，增加 denied 专用退出原因。
- `steps` 与现有 `tools` 并存：补序列化/反序列化默认值与旧状态文件兼容；`render_facts()` 不重复计数，报告聚合明确以 `steps` 为准（或明确 `tools` 的保留用途）。

`report.py` 增加聚合函数，直接从 `TurnRecord`/trace 统计验收指标，不再靠读提示文本猜原因。

### 4.2 每步分类规则

单次调用先分类：

1. 被收束名单拦下（`tool_meta["closing"]`）→ `blocked`；
2. 失败且 `failure_kind == permission` → `denied`；
3. 其他失败 → `failed`；
4. 成功且产生新 handle/artifact、改变 `task` 版本、或成功执行非只读调用 → `progress`；
5. 成功只读且无新产物 → `read_only`。

一步包含多次调用时：

- `StepOutcome.kind` 用于展示/汇总，按 `progress > denied > read_only > blocked > failed` 取值（`denied` 优先于 `read_only`，避免同一步的成功只读调用掩盖权限失败）；
- 计数器不只看 `kind`：按调用级事实保留 `has_progress` / `has_denied` / `has_read_only`，每个调用结果保留在 `StepOutcome.counts` 与 `tool_names` 中，报告可回放；
- `task` 的版本变化算 `progress`；无版本的重复 `task` 不算进展。

### 4.3 计数器与收束状态

计数器规则固定如下（按步内调用级事实判定，避免多调用步被单一 `kind` 吞掉）：

| 步级事实 | `idle_streak` | `denied_streak` | 解除 idle 收束 |
| --- | ---: | ---: | --- |
| 有 `progress` 调用 | 清零 | 清零 | 是 |
| 无 `progress`、有 `denied` 调用 | 清零 | +1 | 否 |
| 无 `progress`/`denied`、有 `read_only` 调用 | +1 | 清零 | 否 |
| 只有 `blocked` 调用 | 不变 | 不变 | 否 |
| 只有 `failed` 调用 | 清零 | 清零 | 否 |

- 只有 `read_only` 事实增加空转计数；同一步同时存在 `denied` 与 `read_only` 时按 `denied` 行处理，不计空转、不重置 `denied_streak`。
- `denied` 不触发空转收束，连续达到 `DENIED_LIMIT`（建议 3）后以专用退出原因结束，并提示：
  > 该工具/路径不在当前角色或范围，不要原样重试；换获准工具或停止。
- `blocked` 不计数也不解锁；必要时增加独立的收束停留上限防死循环，但不能混入 `idle_streak` 或 `denied_streak`。
- `denied_streak` 进入轮次状态与 `TurnRecord`，每轮开始清零。
- 空转收束的解除路径明确告诉模型：空转收束下，更新 `task`（目标/待办）即解除；提示里写“若确有新工作，先更新 `task` 再继续”。`task` 必须在收束工具名单中保持可调用。

收束状态只用一个字段表达：

```text
closing_reason ∈ {None, "budget", "idle"}
```

- `steps_left <= CLOSING_STEPS` → `budget`；
- 根会话连续只读达到 `IDLE_FORCE_CLOSING` → `idle`；
- 两者同时成立时显示 `budget`；
- 删除 `forced_closing`、`_closing_idle` 和并行的收束布尔；
- 工具限制、拒绝提示、`TurnRecord.closing_reason`、报告均由该字段生成：
  - `budget` 提示“本轮步数不足，不再派发新角色、不再开新计算”；
  - `idle` 提示“最近连续多步只有查询、没有新进展；若确有新工作，先更新 task 再继续，否则直接收尾”。

### 4.4 验收

- 用脱敏合成夹具回放 09:13 工具序列：
  - 包含两次未装配 `bash`、两次越界 `read/grep`、`task` 更新、`dispatch_campaign`；
  - 断言 `denied` 不增加 `idle_streak`，不触发收束，`task` 变化算 `progress`，`dispatch_campaign` 成功。
- 连续 7 个 `read_only` 步触发 `EXIT_IDLE`。
- 连续达到 `DENIED_LIMIT` 个 `denied` 步触发专用退出原因并给出纠错提示。
- 同一步包含成功只读调用与权限失败调用时，`denied_streak` 增加、`idle_streak` 不增加，不误触发空转收束。
- `blocked` 不改变 `idle_streak`、`denied_streak` 和收束状态。
- `budget` 与 `idle` 的拒绝提示、`TurnRecord` 字段分别断言，不再出现“还剩很多步却提示步数用完”。
- 现有未提交测试中“被收束拦下仍按空转计数到上限”的断言改写为新语义。

---

## 5. P1-2：prepare 脚本优先执行纪律

涉及文件：

- `vsagent/core/agent/roles/prompt.py`
- `dist/rules/agents/prepare.md`
- `dist/rules/references/`

### 5.1 按能力注入脚本纪律

`program_execution_discipline()` 中“把多个可预见步骤写成脚本、避免拆成多次 Bash 调用”的第一段改为：

- 只要 `bash_available and python_available` 就注入；
- 至少覆盖 `prepare`、`pocket` 及后续具备编程能力的计算角色；
- 不再只判断 `role == "pocket"`；
- 第二、三、四段仍按各自条件注入，不扩大无关提示。

### 5.2 prepare 规则边界

在 `prepare.md` 明确：

- 多个可预见步骤先写成一个可重复执行的脚本，再运行脚本；
- 单个命令只用于单步确认，或脚本报错后的定点排查；
- 只允许检查输入文件格式、`--help`、公开接口文档和参考库；
- 未经明确授权不读取第三方源码，不用 `inspect.getsource`、`dir` 浏览库实现；
- 保留“不例行探测环境”的原则，并把“确认实际数据格式”限定为读取授权输入样例，消除导则自相矛盾。

### 5.3 验收

- 有 bash+Python 的 prepare 请求包含脚本优先段落；
- 没有 bash 或 Python 时不注入该段；
- `prepare.md` 包含单命令使用边界、禁止未授权源码探测、输入样例确认范围；
- 合成 prepare 提示回归中，不再引导模型连续执行内联探测命令。

---

## 6. P1-1：登记契约单一来源、一次报全、路径容错

涉及文件：

- `vsagent/core/agent/domain/registration.py`
- `vsagent/core/agent/execution/pocket_scope.py`
- `vsagent/core/agent/roles/agents.toml`
- `dist/rules/references/preparation_methods.md`
- `vsagent/core/preparation/products.py`、`vsagent/core/preparation/batch.py`（复用写入器，按契约测试修正）

### 6.1 契约做成唯一数据来源

在 `registration.py` 定义不可变契约结构，例如：

```text
ProductContract:
  kind, purpose, stage
  required_files: tuple[RequiredFile]
  optional_files: tuple[RequiredFile]
  manifest: ManifestContract
  parents: ParentRule
  checklist: tuple[str]

ManifestContract:
  required_fields: dict[str, FieldSpec]
  records_rule: ...
  counts_rule: ...
  source_rule: ...
```

覆盖：

- receptor：`prepared_receptor`、`raw_receptor` 的目录结构、结构文件、PDBQT、搜索空间/box、manifest/report/params；
- ligandset：`prepared_ligand_set`、`ligand_set` 的目录、`manifest.json` 必填字段、`records` 规则、逐分子状态 `ok/warn`、`counts` 规则、`params_fingerprint`、`source`/parents；
- artifact：`file` 等短标识符规则。

由同一契约生成：

1. `RegisterProductTool.spec.description`；
2. 只读工具 `product_contract(kind, purpose)` 的输出；
3. prepare 提示和参考中的模板；
4. `_validate_prepared_receptor` / `_validate_prepared_ligand` 的缺项文案和 checklist。

删除手抄的 `DESCRIPTION` 扩展和 `preparation_methods.md` 中的重复字段清单；`preparation_methods.md` 只保留操作建议或由生成步骤同步。测试用同一生成函数校验工具说明和文档，不再手写 `EXPECTED_DESCRIPTION`。

### 6.2 工具描述枚举与用途

工具描述直接写出精确枚举：

- receptor：`prepared_receptor` 或 `raw_receptor`；
- ligandset：`prepared_ligand_set` 或 `ligand_set`；
- artifact：`file` 或短标识符，例如 `report`、`ligand_reference`，不能传中文整句；
- 明确 `purpose` 不是自然语言说明，不能把整句描述填入。

### 6.3 路径语义与容错

统一登记路径语义，推荐按任务语义解析相对路径：

```text
work → outputs → tmp → 任务根
```

- `outputs/...` 指向任务 `outputs/`，`work/...` 指向 `work/`；
- 命中后回显实际解析路径，并写入登记结果/错误信息（`resolved_path`）；
- 全部未命中时列出所有候选路径及存在情况；
- 只允许任务范围内的路径，继续拒绝符号链接和越界；
- `check_registration_path` 与正式登记共用同一解析器，保证权限层和登记层一致；
- 若保留“相对路径基于 `work/`”的旧语义，则工具说明、报错、参考必须完全一致，且每次错误返回实际解析出的绝对路径；当前方案采用任务语义解析，避免 `outputs/...` 被错误解析到 `work/outputs/...`。

通用 `read/write` 工具是否改变相对路径基准另行评估；本阶段先消除登记路径歧义，不扩大权限边界。

### 6.4 一次校验报全量

将“参数 → 路径 → purpose → 目录结构 → manifest 字段”的顺序短路改为聚合：

- 参数层：path、kind、purpose、parents、metadata 可判定问题一次收集；
- 产物层：目录不存在、缺少 `manifest.json`、缺少 `schema_version`、`stage` 不是 `prepared`、缺少 `counts`、`records` 格式错误、文件缺失等一次列出；
- 校验器不得在“缺少 manifest”处直接 `_fail_validation` 退出而看不到后续字段问题；
- 首次失败附该 `(kind, purpose)` 的完整 checklist 和最小 JSON 示例；
- 错误保留结构化 `issues`、`missing`、`error_code`，供指标统计。

### 6.5 预检入口

- 新增只读工具 `product_contract(kind, purpose)`：
  - 无路径、无写操作、无需发布；
  - 返回规范化 kind/purpose、必需目录结构、manifest 模板、parents 要求、checklist；
  - 加入 `agents.toml` 的 `prepare` 工具列表，并检查权限层/task grant 的只读放行。
- `register_product` 增加 `dry_run: bool = false`：
  - 复用同一校验器；
  - 不发布、不写登记表、不切换当前对象；
  - 返回 `resolved_path`、`issues`、`checklist`、是否可登记；
  - 用于 prepare 在正式登记前自查。
- `product_contract` 加入 `agents.toml` 后需同步检查角色工具清单、只读权限/task grant、工具 schema token 预算测试（`test_reporting_tools.py`、`test_vsa7_prompt.py`）及 `docs/tools.md`。

### 6.6 产物写入与登记完成约束

- prepare 一开始就按登记布局写入：
  - `outputs/prepared_receptor/`
  - `outputs/prepared_ligand_set/`
- 复用已有产物写入器，不让模型凭描述手拼 manifest：
  - `vsagent/core/preparation/products.py:write_receptor_product`
  - `vsagent/core/preparation/batch.py` 的 prepared 配体集写入/批处理流程
- 不在完成后才把平铺文件重新拆装成目录。
- prepare 工作流和收尾事实展示中区分：
  - 已登记 handle；
  - 已生成但未登记文件；
  - 未登记时的拒绝原因与缺项。
- 下游需要的正式准备产物未完成登记时，不得把本轮表述为成功；应在最终答复和任务状态中明确未完成/阻塞，并列出未登记文件。
- 最终答复以 `register_product` 实际成功或失败结果为准，不能把“已生成文件”说成“已交付 handle”。

### 6.7 验收

- `register_product(path="outputs/...")` 能正确解析到任务 `outputs/`；错误信息显示候选与实际路径；
- purpose 传入整句时，首次错误即列出合法枚举和完整 checklist；
- 同时缺少 manifest、`schema_version`、`counts`、`stage` 时一次全部报告；
- `product_contract` 返回内容与工具描述、校验器、参考模板一致；
- 现有写入器生成的 receptor/ligandset 产物可通过 `dry_run` 和正式登记；
- 未完成登记时返回非成功状态，最终答复可区分已登记与未登记项。

---

## 7. P1-3：禁止跨任务宿主路径交接

涉及文件：

- `vsagent/core/agent/execution/spawn.py`
- `vsagent/core/agent/execution/projection.py`
- `vsagent/core/agent/execution/sandbox.py`
- `vsagent/core/agent/execution/workspace.py`
- `dist/rules/agents/principal.md`

`ses_0096` 看不到 `ses_0095` 文件不是文件丢失，而是 bwrap 只绑定当前任务工作区，这是正确的隔离边界，不能放开去挂载其他 `ses_*` 工作区。

### 7.1 派发参数只接受已登记引用

- `inputs` 继续只接受纯句柄；
- 在 `dispatch_campaign` 构造任务前扫描进入子任务提示的自由文本：
  - `task`；
  - `inputs[].description`；
  - `requested_outputs` 中的自然语言说明；
  - 会继承给子任务的约束文本。
- 检测：
  - `~/.vsagent`、`$HOME/.vsagent`；
  - `~/.vsagent/workspaces/ses_*`；
  - 跨任务宿主绝对路径；
  - `ses_*`、其他任务 `task_*` 等外部执行引用。
- 检测模式只匹配真实的路径/执行引用形态（如 `~/.vsagent`、`$HOME/.vsagent`、`workspaces/ses_*`、`runs/reports/ses_*`、跨任务绝对路径）；不要仅凭裸 `ses_` / `task_` 子串拒绝普通文本、URL、PDB ID 或合法任务相对路径；平台生成的上下文与用户明确提供的附件说明设例外。
- 命中即拒绝，不创建子会话、不启动 campaign，提示：

> 跨任务工作区不可见，也不属于本任务输入。请使用已登记 artifact/输入句柄，或先用 `register_product` / `register_artifact` 登记，或由平台按授权复制为本次输入。

### 7.2 缺登记产物停在缺口

- 下游 docking 缺少 `prepared_receptor`、`prepared_ligand_set` 时直接返回阻塞状态；
- campaign 层把缺失项记录为未决输入，写入派发结果、`TurnRecord` 和会话状态；
- 明确告诉主控：
  - 不能派一个只能看到新工作区的 `prepare(2)` 去“补登记”；
  - 未登记产物不能跨任务引用；
  - 要么在原任务工作区内完成登记，要么由平台按授权把文件复制到新任务的 `inputs/` 后再作为输入使用。
- `principal.md` 写死：
  - 委派输入只能是已登记句柄，不能是其他任务的宿主路径；
  - 不能用新任务补登记旧任务工作区文件；
  - 缺口如实告诉用户。

### 7.3 确定性重试路径

如果确实要支持重试：

- 同一 `logical_task_id` 的后续 attempt 可以显式读取自己上一次 attempt 的输出；
- 通过工作区清单显式挂载/复制为只读输入，例如 `inputs/previous_attempt/`，记录来源和版本；
- 登记仍只允许从当前 attempt 的工作区产出合规目录，不放开跨 `logical_task_id` 访问；
- 不同逻辑任务即使文本相似，也不能读取前一个任务工作区；
- 不以放开 `sandbox.py`、挂载其他 `ses_*` 目录的方式实现续作或补登记。

### 7.4 复核子任务读取自身 `inputs.json`

补充排查并修复 `ses_0096` 读取自身 `inputs.json` 被拒的问题：

- 确认子任务工作区根、`work/`、`inputs/` 的读写范围；
- 确认 `inputs.json` 位于本任务可读范围，且路径解析不误落到 `work/inputs.json`；
- 确认沙箱绑定当前任务根、`work`、`outputs`、`tmp`、`inputs`/参考资料后可读；
- 增加回归：子任务能读取自己的 `inputs.json`，仍不能读取其他 `ses_*` 工作区。

### 7.5 验收

- 含宿主路径的 `task` / `description` 派发在创建子会话前被拒绝；
- 合法纯句柄输入正常通过，未登记缺口返回 `unresolved` 和明确下一步；
- docking 缺 handle 时不会新增 `prepare(2)`；
- 子任务可读自身 `inputs.json`；
- 跨任务路径仍被沙箱拒绝，不因本次修改放开目录隔离；
- 同一 `logical_task_id` 后续 attempt 只读访问自己上一次输出，其他逻辑任务不可访问。

---

## 8. P2-1：轮次生命周期持久化与终态

涉及文件：

- `vsagent/core/agent/execution/loop.py`
- `vsagent/core/agent/execution/host.py`
- `vsagent/core/session_manager.py`
- `vsagent/core/models.py`
- `vsagent/core/agent/execution/spawn.py`
- `vsagent/core/agent/execution/report.py`
- 前端状态展示及相关测试

### 8.1 所有退出路径写 `turn.done`

- 抽出统一、幂等的轮次终结函数，保证每个 message/turn 恰好发一次 `turn.done`；
- 覆盖：
  - 正常完成；
  - 用户取消；
  - 异常失败；
  - `run_bash` 路径；
  - 等待批准（若保留暂停语义，事件带 `reason=awaiting_approval`、`resumable=true`）。
- payload 至少包含：
  - `session_id`、`message_id`；
  - `reason`（`normal/cancelled/error/interrupted/awaiting_approval/...`）；
  - 与 `exit_reason` 对应的可读标签。
- 删除当前“取消/等待批准直接跳过 `_finish` 所以不写 `turn.done`”的分支；相应调整状态机和 UI 消费方式，避免把等待批准误判为轮次结束。

### 8.2 启动恢复

- 启动加载状态时扫描所有 `running` 会话：
  - 没有活跃进程 → 状态设为新增的 `interrupted`（同步 `AGENT_STATUSES`、`models.py` 序列化默认值、旧会话读回兼容和 UI 状态映射）；
  - 若该轮已有 assistant message 但没有终态事件，补写一条 `turn.done`，`reason="process_restart"`；
  - 恢复操作幂等，已有终态事件的不重复补写；
- 状态说明明确写“上次进程退出时仍在运行”。

### 8.3 父会话等待持久化与心跳

- 在 `Session` 增加持久化 `wait_state`：
  - 等待的子会话 id / campaign id；
  - 当前子步数、最近活动时间、开始时间；
  - `waiting | done | interrupted | failed`。
- `dispatch_campaign` 等待期间定期更新心跳并落盘；
- 界面据此显示“等待 `ses_0096` 第 10 步”而不是只显示 running；
- 重启后：
  - 子会话已有持久终态：按终态恢复父等待结果；
  - 子会话无活跃进程且仍为 running：先标 `interrupted` 并补终态事件，父等待明确失败/中断，不永久悬挂；
  - 清理 `wait_state` 并给父轮写入 `turn.done`。

### 8.4 验收

- 正常、取消、异常、进程重启四条路径都产生带 `reason` 的 `turn.done`；
- 启动扫描后没有 `running` 且无活跃进程的悬挂会话；
- 父会话等待子会话时持久化 `wait_state`，界面可看到子会话当前步数；
- 重启后父会话等待有明确终态，不再靠缺失事件推断；
- 重复启动扫描不重复补写终态事件。

---

## 9. 指标与离线回放

### 9.1 验收指标

先把以下指标写入 `TurnRecord`/报告/运行时指标，再比较修复前后：

| 指标 | 计算方式 | 数据来源 |
| --- | --- | --- |
| 空转收束触发次数 | `closing_reason == "idle"` 的轮次数 | `TurnRecord`、事件 |
| denied 步占比 | `StepOutcome.kind == "denied"` 或含 `denied` 调用的步数 / 工具步总数 | `TurnRecord`、trace |
| 登记首次成功率 | 每个登记目标首次 `register_product` 调用成功数 / 登记目标数 | 工具结果与 `TurnRecord` |
| 登记平均往返次数 | 成功登记前的 `register_product` 调用次数均值 | trace、登记元数据 |
| 无 `turn.done` 的悬挂会话数 | 启动恢复后仍无终态的轮次数 | trace、启动恢复报告 |
| 有正式回答的完成轮次 | 正式回答非空的完成轮次数 / 完成轮次数 | `TurnRecord`、报告 |
| 父会话可读的子报告比例 | 父会话可读报告数 / 子报告数 | `TurnRecord`、报告路径检查 |
| 任务环境访问登记宿主路径失败次数 | 工具失败中命中登记宿主路径提示的次数 | 工具结果、`TurnRecord` |

当前这些指标没有记录，因此阶段 0 必须先进入 `turn record`，让问题可见，再实施行为修改。

### 9.2 离线回放夹具

在 `tests/fixtures/regressions/` 放脱敏后的合成夹具，不依赖真实模型、不发起付费调用：

1. **09:13 主控回放**
   - 未装配 `bash`、越界 `read/grep` 记为 `denied`；
   - 不触发 idle 收束；
   - `task` 更新记为 `progress`；
   - `dispatch_campaign` 成功；
   - `idle_closing_count = 0`，denied 步占比有记录。
2. **09:22 交接与取消回放**
   - 下游缺 handle 时停在缺口，不产生 `prepare(2)`；
   - 含宿主路径的 `prepare(2)` 在派发入口被拒绝；
   - 取消/重启后父子会话均有 `turn.done`，悬挂会话数为 0。
3. **0095 登记回放**
   - 使用现有写入器生成的 receptor/ligandset 产物，一次通过契约校验和登记；
   - 首次登记成功率 100%，平均往返次数 1；
   - 人为制造缺字段/缺目录时，首次错误一次列出全部缺项和 checklist。
4. **`ses_0091` 交付链路回放**
   - `TEXT → SAR → STEP_FINISH` 的正文识别为正式回答，`build` 后任务状态与 `finish_task` 一致；
   - 长报告摘要回退仍返回可读报告路径，父会话可 `read` 全文；
   - 父会话不能读取其他 `family_id` 的报告，子会话不能读取父/兄弟报告。

### 9.3 统一验收口径

- `09:13` 回放：`idle_closing_count == 0`，`dispatch_campaign` 成功，`denied` 步被单独记录；
- `09:22` 回放：缺口阻塞且无新 `prepare(2)`，悬挂会话数为 0；
- 登记回放：合规产物首次登记成功，违规产物首次错误覆盖所有缺项；
- `ses_0091` 回放：SAR 不截断正式回答，父会话能按返回路径读到子报告全文；
- 任一路径不得出现“步数尚足但提示步数用完”。

---

## 10. 实施顺序与依赖

1. **阶段 0：观测字段**
   - 增加 `StepKind`、`StepOutcome`、`TurnRecord.closing_reason` 和指标聚合；
   - 先按现有逻辑记录基线，不改行为。
2. **P0-1：正式回答标记与过程段隔离**
   - 修 `_mark_answer` 跳过 SAR/RETRY/COMPACTION 等过程段；
   - 补 `reports.answer/build` 回归与 `ses_0091` 形态夹具。
3. **P0-2：子报告路径对父会话可读**
   - 根会话只读放行本家族报告目录，dispatch 返回可读路径提示；
   - 确保不会把不可读路径交给父会话。
4. **P0-3：执行循环显式进度状态机**
   - 用显式分类替换 `_read_only_step`/`forced_closing`/`_closing_idle`；
   - 完成 09:13 回放和状态机单测。
5. **P1-4：任务环境登记路径提示**
   - `registry` 输入映射与不可读标注，可与 P0-2 并行。
6. **P1-1：登记契约**
   - 建立单一契约数据、路径解析、聚合校验、`product_contract`、`dry_run`；
   - 接入现有产物写入器并验证 0095 回放。
7. **P1-2：prepare 脚本纪律**
   - 能力触发注入与 `prepare.md` 规则；
   - 可与 P0-3/P1-1 并行，但测试需使用最终提示装载路径。
8. **P1-3：交接约束**
   - 宿主路径检测、缺口阻塞、同逻辑重试、`inputs.json` 复核；
   - 依赖登记契约提供的句柄与错误元数据。
9. **P1-5：任务范围与步数预算**
   - 需要产品确认后实施。
10. **P2-1/P2-2：生命周期、完成协议与回放**
    - 统一 `turn.done`、启动恢复、等待持久化与心跳；
    - 固定 `finish_task` 与任务状态判定矩阵；
    - 最后以 09:22 与 `ses_0091` 回放验证父子终态和指标。

---

## 11. 明确不做

- 不通过抬高 `IDLE_FORCE_CLOSING` 或关闭收束来规避问题；
- 不继续用加提示词替代机器可查契约和状态字段；
- 不为补登记放开跨任务工作区隔离，不挂载其他 `ses_*` 目录；
- 不继续手抄登记 schema 到工具说明和文档；
- 不把 `denied` 混入空转计数，不把 `blocked` 当成进展；
- 不自动批准权限请求，不降低权限标准，不发起付费调用；
- 不把“生成了文件”表述为“已登记交付”；
- 不删除或修改当前恢复、用户数据、权限、取消和无关 RT5 改动。

## 12. 文件与测试索引

实施时按以下入口核对：

- 循环与记录：`vsagent/core/agent/execution/loop.py`、`turn_record.py`、`report.py`、`runtime_metrics.py`
- 回答与报告可读：`vsagent/core/agent/execution/reports.py`、`pocket_scope.py`、`spawn.py`、`domain/listing.py`
- 提示与参考：`vsagent/core/agent/roles/prompt.py`、`dist/rules/agents/prepare.md`、`dist/rules/agents/principal.md`、`dist/rules/references/preparation_methods.md`
- 登记：`vsagent/core/agent/domain/registration.py`、`vsagent/core/agent/execution/pocket_scope.py`、`vsagent/core/agent/roles/agents.toml`、`vsagent/core/preparation/products.py`、`vsagent/core/preparation/batch.py`
- 交接：`vsagent/core/agent/execution/spawn.py`、`projection.py`、`workspace.py`、`sandbox.py`
- 生命周期：`vsagent/core/agent/execution/host.py`、`vsagent/core/session_manager.py`、`vsagent/core/models.py`
- 新增/调整测试：状态机与状态记录测试、登记契约与路径测试、跨任务交接测试、生命周期终态测试、`tests/test_answer_report_access.py`、`tests/test_reporting_tools.py`、`tests/test_pocket_workspace_inputs.py`、`tests/test_vsa4b.py`、`tests/test_agent.py` 的 `reports`/`dispatch`/`registry-detail`/`ledger` 组、`tests/fixtures/regressions/` 离线回放夹具

---

## 13. 复核意见与修改计划（基于 `ses_0091` 交付链路）

> 复核对象：本文第 4–9 节的方案。复核结论：总体方向成立，尤其“观测先行、契约单一来源、隔离边界不放宽、终态持久化”四条原则应保留；但方案漏掉了 `ses_0091` 中直接阻断交付的两个 P0 契约缺口，且部分条目需要补上实施约束。以下为修改计划，本轮只更新计划，不执行代码。

### 13.1 总体判断

**保留：**

- 第 4 节把收束原因和步类型显式化，避免“步数尚足却提示步数用完”；
- 第 6 节登记契约单一来源、一次报全与路径语义；
- 第 7 节不放宽跨任务工作区隔离，缺口停在缺口；
- 第 8 节轮次终态与启动恢复；
- 第 9 节先落观测字段和离线回放，再改行为。

**必须补充：**

1. **P0-1 正式回答标记契约**：`SAR` 等过程段排在最终正文之后时，`_mark_answer` 会提前中断扫描，把正文降级成 `progress`，导致 `has_answer=False`、子任务被判 partial/blocked（`ses_0092`、`ses_0094`）。
2. **P0-2 子报告可读契约**：`dispatch_campaign` 返回的 `runs/reports/<父会话>/<子会话>.md` 在任务工作区里被 `PocketScope` 拒绝读取；父会话又拿不到 `partial` 子任务的完整正文（`ses_0091`）。
3. **P1-4 任务环境路径提示**：`registry` 明细直接展示宿主登记路径，但任务沙箱只挂载本次工作区；模型因此浪费多步访问不可读路径（`ses_0093`）。
4. **P1-5 任务范围与步数预算**：`ses_0093` 把“调研 EGFR 口袋”扩成 10 个 PDB、约 400 行自写分析脚本，耗尽 24 步和 878,618 token；第 5 节的脚本纪律只能减少内联探测，不能替代范围约束。
5. **P2-2 完成声明与状态一致性**：`finish_task(completed)` 与 `partial/blocked` 的判定需要与正式回答识别一起验收；修复 P0-1 后仍要固定“有声明/无声明/有正文/无正文”的判定矩阵。

### 13.2 新增 P0-1：正式回答标记与过程段隔离

涉及文件：

- `vsagent/core/agent/execution/loop.py`（`_mark_answer`）
- `vsagent/core/agent/execution/reports.py`（`answer`、`build` 的消费验证）
- `tests/test_agent.py`（报告相关组）或新增独立回归测试

修改计划：

- `_mark_answer` 的逆向扫描跳过纯运行过程 Part：`STEP_START`、`STEP_FINISH`、`SAR`、`RETRY`、`COMPACTION`；遇到 `TOOL`、`FILE`、`PATCH`、`ERROR` 或非空角色正文仍按原规则截断。
- 明确边界：只跳过过程标记，不越过工具调用去认更早的草稿；已有 `FINAL_ANSWER` 优先的规则不变；`FILE_NOTICE`、`RUNTIME` 继续跳过。
- 在函数注释与测试中固定尾部形态：`TEXT → SAR* → STEP_FINISH`、`TEXT(draft) → TOOL → TEXT(final) → SAR → STEP_FINISH`、`TEXT → RETRY → TEXT`。
- `reports.answer` 不新增回退规则，仍只认 `final_answer`；`reports.build` 在正式回答恢复后，按既有 `classify_outcome` 规则给出 `completed/partial/blocked`。
- 验收：
  - `ses_0092`、`ses_0094` 的正文分别恢复为 6154 字、2970 字正式回答，`build` 后 `task_status == completed`；
  - 带 `finish_task(completed)` 的 research 子任务不再因 SAR 降级；
  - `TEXT(draft) → TOOL → TEXT(final) → SAR → STEP_FINISH` 中 draft 仍为 `progress`，final 为 `final_answer`；
  - `ERROR` 仍作为截断点，不把出错前文字当正式交付。

> 当前工作树已有一份上一轮未提交的候选修复（`loop._mark_answer` 已跳过上述过程段）。本计划将其视为待评审基线：保留前需按本节验收补齐测试；不把“代码已改”当作“计划已完成”。

### 13.3 新增 P0-2：子报告路径对父会话可读

涉及文件：

- `vsagent/core/agent/execution/pocket_scope.py`（`PocketScope`、`scope_for`）
- `vsagent/core/agent/execution/spawn.py`（`_delegation_result`、`_cap_report` 提示）
- `vsagent/core/agent/execution/reports.py`（`report_path`、`save_report` 可读性约束）
- `tests/test_pocket_workspace_inputs.py`、`tests/test_vsa4b.py` 或新增回归测试

修改计划（推荐方案：继续用 `read` 读取报告路径，不改报告格式）：

- 在 `PocketScope` 增加只读字段 `reports: Path | None`，`_read_roots()` 纳入该目录，`_write_roots()` 不纳入；
- `scope_for` 仅在**根会话**（`not session.is_subagent`）且存在 `family_id` 时，将 `report_root() / family_id` 设为 `reports`；子会话与其他家族不获得该范围；
- `report_root()` 使用统一入口，避免测试或打包路径下另拼一份目录；
- `dispatch_campaign` 返回报告路径时确认父会话确实可读，并标明“可用 read 读取”；`digest` 超长回退到概要时保留该可读路径，不返回不可读路径；
- 暂不把执行报告登记成 `research_report` 句柄，也不修改 `read_report` 的 manifest 校验：那会改动 ledger 序号、报告目录格式与现有报告工具测试，收益低于 `read` 路径方案；
- 验收：
  - 根会话在 `workspace_mode=task` 下用 `read` 能读 `runs/reports/<root_id>/<child>.md` 与 `index-*.md`，`grep` 同样可用；
  - 子会话不能读取父/兄弟报告；根会话不能读取其他 `family_id` 的目录；
  - 长回答的子报告在 dispatch 结果中被截断/替换为概要时，父会话可按返回路径读全文；
  - `read_report` 对非报告 artifact 的拒绝行为保持不变。

### 13.4 新增 P1-4：任务环境内的登记路径提示

涉及文件：

- `vsagent/core/agent/domain/listing.py`（`RegistryTool`、`render_entry_detail`）
- `vsagent/core/agent/execution/spawn.py`（`task_preamble`）
- `tests/test_agent.py` 的 `registry-detail` 组或新增回归测试

修改计划：

- `RegistryTool` 接受可选 `session`（保持 `session_optional=True`，直接调用旧测试不传 session 时输出不变）；
- 任务会话展开条目时：
  - 若该 handle 在本次 `inputs.json` 中有 `ref` 对应项，显示 `../inputs/...` 输入副本路径并标明“本次输入副本，只读”；
  - 若条目路径已在任务工作区 `inputs/work/outputs/tmp` 或根会话报告目录内，显示原路径；
  - 其余宿主路径显示为“登记信息，当前任务环境不可直接读取；可读文件以本次输入清单和任务目录为准”，不再让模型误以为可直接 `ls/read`；
- `task_preamble` 在列登记引用后补一句：“登记表里的路径只是登记信息，不保证在本次隔离环境可读；需要文件时以本次输入清单与任务目录为准。”注意不要引入现有测试禁止的“工作目录/交付目录/共享工作目录”措辞；
- 统一路径显示辅助函数，并审计其他可能回显宿主路径的工具输出（`load_structure`、口袋/准备工具、错误信息、附件处理）；任务会话只显示任务范围内可读路径或明确标注不可读；
- 验收：任务输入映射到 `inputs/` 副本；未挂载登记路径带不可读标注；非任务会话与旧调用输出保持兼容；任务会话工具输出不泄露宿主可读路径假象。

### 13.5 新增 P1-5：任务范围扩张与步数预算

涉及文件：

- `vsagent/core/agent/execution/spawn.py`（任务书生成与范围说明）
- `vsagent/core/agent/roles/prompt.py`、`dist/rules/agents/principal.md`
- `vsagent/core/agent/execution/loop.py`（已有收束/步数提示的适用范围复核）
- 复盘/回放夹具

修改计划：

- 将“用户请求”和“主控推导出的子目标”分开写进任务书：推导出的 ATP/变构/胞外口袋、对接建议等标为可选扩展，不默认变成必交项；
- 派发给 `pocket` 前检查可用能力：缺少 `fpocket/SiteMap` 等专用工具时，任务书明确“可用现有结构/登记资料回答，不可得数值写缺口”，避免模型用大量步骤自写结构分析脚本补数值；
- 收尾与步数预算按第 4 节状态机统一；`pocket` 连续多步只有查询或大量脚本自检时，应按显式 `read_only/idle` 规则收束并给出已有结论；
- 这是产品与提示策略变更，需要确认边界：不能把正常计算任务一刀切降级；只限制“简单调研请求被自动扩成重型计算”的默认路径；
- 验收回放：输入“调研 EGFR 口袋”且环境无 fpocket/SiteMap 时，任务书不把重型结构计算列为必交；若执行，必须能在步数预算内交付带缺口的结论，而不是撞上限后只留半截脚本。

### 13.6 补充 P2-2：`finish_task` 与任务状态判定一致性

涉及文件：

- `vsagent/core/agent/execution/reports.py`（`build`、`classify_outcome`）
- `vsagent/core/agent/execution/finish.py`
- `vsagent/core/agent/execution/spawn.py`（结果摘要）
- 回归测试

修改计划：

- 固定判定矩阵并在测试中逐格覆盖（同时叠加 `missing_required`、自述 `gaps`、未恢复失败，以及声明是否匹配当前 `invocation_id` / `attempt`）：

| 正式回答 | 有交付物 | `finish_task` | 必交缺口/自述 gaps | 预期 `task_status` |
| --- | --- | --- | --- | --- |
| 任意 | 任意 | `blocked` | 任意 | `blocked`（显式声明优先） |
| 任意 | 任意 | `failed` | 任意 | `failed`（显式声明优先） |
| 任意 | 任意 | `partial` | 任意 | `partial` |
| 有 | 有/无 | `completed` | 无 | `completed`（运行失败等停因只进 `reasons`） |
| 有 | 有/无 | `completed` | 有 | `partial` |
| 有 | 有/无 | 未调用 | 无 | 正常退出 `completed`；运行失败且无声明时按 `classify_outcome` 降为 `partial` 并记录原因，不冒充 blocked |
| 有 | 有/无 | 未调用 | 有 | `partial` |
| 无 | 有 | 未调用 | 任意 | `partial`（有交付物但没有正式回答） |
| 无 | 无 | 未调用 | 任意 | 正常退出 `blocked`，运行出错 `failed` |

- 显式声明是主依据，框架只做降级复核、不把受阻或失败升成完成；

- 不匹配当前 `invocation_id` / `attempt` 的 `finish_declaration` 一律忽略（沿用 `declaration()` 的现有校验）；
- 未恢复的工具失败只进 `reasons/limitations`，不单凭它把有正文的完成任务降级；有必交缺口或自述 `gaps` 才降为 `partial`；
- `status_note` 不再在正文存在时写“没有正式回答”，避免与报告摘要矛盾；
- 保留 `finish_task` 为显式声明入口，但允许框架在无声明时稳定推导，不依赖模型是否恰好调用。

### 13.7 正文修订核对（已同步）

以下复核意见已并入对应正文，实施时按正文执行，不再重复维护：

- 第 2 节已补充上一轮未提交候选修复与旧 `.probe` 夹具说明；
- 第 3、10、12 节已同步新的 P0/P1/P2 编号、优先级、实施顺序与文件索引；
- 第 4.1–4.3 节已补充 `TurnRecord` 兼容要求，并修正多调用步的分类与计数规则；
- 第 6.5 节已补充 `product_contract` 的工具清单/权限/token 预算/文档同步要求；
- 第 7.1 节已明确宿主路径检测模式与误报边界；
- 第 8.1–8.2 节已补充 `run_bash`、`awaiting_approval`、`interrupted` 与 `models.py` 兼容要求；
- 第 9.1–9.3 节已补齐验收指标与 `ses_0091` 回放夹具。

### 13.8 修订后的实施顺序

修订后的实施顺序已同步到第 10 节，并以第 10 节为唯一顺序表；要点是：先落观测字段，再修 P0-1 正式回答标记与 P0-2 子报告可读，然后做 P0-3 执行状态机；P1-4 可并行，P1-5 需产品确认，P2 最后以 09:22 与 `ses_0091` 回放验收。

### 13.9 本轮复核结论与待确认项

- 本计划只修改 `docs/contract-hardening-plan.md`，不执行上述代码变更；
- 待确认 1：子报告是否长期只走 `read` 路径，还是后续需要注册成 `read_report` 可读句柄；当前建议先用 `read`，避免改动 ledger 序号与报告格式；
- 待确认 2：`P1-5` 的范围约束是否进入产品默认提示，还是仅作为 `pocket` 在缺少专用工具时的任务书策略；
- 待确认 3：`finish_task` 是否保持可选；当前建议保持可选，由框架按矩阵推导并在提示中鼓励显式登记。
