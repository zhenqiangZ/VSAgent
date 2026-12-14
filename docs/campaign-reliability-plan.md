# 任务执行可靠性改造方案

> 方案稿（修订二），2026-12-03。第一版评审后的调整：验收闸门移到正常回复的收尾路径、家族授权增加边界、对接幂等纳入输入内容与并发、降级状态与产物可用性分开、覆盖率按源清单分层。现行角色分工见 `ten-agent-design.md`，意图与任务链路见 `intent-flow.md`。本文尚未实施。

## 1 背景

### 1.1 复盘事实

| 现象 | 证据 |
| --- | --- |
| 根会话以 done 收尾，交付 400 / 168,610 个分子 | `ses_0170`，`campaign_state=delivery`，`task_state.blockers` 里记着放大批次未执行 |
| 正常回复的收尾路径没有执行交付验收 | `stream_reply` 在 `_finish` 之后直接调用 `_note_delivery`（`loop.py:805`）；`_check_delivery` 只在显式 bash 路径调用（`loop.py:854`） |
| `_finish` 先发布 `turn.done`，随后才推进交付状态 | `loop.py:3462` 发布事件；`loop.py:806` 无条件推进到 `critical_review` 与 `delivery` |
| 主控用 bash 做库存统计、抽样、转换诊断与失败清单 | 根会话多次 bash 调用，产物不进登记表，子会话无法复用 |
| 两次 bash 调用因 `/bin/sh` 不支持 bash 语法失败 | 工具名为 bash，POSIX 上走 `create_subprocess_shell`（`tools.py:799`） |
| `dock` 权限询问两次 300 秒超时 | `ses_0175`、`ses_0176`；`PERMISSION_TIMEOUT` 见 `loop.py:246` |
| `dispatch_campaign` 至少 6 次报错 | 角色不在计划、角色已完成、`stage` 不适用、确认时丢失 `task_patch` |
| prepare 派了 3 次、docking 派了 3 次 | `ses_0173`/`0174`/`0178`，`ses_0175`/`0176`/`0179` |
| 76 个配体没有位姿，根因在配体侧 | obabel 直转产物缺 REMARK SMILES；`ses_0176`、`ses_0179` 各自复现 |
| `ingest` 把 76 个降级产物记为成功 | `ligand.py:1928`，`failed=0`、`via_obabel=76` |
| obabel 3.1.0 对任何 PDB 崩溃 | rc=134，`ses_0178` 50/50 失败 |
| docking 角色无文件读取与位姿几何能力 | `ses_0179` 只能全量重跑 400 个，耗时 2161 秒 |
| `pose` 的分子 id 只能试错发现 | `ses_0177` 连猜 5 次；错误信息才列可用 id（`analysis.py:1631`） |
| `rank_candidates` 拒绝合并多个对接来源 | `analysis.py:787`，5 个批次只能逐批出表 |
| mechanism 用 counts 代替分布 | `ses_0177` 报告自注「来自 counts 字段，非分布」 |
| 四个后台 dock 同时运行，16 个 Vina 各占 16 核 | `ses_0263` 的四条作业记录；每条 `jobs=4`，单次调用都按预算 64 均分，合计 256 个线程，整机失去响应 |

### 1.2 判定

根因不在单个角色的提示词，而在四处系统能力：

1. **完成判定**：正常回复收尾时先发结束事件、后推进交付状态，验收没有成为进入 `delivery` 的前置条件。
2. **任务状态**：派发修订只在当次调用生效，执行结果没有绑定到子目标与版本；授权没有范围。
3. **数据交接**：清单已经存在，但角色读不到；降级与失败没有状态传播；重复执行与并发重复执行没有防护。
4. **工具接口**：对接产物缺读取与子集重跑入口，位姿缺枚举与批量几何，长任务缺可恢复的作业状态。

### 1.3 三条原则

1. **Agent 完成不等于任务完成。** 子角色可以交回自己的结果；根任务是否完成，由全局验收按批准的规格判定。
2. **工具返回成功不等于产物可用。** 转换、对接返回成功之后，还要经过登记、校验与状态传播，才能进入下游。
3. **编排不能靠模型每轮重新发现事实。** 计划、版本、失败原因与批次状态应当持久化；模型据此做决定。

第四条是本次复盘的直接教训：**重复执行不能替代能力补齐。** 76 个失败被三个会话分别重新发现一次，代价是 36 分钟的全量重跑。

## 2 现状盘点

### 2.1 已经具备的能力

| 能力 | 位置 | 本方案的处理 |
| --- | --- | --- |
| 任务规格与编译 | `planning/task_compiler.py`、`roles/contracts/task.py` | 扩展子目标、执行记录与覆盖规格，不新建规格层 |
| 任务进度记录 | `models.py:537` `TaskState`，`completed` 带角色、目标、产物 | 增加可选字段：`task_id`、`revision`、`outcome`、`artifact_refs` |
| 子任务结局 | `execution/scheduler.py:35`，已有 done / partial / failed / cancelled / blocked | 复用，作为交付判定的输入 |
| 任务级验收 | `validators/acceptance.py`，`source="contract"` 的条件升级为 deny | 增加覆盖与质量两类条件 |
| 两份清单 | `ligand.py` 的 `records`；`docking.py` 的 `results` 与 `failures` | 统一表头，补读取入口 |
| 单次询问、路径判定 | `permission.py`，`DEFAULT_ASK` 与 `PATH_ARGUMENTS` | 增加按任务授权与挂起 |
| 战役状态 | `execution/campaign_state.py` | 复用；交付前增加闸门 |
| 登记表 | `domain/listing.py:142` `RegistryTool` | 增加明细动作与游标分页 |
| 产物复用的基础 | `dock` 的 `reused` 字段、各工具的指纹机制 | 扩展到按输入内容指纹复用 |

### 2.2 缺口

| 缺口 | 会话证据 | 位置 |
| --- | --- | --- |
| 正常回复收尾跳过验收 | 400/168,610 仍进 delivery | `loop.py:805`；`_check_delivery` 只在 `run_bash`（`loop.py:854`）调用 |
| 先发结束事件、后推进交付状态 | UI 看到已交付，状态机随后才动 | `_finish`（`loop.py:3422`）与 `_note_delivery`（`loop.py:1944`）的先后顺序 |
| 派发修订不持久 | 确认时丢失 prepare 子目标 | `spawn.py:458`，patch 只在当次调用生效 |
| 授权没有范围 | 一次确认等于整族无限放行 | `permission.py`，尚无家族授权记录 |
| 角色读不到清单 | prepare 找不到 76 个失败分子 | `agents.toml` 里 worker_ro 无 `read` / `bash`；registry 无明细 |
| 对接没有子集重跑 | 为复现失败全量重跑 400 个 | `docking.py:1030` 只有 `limit` / `offset` |
| 对接没有输入内容幂等与并发保护 | 两个子会话可同时启动同一计算 | 现有 `reused` 只看登记指纹，执行前不占位 |
| 降级被计为成功 | 76 个 obabel 直转产物 `failed=0` | `ligand.py:1928` |
| 位姿缺枚举与批量几何 | 猜 id；质心分析做不了 | `analysis.py:3541` 只有 4 个动作 |
| 多批次无法合并 | 5 批只能逐批出表 | `analysis.py:787` |
| 长任务缺作业状态 | 断线或重启后只能重跑 | `ingest` 的 `pool.map` 同步等待（`ligand.py:1881`）；`dock` 无 Job 记录 |
| 转换工具无预检 | obabel 崩溃反复出现 | `prepare_ligands`、`ingest_ligand_directory` 入口 |
| bash 名与执行器不一致 | bash 语法失败两次 | `tools.py:799` |

## 3 设计

### 3.1 完成判定与覆盖率

#### 3.1.1 闸门位置

验收闸门放进正常回复的统一收尾流程，在发布 `turn.done` 之前完成：

```mermaid
flowchart TD
  A[模型给出最终回答] --> B[收集 TaskSpec 与 task_state]
  B --> C[验收闸门]
  C -->|通过| D[critical_review]
  D --> E[delivery]
  C -->|部分完成| F[停在 critical_review]
  F --> G[记录缺失项与阻塞]
  C -->|环境阻塞| H[blocked]
  E --> I[发布 turn.done 与状态事件]
  F --> I
  H --> I
```

`stream_reply` 与 `run_bash` 两条路径共用同一个判定函数。判定结果作为参数传给 `_finish`，事件里的状态与 `campaign_state` 保持一致；`_note_delivery` 只在判定通过时推进。普通追问不进入完整闸门，只有根任务的 `campaign_state` 处于 `integration` 或 `critical_review` 时才触发。

#### 3.1.2 三个分母

覆盖率以**完整源清单**为基准，不以当前已准备或已对接的子集为基准：

| 指标 | 计算方式 | 用途 |
| --- | --- | --- |
| 数据接入覆盖率 | 已登记源分子 / 要求的源分子 | 判断数据是否完整进入体系 |
| Prepare 覆盖率 | 可用 PDBQT 数量 / 要求的源分子 | 判断准备阶段的完成程度 |
| Docking 覆盖率 | 成功对接数量 / 要求的源分子 | 判断最终筛选规模 |
| 合格分子完成率 | 成功对接数量 / 可对接分子数量 | 判断在合格集合内做了多少 |

`ses_0170` 的问题正是把「可对接的 400 个」当成了分母；可用集合来自准备产物，完整源清单必须有单独一次扫描记录。

#### 3.1.3 覆盖规格

`TaskSpec` 增加 `acceptance_scope`：

```json
{
  "source_total": 168610,
  "expected_docked": 400,
  "coverage_mode": "pilot",
  "allow_exclusions": false,
  "exclusions": []
}
```

- `coverage_mode`：`pilot` 或 `full_library`。
- 全库模式只在用户明确要求时写入；`expected_docked` 等于 `source_total` 减去显式排除。
- 允许排除时，每条排除要带 id 与原因，数量与比例受预算约束。

验收条件的来源标记：

| 来源 | 含义 | 能否强制规模 |
| --- | --- | --- |
| `contract` | 用户目标或任务规格写入 | 能 |
| `derived` | 由完整清单计算得到 | 不能，只作对照 |
| `default` | 系统默认阈值 | 不能 |

系统不能自行把 168,610 改成 400；规模由 `contract` 来源的条件决定。

### 3.2 状态传播

#### 3.2.1 条目状态

配体集条目从两类扩为五类：

| 状态 | 含义 | 下游处理 |
| --- | --- | --- |
| `ok` | 转换成功且通过质量检查 | 正常进入对接 |
| `degraded` | 通过回退路径处理，信息或质量有缺失 | 可进入对接；位姿导出失败按预期处理 |
| `failed` | 转换失败，没有可用 PDBQT | 不进入可用集合；保留 id 与原因 |
| `skipped` | 按规则跳过 | 记录原因，不计入失败 |
| `unverified` | 转换完成，尚未验证下游可用性 | 进入对接前先做一次可用性检查 |

#### 3.2.2 路线与可用性分开记录

使用 obabel 不等于产物不可用。每条记录分开写：

```json
{
  "route": "obabel",
  "conversion_status": "success",
  "pdbqt_usable": true,
  "pose_pdb_exportable": "unknown",
  "quality_status": "degraded"
}
```

两个比率分开统计：

- `pdbqt_usable_rate`：对接前，判断能否进入 Vina；
- `pose_pdb_exportable_rate`：对接后，判断能否进入需要 PDB 坐标的分析。

不能因为位姿无法导出 PDB，就把本来能运行 Vina 的分子排除在对接之外。

#### 3.2.3 错误分类与批次熔断

- `molecule_error`：单个分子自身的问题；
- `format_error`：输入格式或化学信息不足；
- `tool_error`：转换工具异常；
- `environment_error`：软件版本、依赖或运行环境异常，obabel rc=134 属于这一类；
- `resource_error`：内存、磁盘、超时。

同一批次里 `tool_error` 或 `environment_error` 连续出现到阈值（建议 5 个），暂停本批，其余记 `not_attempted`。环境修复后从剩余 id 恢复，不重跑已完成部分。

### 3.3 幂等与并发

#### 3.3.1 派发幂等

子目标加任务版本是派发的身份：`(task_id, revision, agent, goal, inputs)`。`completed` 里已有同身份记录时，预览标出「可复用」；要重跑就新增执行版本，不复用旧记录。

#### 3.3.2 执行指纹

对接的执行指纹按内容计算，不按目录路径或 handle：

```json
{
  "receptor_content": "sha256:…",
  "selected_ligand_contents": ["sha256:…", "…"],
  "box": {"center": [88.564, 135.689, 137.967], "size": [26, 26, 26]},
  "engine": "vina",
  "engine_version": "1.2.5",
  "scoring": "vina",
  "parameters": {
    "exhaustiveness": 8,
    "num_modes": 9,
    "seed": 42,
    "cpu": 0,
    "energy_range": 3.0,
    "timeout": 300
  },
  "selected_ids": ["014_ALA_PHE", "037_ARG_TRP"]
}
```

选中分子的结构内容指纹要逐条进入摘要；同一 handle 下文件被替换时，指纹随之变化。

#### 3.3.3 并发

执行前先按指纹建立 Job 记录，并用原子创建或登记表锁保证同一指纹只有一个活动执行。第二个提交方读取活动 Job，等待或取得其产物，不在计算完成前各自启动一次。`force=true` 创建新的执行版本与新的产物，不覆盖旧记录。

同一指纹的活动 Job 只保留一个；指纹要覆盖受体内容、配体集内容、盒子、力场、参数与本次批次范围（`offset`/`limit`/`only_ids`），只取两个 handle 会把不同批次也合并。并发额度在进程内统一记账：所有活动 dock 作业共享同一份可用资源，额度上限由 §3.3.5 的机器画像与任务类型算出，不直接取 `os.cpu_count()`。额度不足的作业停在 `pending`，不启动 worker；取消或结束后释放额度，按创建顺序唤醒下一个。

#### 3.3.4 重试粒度

失败只按 id 重试。`ingest` 与 `dock` 的失败集合保留 id、原因与错误类别；恢复时只提交未完成与失败的 id。

#### 3.3.5 机器画像与分任务额度

额度从本机可用资源算，不从单一核数算：

- CPU 可用核取三者的最小值：`sched_getaffinity`（容器 cpuset）、cgroup v2 `cpu.max` 换算值、`os.cpu_count()`；再预留 1–2 核给界面与主循环。
- 内存取 `/proc/meminfo` 的 `MemAvailable` 与 cgroup `memory.max - memory.current` 的较小值。
- GPU 复用 `compute/device.py` 的查询与 `compute/lease.py` 的租约；每张卡同时只给一个训练或打分任务。
- 每类任务带成本模型：`dock` 按「Vina 进程数 × 每进程核数 × 每进程内存估算」，`prepare_ligands` / `ingest` 按 worker 数与单 worker 峰值内存，`affinity` / `finetune` 按显存。成本常量的初值写在代码里，实测后调整。

派发与执行用同一份额度：`dispatch_campaign` 把「这台机器最多 jobs / cpu / 并发进程数」写进任务书；`dock`、`prepare_ligands`、`ingest` 启动前向同一个额度账本申请，申请不到就排队，同步调用直接拒绝并给出可用值。dock 与 prepare 同时运行时，两者占用相加不得超过可用核数与内存。

`VSA_DOCK_CPU_BUDGET` 与 `VSA_COMPUTE_CPU_BUDGET` 保留为上限，默认只能收紧画像结果；设置高于画像时按画像截断，只有显式 `VSA_ALLOW_OVERCOMMIT=1` 才放行。默认不会因为某台机器的核数多，就把并发放大到内存承受不了。

### 3.4 授权

#### 3.4.1 授权记录

家族预授权按范围保存，不只存一个工具名单：

```json
{
  "authorization_id": "auth_001",
  "root_id": "ses_0170",
  "task_id": "task_3cd35849",
  "revision": 7,
  "allowed_tools": ["dock", "prepare_ligands", "ingest_ligand_directory"],
  "scope": {
    "max_molecules": 168610,
    "max_runtime_hours": 24,
    "overwrite_existing": false,
    "allow_retry": true,
    "max_retries": 2
  },
  "expires_at": "2026-12-04T00:00:00Z",
  "status": "active"
}
```

四条边界：

1. 只有同一个 `root_id` 下的子会话可以继承。
2. 子 Agent 不能扩大授权范围。
3. 新增计划、提高版本或扩大计算规模时，超出部分要重新确认。
4. 授权可撤销、可审计，并有有效期。

#### 3.4.2 两类授权

| 类型 | 行为 |
| --- | --- |
| 任务家族预授权 | 用户确认本轮计划中的特定领域工具与预算，同族子会话继承 |
| 单次交互授权 | 临时执行未包含在计划中的高风险操作，只对这一次调用有效 |

预览里展示的是「预计使用或可能触发授权的工具」，不声称模型一定会调用。子 Agent 实际需要未授权工具时，仍走单次询问。

#### 3.4.3 拒绝与挂起

权限等待超时默认拒绝。`hold` 采用持久化挂起：

```mermaid
flowchart LR
  A[权限请求] -->|deny| B[DENIED]
  A -->|hold| C[AWAITING_APPROVAL]
  C -->|approve| D[RESUME]
  C -->|reject| B
```

挂起时只保存待执行的调用（工具名、参数、会话、步骤、输入指纹），不执行工具；这一轮以 `awaiting_approval` 收尾并写盘。批准后核对输入指纹与任务版本未变，再执行一次；拒绝则记为拒绝。进程重启或模型断线后仍可恢复。

### 3.5 数据接口与长任务

- **登记表明细**：`detail=members` 与 `detail=rows` 读取清单原文，分页使用稳定排序，返回 `total` 与 `next_cursor`。
- **清单表头**：两类清单都带 `schema_version`、`kind`、`counts`、条目数组；配体集用 `records`，对接用 `results` 加 `failures`。
- **轻量 Job**：长任务由执行层记录作业状态，不等同于通用批处理平台。

Job 记录字段：

| 字段 | 说明 |
| --- | --- |
| `job_id` | 稳定编号 |
| `fingerprint` | 输入与参数的摘要，用于幂等与并发占位 |
| `status` | pending / running / paused / awaiting_approval / done / partial / failed / cancelled |
| `progress` | 已完成、失败、总数、当前批次 |
| `inputs` / `params` | 输入产物与执行参数 |
| `result` | 产物 handle 与清单路径 |
| `errors` | 分类后的失败摘要 |
| `created_at` / `updated_at` | 时间戳 |

- 逐条结果增量写入清单，进程中断后可以按剩余 id 续跑。
- `dock` 与 `ingest` 增加 `background=true`；返回 `job_id` 后，角色用 `job` 工具查询、取消、恢复。默认仍为同步等待，但执行期间不占住事件循环。
- `job` 工具挂在 `worker_ro`，动作只有 `status`、`cancel`、`retry`、`resume`。
- 取消要收掉整棵进程树；恢复前核对输入指纹，输入变了就拒绝恢复。

```mermaid
flowchart LR
  A[PDB 目录] --> B[ingest Job]
  B --> C[配体集清单]
  C --> D[dock Job]
  D --> E[对接清单]
  E --> F[analysis]
  C --> G[registry 明细]
  E --> G
  G --> H[验收闸门]
  H --> I[campaign_state]
```

## 4 改造项

### 4.1 P0：先保证任务正确性

#### P0-1 验收闸门与覆盖率

**现状**：`stream_reply` 在 `_finish` 发布 `turn.done` 之后直接调用 `_note_delivery`（`loop.py:805`、`loop.py:3462`）；验收只在显式 bash 路径执行（`loop.py:854`）。

**改动分两段**：

1. **闸门位置（不依赖清单）**：新增判定函数，输入 `TaskSpec`、`task_state`、登记表与子任务报告，按 §3.1.1 在 `_finish` 之前运行。有阻塞发现时不推进 `delivery`，状态停在 `critical_review` 或 `blocked`；发现写进 `validator.delivery` 事件与 `task_state.blockers`。两条回复路径共用。
2. **覆盖与质量（依赖清单）**：按 §3.1.2、§3.1.3 计算三个分母与两个比率；新增 `batch_coverage` 与 `batch_quality` 两类验收条件，读取清单 `counts`。`source="contract"` 的条件才升级为阻塞。
3. 子目标覆盖按 `(task_id, revision, agent, goal, inputs)` 匹配 `completed` 记录；旧版本记录不算覆盖。

**涉及文件**：`validators/delivery.py`、`validators/acceptance.py`、`execution/loop.py`、`planning/context.py`、`models.py`。

**验收**：回放 `ses_0170` 的规格，放大子目标未完成时停在 `critical_review`，事件与状态一致；普通追问不被拦；全库模式与试跑模式分别按各自分母判定。

#### P0-2 家族授权与挂起

**现状**：`DEFAULT_ASK` 逐次询问，超时 300 秒按拒绝（`permission.py`、`loop.py:246`）；没有范围记录。

**改动**：

- 按 §3.4.1 保存授权记录，确认时写入；子会话调用前先查同 `root_id` 的有效授权。
- 预览列出可能触发授权的工具与预算；确认页展示工具名单、规模、时限与是否允许覆盖。
- 新增 `hold`：把待执行调用写入会话状态，这一轮以 `awaiting_approval` 收尾；批准、拒绝、取消三种结果都可恢复或终止。
- 授权到期或任务版本变化时自动失效，需要重新确认。

**涉及文件**：`permission.py`、`execution/spawn.py`、`execution/loop.py`、`models.py`、`core/web`（确认页）。

**验收**：同族子会话免重复询问；不同 `root_id` 不继承；子 Agent 无法扩大范围；挂起后重启可恢复；超时不再误判为拒绝。

#### P0-3 登记表明细

**现状**：`RegistryTool` 只给摘要（`listing.py:142`），prepare 与 docking 没有 `read` / `bash`，读不到清单。

**改动**：

- 增加 `detail`（`summary` / `members` / `rows` / `detail`）、`status` 过滤、`limit`、`cursor`。
- `members` 读取清单原文：id、route、`quality_status`、`pdbqt_usable`、错误类别与原因。
- `rows` 读取对接结果：id、原始分数、状态、批内秩、来源批次。
- 分页使用稳定排序键，返回 `total` 与 `next_cursor`；输出按条数截断并写明剩余。
- 清单补 `schema_version`、`degraded_ids` 与状态分布。

**涉及文件**：`domain/listing.py`、`domain/ligand.py`、`domain/docking.py`、`domain/analysis.py`。

**验收**：只有 `registry` 的 prepare 会话能分页列出 76 个失败分子；翻页不重复、不遗漏；旧清单仍可读。

#### P0-4 dock 子集重跑

**现状**：只支持 `limit` / `offset`（`docking.py:1030`），`ses_0179` 为 76 个失败全量重跑 400 个。

**改动**：

- 增加 `only_ids` 与 `exclude_ids`；同时出现时直接报错，要求只给一个。
- 选择顺序固定为：先按 id 收窄，再应用 `offset` 与 `limit`；三者优先级写进参数说明。
- 未知 id 报错并列出可用示例；没有可用 PDBQT 的 id 单独列出，不静默跳过。
- 产物记录本次实际使用的 `selected_ids`，`counts` 区分 `input` 与 `selected`。
- 失败配体的重新准备与重新对接分开：先由 prepare 修复 id，再用 `only_ids` 对接修复后的配体集。

**涉及文件**：`domain/docking.py`、`domain/ligand.py`、`tests/test_agent.py`。

**验收**：76 个 id 只处理 76 个；未知 id 明确报错；与 `offset` / `limit` 组合时结果符合说明。

#### P0-5 对接输入幂等与并发

**现状**：`reused` 只按登记指纹判断，执行前不占位；两个子会话可能同时启动同一计算。

**改动**：

- 按 §3.3.2 计算执行指纹，写入清单 `input_key`。
- 执行前按指纹建立 Job 记录并占位；已有活动 Job 时返回其 handle 或等待，不重复计算。
- 已有完成产物且指纹一致时直接复用；`force=true` 创建新执行版本与新产品。
- 同一分子重复出现的记录保留各自执行参数；综合排名时按显式策略选择，不静默平均。

**涉及文件**：`domain/docking.py`、`domain/listing.py`、`execution`（Job 记录）、`models.py`。

**验收**：同输入第二次调用返回已有产物；并发两次提交只产生一个执行；`force=true` 生成新版本。

#### P0-6 ingest 状态与可用性统计

**现状**：`ligand.py:1928` 只在转换返回空时计 `failed`，76 个 obabel 直转产物记为成功。

**改动**：

- 条目增加 `route`、`conversion_status`、`pdbqt_usable`、`pose_pdb_exportable`、`quality_status`（§3.2.2）。
- `counts` 改为 `ok` / `degraded` / `failed` / `skipped` / `unverified`，另给 `degraded_ids`。
- 统计 `pdbqt_usable_rate`；对接后统计 `pose_pdb_exportable_rate`。
- 版本与依赖信息写入清单，供预检与故障分类使用。

**涉及文件**：`domain/ligand.py`、`domain/docking.py`、`domain/listing.py`。

**验收**：76 个降级产物不再显示为 76 个正常产物；`pdbqt_usable` 为真的分子仍可对接；两个比率分别可查。

### 4.2 P1：补齐执行与诊断能力

#### P1-1 预览修订的携带

- 预览时保存 `preview_id`、`task_id`、`revision` 与规范化后的 patch，并设有效期。
- 确认未带 patch 且版本一致时复用；版本变化时拒绝旧预览。
- 派发成功后只清除本次 `preview_id` 对应的记录，避免并发预览互相覆盖。
- 涉及：`execution/spawn.py`、`models.py`、`session_manager.py`。

#### P1-2 预览输出补全

- 每个计划内角色列出可用 stage、已有子目标键、本次新增或修改的子目标、自动补进来的上游角色。
- 已完成角色写明「可复用；要重跑请新增执行版本」。
- 涉及：`execution/spawn.py`、`roles/catalog.py`。

#### P1-3 pose 枚举

- 增加 `action="list"`：分页列出 id、最优分数、位姿数、有无 PDB。
- `alternatives` 保留原有语义：带 `molecule` 时分析该分子的多个位姿；需要批量时用 `top_molecules` 指定取分数最优的前 k 个分子，逐分子分析。
- 涉及：`domain/analysis.py`。

#### P1-4 分数可读与跨批次排序

- `efficiency_profile` 增加原始分数列。
- `rank_candidates` 支持同条件多批次合并：同引擎、同力场、同受体指纹、同盒子、同关键参数时合并，保留 `source` 列。
- 输出 `raw_score`、`batch_percentile`、`batch_rank`、`global_rank`。分位数只表示批内相对位置，不能当作统一的绝对结合能力。
- 同一分子重复对接时保留执行记录，按显式策略选择参与综合排名的那一条，不静默平均。
- 条件不一致时拒绝合并并建议分层输出。
- 涉及：`domain/analysis.py`。

#### P1-5 位姿几何

- 新增只读 `pose_geometry`：质心、与盒子中心的距离、相对最优位姿的 RMSD、接触数、几何状态。
- RMSD 只在同一分子的多个位姿之间计算，最优位姿作参照；不同分子之间不计算这种 RMSD。原子对应与对称原子处理方式写进输出说明。
- 挂到 docking 与 analysis 两个角色。
- 涉及：`domain/analysis.py`、`roles/agents.toml`。

#### P1-6 obabel 预检与故障分类

- 批量准备启动前做最小真实转换：检查可执行文件、版本、代表性 PDB、返回码、输出可解析性、必要原子与化学信息。
- 连续出现同类工具或环境错误时暂停批次，进入 `environment_blocked`，其余记 `not_attempted`。
- 环境修复后恢复原 Job，只处理未完成部分。
- 涉及：`domain/ligand.py`、`domain/docking.py`。

#### P1-7 结论的结构化验收

- analysis 的交付物改为结构化表（本轮先做 analysis，mechanism 仍为内容档案），至少包含：来源产物、总体与已分析、已排除数量、分数分位数、逐分子分数。
- `output_contract` 分三层检查：字段与类型（Schema）、分位数顺序与样本数（Semantic）、来源产物是否真实存在（Provenance）。
- 字段齐全只证明报告有可验证的数据结构；机制解释仍要区分观察、解释与待验证假设。
- 涉及：`validators/output_contract.py`、`roles/templates.py`、`domain/analysis.py`。

#### P1-8 长任务异步 Job

- 按 §3.5 在执行层增加轻量 Job 记录：编号、指纹、状态、进度、输入参数、结果、错误。
- `dock` 与 `ingest` 支持 `background=true`；逐条结果增量写清单；支持取消、失败重试与断点续跑。
- 新增 `job` 工具（`status` / `cancel` / `retry` / `resume`），挂在 `worker_ro`。
- 默认同步等待的执行路径不占住事件循环：逐文件或逐分子提交线程，主协程等待完成事件，并定期发布进度。
- 涉及：`domain/ligand.py`、`domain/docking.py`、`execution`（Job 记录）、`core/agent/tools.py`、`core/event.py`、`roles/agents.toml`。

#### P1-9 对接全局并发与活动作业去重

**已实施（2026-12-13）**：`jobs.submit` 按 `kind + 执行指纹` 合并正在跑的同参数作业，指纹覆盖除 `force`、受体与配体 handle 之外的全部参数（含 `offset` / `limit` / `only_ids`）；进程内共享核数额度，按 `jobs × cpu` 预占，不足时直接失败并写明剩余核数（不做排队）；后台提交不再抢 `_input_lock`；`job status` 输出逐条失败明细与截断后的剩余清单；`job status` 不再被重复调用守卫当成重复写调用。机器画像与跨进程额度仍待 P1-10。

**现状**：CPU 预算按单次调用计算。`ses_0263` 一次提交 4 个后台 dock，每个 `jobs=4`，各自把 `VSA_DOCK_CPU_BUDGET`（64）除以 4，得到 4 × 4 个 Vina、每个 16 核，合计 256 个线程；四条作业的指纹都只取 `receptor|ligandset`，`jobs.py` 提交前不查活动作业，于是四份输入同时启动，整机失去响应。

- 执行指纹改成完整输入：受体内容、配体集内容、盒子、力场与参数、`offset` / `limit` / `only_ids`。`jobs.submit` 先按 `kind + fingerprint` 查活动作业（`pending` / `running`），命中就返回已有 `job_id`，不新建执行；`force=true` 才生成新版本。指纹包含批次范围，不同 `offset` 不会被误合并，同一批重复提交才会收敛到一个作业。
- 全局额度：所有活动 dock 作业共享同一份额度，上限由 P1-10 的机器画像给出。启动 worker 前按 `jobs × cpu` 申请额度；`cpu=0` 先换算成具体核数（`budget // jobs`），不让多个 Vina 同时以「用满全部核」启动。额度不足时作业停在 `pending`，`job status` 写明等待原因；结束、失败或取消都在 `finally` 释放额度，按创建顺序唤醒下一个。
- 同时运行的 Vina 进程数由核数与内存共同算出；进程数与 `jobs × cpu` 两条都满足才启动。默认 `jobs=1`；需要覆盖大批分子时用一个作业跑完，不把同一份输入分成四个批次并行。
- 工具描述与规则补一条：同一受体与配体集只保留一个后台作业；要续跑用 `resume`，要换批次范围先等前一个结束或取消。
- 判据：4 个同指纹后台提交只产生 1 个活动执行；`budget=4` 时两个 `jobs=2` 的作业不会同时启动，第二个显示 `pending`；取消第一个后第二个启动；不同指纹作业的总 `jobs × cpu` 不超过预算；同一输入不同 `offset` 仍是两个作业。
- 涉及：`domain/jobs.py`、`domain/docking.py`、`compute/profile.py`、`roles/agents.toml`、`dist/rules/agents/docking.md`、`tests/test_agent.py`。

#### P1-10 机器画像与分任务额度

**现状**：`dock` 默认用 `os.cpu_count()`，`prepare_ligands` / `ingest` 默认固定 8，两者各算各的；容器 cpuset、cgroup 配额与可用内存都没有参与，派发阶段也不知道机器还能接多少。同一台 64 核机器上，四个 `jobs=4` 的 dock 各自都认为自己在预算内。

- 新增 `compute/profile.py`：可用核数取 `sched_getaffinity`、cgroup `cpu.max` 与 `os.cpu_count()` 的最小值，再预留 1–2 核；可用内存取 `MemAvailable` 与 cgroup 剩余内存的较小值；GPU 复用 `compute/device.py` 与 `compute/lease.py`。
- 每类任务声明成本：dock 按 Vina 进程数、每进程核数与内存估算；prepare/ingest 按 worker 数与单 worker 峰值；affinity/finetune 按显存。初值写常量，实测后调整。
- 派发与执行共用一个额度账本：`dispatch_campaign` 把本机最多 `jobs` / `cpu` / 并发进程数写进任务书；`dock`、`prepare_ligands`、`ingest` 启动前申请同一份额度，申请不到就排队，同步调用直接拒绝并给出可用值。dock 与 prepare 同时运行时占用相加，不得超过可用核数与内存。
- 环境变量只收紧：`VSA_DOCK_CPU_BUDGET`、`VSA_COMPUTE_CPU_BUDGET` 高于画像时按画像截断，显式 `VSA_ALLOW_OVERCOMMIT=1` 才放行。
- 判据：8 核 16 GB 画像下 4 个 `jobs=4` 的 dock 不能同时启动；cgroup 限 4 核而 `os.cpu_count()` 报 64 时按 4 核算；内存不足时并发 worker 数下降；环境变量高于画像时默认被截断；dock 与 prepare 同时运行时总和不超过画像。
- 涉及：`compute/profile.py`、`domain/docking.py`、`domain/ligand.py`、`compute/limits.py`、`compute/manager.py`、`execution/spawn.py`、`tests/test_agent.py`。

### 4.3 P2 与后议

- **P2-1 BashTool 执行器**：POSIX 上显式用 `/bin/bash -c`，Windows 保持现状，补一条 bash 语法用例（`tools.py:799`）。
- **P2-2 主控收回 bash**：从 orchestrator 档移除 bash，产物改走登记表与 `read`/`grep`；没有 bash 的会话不再带命令语法与平台说明。
- **后议一：通用批处理 API**。本轮的轻量 Job 只服务 `dock` 与 `ingest`；把提交、查询、重试接口推广到全部领域工具，等出现第二个真实需求再做。
- **后议二：计划注册中心**。当前用 `TaskSpec.revision` 加预览记录即可解决修订丢失；出现回放与复核历史计划的需求时再引入。
- **后议三：按库总量自动选择全库模式**。保持显式：用户要求全库时才写 `full_library`。

## 5 数据形状

### 5.1 配体集清单

```json
{
  "schema_version": 1,
  "kind": "ligandset",
  "counts": {
    "input": 168610,
    "selected": 400,
    "ok": 324,
    "degraded": 76,
    "failed": 0,
    "skipped": 0,
    "unverified": 0,
    "pdbqt_usable_rate": 1.0,
    "remaining": 168210,
    "next_offset": 400
  },
  "degraded_ids": ["037_ARG_TRP", "018_ALA_TRP"],
  "records": [
    {
      "id": "014_ALA_PHE",
      "source": "014_ALA_PHE.pdb",
      "route": "meeko",
      "conversion_status": "success",
      "pdbqt_usable": true,
      "pose_pdb_exportable": "unknown",
      "quality_status": "ok",
      "error_kind": "",
      "error": ""
    }
  ]
}
```

### 5.2 对接清单

```json
{
  "schema_version": 1,
  "kind": "docking",
  "input_key": "sha256:…",
  "selected_ids": ["014_ALA_PHE", "037_ARG_TRP"],
  "counts": {
    "input": 400,
    "selected": 400,
    "docked": 400,
    "pdb": 324,
    "failed": 76,
    "degraded": 76,
    "remaining": 0,
    "best_score": -10.216,
    "pose_pdb_exportable_rate": 0.81
  },
  "results": [
    {"id": "142_HIS_TRP", "score": -10.216, "status": "ok", "rank": 1}
  ],
  "failures": [
    {"id": "009_ALA_HIS", "reason": "no_pdb", "error_kind": "format_error"}
  ]
}
```

### 5.3 授权记录

见 §3.4.1。确认页展示 `allowed_tools`、`scope`、`expires_at`；子会话只读生效记录，不写。

### 5.4 registry 明细

请求：

```json
{"kind": "ligandset", "handles": ["ligandset#1"], "detail": "members", "status": "degraded", "limit": 50, "cursor": null}
```

输出先给 `total` 与状态分布，再给一页条目，末尾写 `next_cursor`；翻页按稳定排序键。

### 5.5 覆盖规格

试跑：

```json
{"source_total": 168610, "expected_docked": 400, "coverage_mode": "pilot", "allow_exclusions": false, "exclusions": []}
```

全库：

```json
{"source_total": 168610, "expected_docked": 168610, "coverage_mode": "full_library", "allow_exclusions": true, "exclusions": [{"id": "001_ALA_ALA", "reason": "environment_error"}]}
```

### 5.6 任务进度记录

`completed` 每条在现有 `role`、`goals`、`outputs` 之外增加可选字段：`task_id`、`revision`、`outcome`、`artifact_refs`。旧记录缺这些字段时，按角色与目标匹配，视为已覆盖。

## 6 回归测试

全部离线，使用 `FakeModelServer` 与登记表夹具。

| 场景 | 预期行为 |
| --- | --- |
| 正常回复收尾，放大子目标未完成 | 停在 `critical_review`，`turn.done` 与 `campaign_state` 一致 |
| 普通追问 | 不触发完整闸门 |
| 400 / 168,610，试跑规格 | 按 400 判定；全库规格下按源清单分母判定，不能通过 |
| 根会话授权 | 子会话免重复询问；不同 `root_id` 不继承；子会话无法扩大范围 |
| 权限 `hold` | 挂起后可恢复；拒绝后终止；重启后不丢 |
| 预览带 patch、确认不带 | 修订仍然生效；版本变化时拒绝旧预览 |
| 同一子目标重复派发 | 预览显示可复用；不新建子会话 |
| 不合法 stage | 预览时直接指出 |
| 76 个失败分子 | `registry detail=members` 分页拿到真实 id 与原因 |
| 76 个降级产物 | 不显示为 76 个正常产物；`pdbqt_usable` 为真的仍可对接 |
| `only_ids` 重跑 | 只处理指定分子；未知 id 报错；无可用 PDBQT 的 id 单独列出 |
| 同输入重复对接 | 顺序调用复用；并发调用只执行一次；`force` 生成新版本 |
| 同指纹四个后台 dock | 只保留一个活动执行，其余返回同一 `job_id` |
| 两个不同指纹作业共享小预算 | 总 `jobs × cpu` 不超预算；后一个 `pending`，前一个结束后启动 |
| 同一输入不同 `offset` | 视为两个批次，不合并成一个作业 |
| 8 核 16 GB 机器提交 4×4 的 dock | 拒绝或排队，并给出本机最多 jobs / cpu |
| cgroup 限 4 核、`os.cpu_count()` 报 64 | 按 4 核计算，不按 64 |
| 可用内存不足 | 并发 worker 数按内存下调 |
| 环境变量高于机器画像 | 默认截断到画像；显式 `VSA_ALLOW_OVERCOMMIT=1` 才放行 |
| obabel 连续崩溃 | 预检截停；运行中熔断；修复后只处理剩余 id |
| pose 未知 id | `action=list` 直接给合法 id；`top_molecules` 不混淆分子间位姿 |
| 五个同条件批次 | 合并保留来源与原始分数；分位数标注为批内 |
| 只有 counts 的报告 | 不能生成分位数交付物；缺分位数时验收提示 |
| 模型连接失败 | 只重发当前请求，已完成工具不重跑 |
| 执行到第 3 批断线 | 恢复后前三批不重跑 |

命令：

- 单项：`python tests/test_agent.py --only <组名>`
- 内核：`python tests/test_smoke.py`
- 全量：`python tools/check_all.py`

## 7 实施顺序

| 阶段 | 内容 | 依赖与通过标准 |
| --- | --- | --- |
| 一 | P0-2 家族授权与挂起；P1-1 预览修订；P1-2 预览补全；P0-1 的闸门位置（子目标覆盖） | 派发与权限判据；正常回复收尾被拦；普通追问不受影响 |
| 二 | P0-3 登记表明细；P0-6 ingest 状态；P0-4 dock 子集；P0-5 输入幂等与并发 | 清单可读、降级可查；子集与并发判据 |
| 三 | P0-1 的覆盖与质量（依赖阶段二）；P1-7 结构化验收 | 试跑与全库两种规格的验收判据 |
| 四 | P1-3 pose 枚举；P1-4 分数与多批次；P1-5 位姿几何；P1-6 预检；P1-8 异步 Job | 诊断能力判据；断线恢复与并发判据 |
| 四·补 | P1-9 对接全局并发与活动作业去重；P1-10 机器画像与分任务额度 | 同指纹只一个执行；额度来自机器画像；总 Vina 进程、CPU 与内存不超预算；取消释放额度 |
| 五 | P2-1 bash 执行器；P2-2 主控收回 bash | 判据全量通过 |

阶段一只做子目标覆盖的闸门位置，覆盖率留在阶段三，避免闸门依赖尚未修好的清单。阶段二的两项先于阶段三。

阶段一已完成：闸门在正常回复收尾前判定、完成记录带任务号与版本；预览的修订暂存与确认复用；任务家族授权（工具名单、分子预算、版本、24 小时有效期、可撤销）与「先扣住」的持久化恢复。判据见 `--only delivery`、`--only authorization`、`--only authorization-in-loop`。

阶段二已完成：登记表支持 `detail=summary/members/rows`、`status` 过滤、`limit`/`cursor` 分页，给出 `total`、`next_cursor` 与状态分布，manifest 带 `schema_version`；ingest 与 prepare 记录按 `ok/degraded/failed/skipped/unverified` 归类，并给出可用率与 `error_kind`，同批连续 5 次工具或环境错误暂停并记 `not_attempted`；`dock` 支持 `only_ids`/`exclude_ids`，先按编号收窄再应用 `offset`/`limit`，未知编号与不可用编号分开报错；`input_key` 由输入指纹生成，同一输入单飞执行并复用已有产物，`force=true` 生成新的执行版本。判据见 `--only ingest-status`、`--only registry-detail`、`--only dock-subset`。

阶段三已完成：意图与任务规格带 `acceptance_scope`（源清单总量、要求接入数、试跑或全库、排除项），任务编译器把它带进 `TaskSpec`，验收闸门按登记表计数算出接入、准备、对接与合格完成四个比率；`batch_coverage` 与 `batch_quality` 两类条件只有 `source="contract"` 时阻塞，数据缺失写 `coverage_unverified`。analysis 的 `ScoringReport` 改为 `candidates.json` 表，带 `summary` 与分位数；`output_contract` 按字段、计数与分位顺序、来源 handle 三层核对。判据见 `--only coverage`、`--only structured-acceptance`。

阶段四已完成：P1-3 pose 枚举、P1-4 跨批次排序、P1-5 位姿几何、P1-6 obabel 预检、P1-8 长任务异步 Job；P1-9 的进程内并发额度、同参数作业合并、状态失败明细与 `job status` 只读豁免已完成。P1-10 机器画像与跨进程额度未开始：可用核数仍取 `os.cpu_count()`，容器配额与可用内存没有参与，dock 与 prepare 的额度也尚未相加。

阶段五已完成：`BashTool` 在 POSIX 上显式走 `/bin/bash -c`，Windows 保持原样；orchestrator 档移除 bash，主控改用登记表与 `read`/`grep` 读产物，命令语法与平台说明只在有 bash 的会话里出现。判据见 `--only bash`、`--only orchestrator-tools`。

## 8 取舍说明

- **`hold` 进入本轮**。第一版把它放到后议；本次按持久化挂起实现，只保存待执行调用，不引入可暂停的通用执行器。
- **异步 Job 采用轻量方案**。只覆盖 `dock` 与 `ingest`，复用登记表与会话状态；不做面向全部工具的通用批处理平台。
- **额度按机器画像与任务类型分配**。dock 与 prepare/ingest 共享可用核数与内存，环境变量只收紧；不引入跨机器的集群调度，也不按用户请求直接放大并发。
- **覆盖率分母取完整源清单**。准备子集只出现在合格分子完成率里；全库模式由用户显式要求。
- **分位数只表示批内位置**。跨批次输出保留原始分数、批内分位、批内秩与综合秩，避免把相对位置读成绝对结合能力。
- **规则文件与代码项分开排期**。规则负责引导，代码负责判定。

## 9 不做清单

- 不增加 Agent，不调整 Principal 与 8 个专业角色的分工。
- 不改调度器主循环与派发顺序。
- 不让子 Agent 扩大家族授权。
- 不在 `turn.done` 之后才运行验收闸门。
- 不用当前已准备或已对接的子集充当覆盖率分母。
- 不把批内分位数解释为统一的绝对分数。
- 不对同一分子的重复执行静默取平均。
- 不默认启用全库模式。
- 不在本方案内实施主控收回 bash，等单独确认。
