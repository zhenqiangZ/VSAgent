# RT5 并行共享契约（RT5-PARALLEL-CONTRACTS）

- **契约版本**：`rt5-parallel-contracts/1.0.0`（Wave 0 / RT5-P00 冻结，2026-12-24）
- **基线版本**：`rt5-p00-baseline/1.0.0`，见 `.probe/rt5-p00/baseline.md`
- **夹具版本**：`rt5-parallel-fixtures/1.0.0`，见 `tests/fixtures/rt5_parallel/`（清单 `MANIFEST.json`）
- **适用范围**：Wave 1（S01–S07 并行开发）、Wave 2（P10 集成接线）、Wave 3（S08 独立验收）
- **约束级别**：本文件冻结字段名与语义。并行包可以用各自的 Python 类/模块实现，但同一字段在不同模块中不得出现不同含义；不得修改本契约或合成夹具来迁就实现。

## 0. 使用与变更规则

1. `docs/autonomy/RT5-PARALLEL-CONTRACTS.md` 与 `tests/fixtures/rt5_parallel/` 在并行期间是**只读共享输入**。S01–S07 只读消费，不得改写；P10 只做接线适配，不改变字段语义。
2. 本契约一旦冻结，任何变更必须写明：变更内容、原因、影响阶段、契约/夹具版本号，并记录在文末“变更记录”。变更提案先由 P10/P00 记录并等待人工复核，不得静默改字段。
3. 并行包只修改所有权矩阵中自己拥有的文件。发现必须修改禁止列表中的文件时，在自己新模块内实现并把接入需求写入回执的“并行集成说明”，由 P10 在 Wave 2 统一接线。
4. “空项省略”只适用于面向模型/用户的渲染文本与字段数组（无值不输出占位符）；结构化契约记录中的必填字段应保留并给出空字符串/空数组/`null` 的明确定义。
5. 所有夹具为合成数据，不含真实用户会话、真实结构文件或密钥；`04_five_round_replay/round_prompts.json` 只用于离线回放，严禁注入产品规则。

---

## C1｜输入对象与运行状态（C1 v1.0.0）

**生产方**：S01（`execution/workspace.py`、`execution/scientific_runtime.py`、`execution/task_grant.py` 及新增输入契约模块）
**消费方**：S02、S03、S05、S07；P10、S08

### C1.1 输入对象字段

```json
{
  "ref": "artifact#2",
  "kind": "file | dir | report_dir | registered | unavailable",
  "purpose": "string",
  "access": "read_only | read_write",
  "members": ["relative/path"],
  "entrypoint": "report.md",
  "version": "string",
  "readonly": true,
  "state": "ready | missing | changed | denied | unsupported",
  "reason": "string",
  "impact": "string"
}
```

| 字段 | 类型 | 语义（冻结） |
|---|---|---|
| `ref` | string | 任务输入声明中的稳定引用（如 `artifact#2`），同一会话/任务尝试内唯一；不因文件改名或重新排序改变。 |
| `kind` | enum | 声明类型：`file` 普通文件；`dir` 普通目录；`report_dir` 带声明入口与获准成员的报告目录；`registered` 已登记对象；`unavailable` 无法分类或无法取得源对象。`kind` 表达声明类型，当前可访问性由 `state` 表达。 |
| `purpose` | string | 该输入对当前任务的用途（如 `prior_review`）；用于展示与权限说明，不决定授权。 |
| `access` | enum | 声明访问方式：`read_only` 或 `read_write`。实际读写还必须满足 `readonly` 与隔离验证；声明本身不授予权限。 |
| `members` | string[] | 获准成员清单：规范化相对路径（POSIX，无 `..`、无绝对路径、不含符号链接），按字典序排序。`file`/`registered` 可为空；`dir`/`report_dir` 只列获准成员；**未授权同级文件或目录内未列成员不得进入 `members`，也不得随整目录挂载暴露**。 |
| `entrypoint` | string | 仅 `report_dir` 使用：来自登记/声明的入口文件相对路径，必须属于 `members` 且可读；不得靠猜测“看起来像报告”的文件名。其他类型为空字符串。 |
| `version` | string | 对象内容版本的不透明稳定标识。普通文件为流式内容摘要；`dir`/`report_dir` 由排序后的获准成员相对路径、类型与内容版本计算，**不得对目录调用 `read_bytes`，也不得以目录 mtime/大小冒充版本**；成员或内容变化必须改变版本。 |
| `readonly` | bool | 框架实际保证的只读性：原始对象在宿主与隔离视图中均不可写，并通过隔离挂载/写入探测核验。仅声明 `read_only` 不等于 `readonly=true`。 |
| `state` | enum | `ready` 已验证可用；`missing` 对象/入口/成员缺失；`changed` 成员、内容或版本与声明不一致；`denied` 未授权、越界、符号链接/特殊文件或只读性被破坏；`unsupported` 类型不支持或异常对象。任一输入失效只影响该对象对应的依赖工作，不得覆盖整个运行环境状态。 |
| `reason` | string | 对象级原因（机器可读码/短语或可解释文本），无异常时为空字符串；不得含未替换占位符。 |
| `impact` | string | 对象级影响说明（哪些工作被阻塞、哪些工作仍可继续），无异常时为空字符串。 |

### C1.2 运行时状态分层（必须分别表达）

运行时状态**不得**用一个 `environment_ok` 之类总闸覆盖输入与解释器；至少分别给出：

| 层 | 必需语义 |
|---|---|
| `interpreter_state` | 受控解释器是否可用、路径/版本、`ready: bool`、原因；输入失效不得把 `interpreter_ready` 置为 false。 |
| `dependency_state` | 已验证依赖与实际版本、未探测项、探测失败项、明确不可用项；安装版本不等于功能验证。 |
| `sandbox_state` | 隔离后端及其版本/可用性、目录/网络/进程隔离、HOME 隔离、输入可读与只读探测结果、资源限制与未验证原因。 |
| `input_states` | 每个 C1 输入对象的当前状态（按 `ref` 映射或列表），包含对象级 `state`/`reason`/`impact`。 |
| `workspace_state` | 工作目录、输出目录、临时目录及可写范围、是否只读、已验证的访问边界。 |
| `execution_capabilities` | 按工具/操作表达当前可用的执行能力与任务级授权支持（如 `bash_task_grant: {supported, reason, scope_revision}`）；由各层独立条件推导，不能从单一总闸或模型声明推导。 |

### C1.3 强制不变量

- 必需输入失效只阻塞依赖它的工作；可选输入失效时必须先将其从有效挂载移除并重新验证，确认隔离可靠后才可使用剩余范围；被移除的输入不得继续出现在有效挂载中。
- 隔离后端不可用、只读性破坏或隔离未验证时，无 Bash 任务级授权；**禁止通过直接放宽 `task_grant._supported` 去接受任意 `input_unreadable` 来恢复授权**。
- 宿主与隔离进程必须核对同一份输入描述（类型、入口、成员与内容版本）；验证完成到执行之间版本变化必须重新验证；缓存键至少包含尝试标识、授权范围、清单修订与隔离后端能力。
- 输入异常不得被概括为“Python 不可用”；审批选项只按真实可用能力与授权范围给出。权限选择行为以夹具 `05_permission_stubs/` 的事件语义为准（本次/任务/拒绝、同范围任务授权只展示一次、单次批准不覆盖后续、撤销/重试/结束清除授权）。

---

## C2｜任务环境与能力清单（C2 v1.0.0）

**生产方**：S02（`execution/spawn.py` 的环境/首条消息文案区、新增环境上下文模块、相关环境规则文本）
**消费方**：S03、S04、S07；P10、S08

### C2.1 环境上下文必填字段

| 字段 | 类型 | 语义（冻结） |
|---|---|---|
| `work_directory` | string | 当前任务实际工作目录。独立任务工作区时为隔离工作区 `work/`；主会话/维护模式按真实模式渲染。 |
| `output_directory` | string | 实际交付目录（任务工作区 `outputs/` 或对应真实范围）；未启用独立工作区时不得虚构。 |
| `available_inputs` | array | C1 输入对象列表（或等价字段投影），只包含本次获准且当前状态可用的输入；状态异常也要表达为对象级条目，不能静默漏掉。 |
| `runtime_identity` | object | 当前运行身份：至少含 `user`/`home`/`workspace_mode`（`project｜task｜maintenance`）/`sandbox_backend` 以及对应当前会话/任务/尝试的脱敏标识。渲染时隐藏宿主私有路径。 |
| `capabilities` | object | 见 C2.2；明确区分已验证可用、未探测、探测失败、明确不可用。 |
| `dynamic_lines_version` | string | 动态环境块版本（内容哈希或单调版本）。输入新增/撤权/重试/恢复/能力变化必须改变该版本；消费方按版本替换动态段，恰好出现一次，不得追加旧段。 |

### C2.2 `capabilities` 字段与状态枚举

能力状态枚举冻结为：`verified`（已验证可用）、`unprobed`（未探测）、`probe_failed`（探测失败）、`unavailable`（明确不可用）。

```json
{
  "interpreter": {"status": "verified", "path": "string", "version": "string", "reason": ""},
  "verified_packages": {"numpy": "1.26.4"},
  "unprobed_packages": ["string"],
  "probe_failed_packages": [{"name": "string", "reason": "string"}],
  "unavailable_packages": {"name": "reason string"},
  "isolation_backend": {"status": "verified", "backend": "bwrap", "version": "string",
                        "directory": true, "network": true, "process": true, "resources": false},
  "resource_limits": {"cpu": "unknown", "memory": "unknown", "pids": "unknown",
                      "disk_quota": "unknown", "runtime_timeout_seconds": 600},
  "verified_at": "ISO-8601 UTC string"
}
```

- 只有当前受控解释器**实测通过**的能力/库进入 `verified_*`；安装版本、导入名或历史清单不能冒充功能验证。未探测、探测失败与明确不可用必须分别表达。
- 资源限制未实际验证时只能写 `unknown` 或明确 false，不得声明已启用；验证时间缺失省略该字段而不发送占位符。
- `available_inputs` 必须与 C1 同义；S02 不复制第二套输入判断，只读消费 S01 接口或 P00 契约桩。

### C2.3 渲染与集成规则

- 环境说明必须由单一动态生成器产生（复用/扩展 `dynamic_environment_lines` 或新增 `build_task_environment_context`，具体命名由 S02 在集成说明中登记）。稳定规则只讲原则，其他模块不得再手写相互独立的工作目录说明。
- 必须删除旧共享工作目录静态文案（如 `spawn.py` 中“你与父会话共享工作目录、runs/ 与登记表，handle 可以直接引用。”）及其旧模板变量/兼容回退；不得新旧两段同时保留。
- 区分三种能力并在提示中如实表达：引用能解析、文件能读取、共享状态能修改；没有显式共享能力时不得暗示可以访问上级目录、父会话工作区或未授权登记表。
- 展示中不得出现未替换占位符、空占位符、宿主私有路径、未授权对象或超出实际授权的位置；报告目录只指向声明的入口。
- 主会话、任务子角色、维护模式、无工具角色分别按真实范围渲染；非 Pocket 角色不继承 Pocket 专属说明；中文/英文规则与恢复路径都要覆盖。
- 撤权后下一次请求不得有过期能力；新增输入、撤权、重试、恢复后动态段被**替换**而不是追加，环境块在最终消息中恰好出现一次。

## C3｜工具结果引用与投影（C3 v1.0.0）

**生产方**：S03（`roles/prompt.py`、`execution/read_cache.py`、新增结果存储/投影模块）
**消费方**：S04、S05、S07；P10、S08

### C3.1 结果引用字段

```json
{
  "result_id": "result_0026",
  "session_id": "ses_x",
  "task_id": "task_x",
  "attempt": 1,
  "call_id": "call_x",
  "version": "string",
  "status": "success | error",
  "format": "json | csv | table | log | text",
  "source_complete": true,
  "stored": true,
  "total_chars": 7703,
  "visible_chars": 1800,
  "visible_ranges": [[0, 1800]],
  "omitted_ranges": [[1800, 7703]],
  "recoverable": true,
  "expiry": "string",
  "read_handle": "string"
}
```

| 字段 | 语义（冻结） |
|---|---|
| `result_id` | 由框架按 `session_id`、`task_id`、`attempt`、`call_id`、`version` 绑定生成的结果引用；不得由模型编造；跨任务同号引用不能互读。 |
| `session_id`/`task_id`/`attempt`/`call_id` | 生成该结果的真实执行身份；用于权限、版本与跨任务隔离校验。 |
| `version` | 结果内容/投影版本；源结果变更或重新执行后必须改变，旧授权/旧版本缓存不得命中。 |
| `status` | `success`（执行成功，内容可能仍需投影）或 `error`（失败结果同样可保存/投影）。 |
| `format` | 原始内容格式：`json`、`csv`、`table`、`log`、`text`。 |
| `source_complete` | 采集端是否完整取得原始输出。`false` 表示采集端已丢失部分内容，**不得**把丢失部分标记为可恢复。 |
| `stored` | 完整源内容是否保存在受控存储中；只有 `stored && source_complete` 才可能有完整恢复。 |
| `total_chars` | 原始内容总字符数（Unicode 码点数，统一口径）；采集端丢失时按实际保存内容记录并在 `source_complete` 标明。 |
| `visible_chars` | 本次注入/展示可见字符数，必须等于 `visible_ranges` 长度之和。 |
| `visible_ranges` | 可见区间列表，半开区间 `[start, end)`，单位同 `total_chars`；按起点排序且互不重叠。 |
| `omitted_ranges` | 省略区间列表，半开区间 `[start, end)`；与 `visible_ranges` 共同覆盖 `[0, total_chars)`，无重叠、无越界。 |
| `recoverable` | 当前是否可通过读取接口按权限恢复。仅当 `stored`、`source_complete`、权限/版本有效且未过期时可为 true；撤权、过期、跨任务访问后必须为 false 或读取时返回真实拒绝原因。 |
| `expiry` | 过期时间（ISO-8601 UTC 字符串）；无过期时为空字符串；过期后不可补读。 |
| `read_handle` | 读取接口的不透明句柄；只是定位入口，不自动授予权限，也不得单独作为交付物。 |

### C3.2 投影规则（统一可见投影）

- JSON：只按完整记录/字段生成合法子集，不得截断字符串导致非法结构；预算放不下一整条记录时给出记录定位与获取方式，不伪造闭合 JSON。
- CSV：正确解析引号内换行，保留表头与完整记录；不得按字符硬切导致半行/字段缺失。
- 表格：保留列名与完整行并标明省略行范围；行列对应关系不得破坏。
- 错误日志：优先保留异常类型、异常消息与必要上下文。
- 普通文本：按段落或行分页；标明省略范围，不制造“看起来完整”的假象。
- 所有格式的 `visible_ranges`、`omitted_ranges`、`visible_chars` 与实际可见范围一致；不得用旧二次裁剪替代统一投影。保留工具采集安全上限与父级预算，删除被统一投影替代的旧硬截断分支与字段别名。
- 结果引用不自动成为正式交付；完整正文不得写入指标、日志或审计正文。

### C3.3 读取接口语义

- 读取接口按 `result_id` 支持：行区间、记录/字段或指定内容区间取回；提供一致的定位方式，无需为每种专业计算新增工具。
- 每次读取前重新核验权限、版本、过期与撤权状态，再按范围缓存；权限撤销、过期、跨任务或旧版本访问返回真实原因，不泄露已失权内容。
- 重复请求的内容仍在可见范围内时只给定位；已折叠时恢复必要片段；用户明确要求全文时按页完整遍历并校验缺页与重复。
- 已成功执行程序的结果应可直接复用，Agent 不应仅因展示不全而重跑原程序；因展示省略（`source_complete=true`）与采集端丢失（`source_complete=false`）必须可区分。

---

## C4｜上下文项生命周期（C4 v1.0.0）

**生产方**：S04（`planning/context.py`、`execution/turn_record.py`、`execution/runtime_metrics.py`、新增上下文生命周期模块）
**消费方**：S05、S07；P10、S08

### C4.1 字段

```json
{
  "source_id": "string",
  "version": "string",
  "kind": "string",
  "status": "active | resolved | superseded | archived | invalidated",
  "relevance": "string",
  "recoverable": true,
  "superseded_by": null,
  "reason": "string"
}
```

| 字段 | 语义（冻结） |
|---|---|
| `source_id` | 上下文项来源的稳定标识（如某消息/工具结果/结果引用/事实的 ID），与 `version` 共同定位一个版本。 |
| `version` | 来源内容版本，与 C3/C5 的版本语义一致；版本变化是新项，不得悄悄覆盖旧版本。 |
| `kind` | 来源类别（生产方稳定标签，如 `user_message`、`task_state`、`input`、`fact`、`tool_result`、`evidence`、`summary`；可扩展但消费方不得假设未声明标签的含义）。 |
| `status` | 生命周期状态：`active` 当前有效；`resolved` 已解决/已完成且可折叠；`superseded` 已被明确替代；`archived` 已归档（仍可追溯）；`invalidated` 已失效（如失败重试后的旧结果、撤权内容）。 |
| `relevance` | 对当前请求的相关性分类，冻结为 `current`（当前请求必需）、`supporting`（可能支撑证据）、`historical`（仅追溯）、`none`（无当前相关性）。不得仅凭该字段自动改变状态。 |
| `recoverable` | 当前是否可按 C3 权限/版本/过期规则恢复原文；撤权、过期、跨任务或未保存时必须为 false。 |
| `superseded_by` | 当且仅当 `status="superseded"` 时给出替代项的 `source_id`（可带版本）；其余状态为 `null`。 |
| `reason` | 状态变化原因；非 `active` 状态必填，`active` 可为空字符串。 |

### C4.2 状态转换与组装规则

- 只有**明确替代关系**、**成功重试**、**正式结果已保存**三类证据可以把 `active` 改为 `resolved`/`superseded`/`archived`/`invalidated`；没有证据必须保持原状态。冲突证据不得自动把旧版归为过期/被替代，应同时保留差异供核对。
- 组装前固定：用户约束、当前任务、输入身份、未解决异常、关键引用、工具调用与返回配对；不得丢失尚未交付的唯一事实。只折叠可恢复的旧版本和已解决流水，保留简明结论、适用条件、版本与恢复入口。
- 折叠后可恢复；已失权/跨任务内容不可恢复；撤权内容移出当前可用视图，但历史审计仍服从访问控制。旧版本仅用于追溯，恢复时按权限重放目标片段并注明已被替代；用户明确要求重新执行时必须实际重新执行，不得复用旧答案冒充本次结果。
- 优化前后对照必须基于最终序列化消息的可见性，不得通过填充前缀、隐藏需求或缩减已要求输出来改善数字；本地估算不得冒充供应商用量。

---

## C5｜事实绑定与结果一致性（C5 v1.0.0）

**生产方**：S05（`execution/reports.py`、`execution/report.py`、新增事实绑定/一致性校验模块）
**消费方**：S06、S08；P10

### C5.1 事实记录字段

```json
{
  "fact_id": "fact_001",
  "source": "string",
  "version": "string",
  "object_key": "string",
  "field": "string",
  "value": "any",
  "unit": "string",
  "condition": "string",
  "missing_kind": "null | zero | not_applicable | untested | read_error | unknown",
  "missing_reason": "string",
  "display_precision": 2,
  "result_id": "result_001"
}
```

| 字段 | 语义（冻结） |
|---|---|
| `fact_id` | 事实记录唯一标识；同一事实跨展示位置复用同一 `fact_id`。 |
| `source` | 事实来源（结果引用、数据文件/来源标识）；必须可追溯。 |
| `version` | 来源版本；来源替换后旧事实不得冒充新版本。 |
| `object_key` | 稳定对象键，用于跨行/跨表绑定；**禁止按数组位置、行号、显示名或“数字在原文出现过”判定绑定**。相同显示名可对应不同对象键。 |
| `field` | 对象字段名（如 `distance`）。 |
| `value` | 来源原始取值（保留原精度/类型；除值为零等情况外不做静默改写）。 |
| `unit` | 明确单位；无量纲用空字符串；不得默认添加单位。 |
| `condition` | 条件/协议/适用范围；不同条件不得混为同一事实。 |
| `missing_kind` | 缺失/边界分类：字段本身为 JSON `null` 表示正常有效值（无缺失分类）；字符串 `"zero"` 表示真实数值零（此时 `value` 必须为 0，不得当缺失/空值）；`"not_applicable"` 不适用；`"untested"` 未测；`"read_error"` 读取失败；`"unknown"` 原因未知。当 `value` 为 JSON `null` 时，必须使用 `not_applicable｜untested｜read_error｜unknown` 之一说明缺失类型，无法判断时用 `unknown` 并保留未知。 |
| `missing_reason` | 缺失/未知原因说明；缺失类型非正常值时应尽量给出可核查原因，未知就写未知并说明对结论的影响。 |
| `display_precision` | 展示精度（非负整数小数位）；舍入/换算规则必须有声明依据，同时保留原值。 |
| `result_id` | 关联的 C3 结果引用；无结果存储时为空字符串。 |

### C5.2 通用结果描述

```json
{
  "result_id": "result_01",
  "source": "analysis_output.json",
  "status": "available | partial | blocked | error",
  "validation": {
    "schema": "passed | failed | not_run",
    "consistency": "passed | failed | not_run",
    "missing_values": 1
  }
}
```

- `status`：`available` 可用；`partial` 缺必交项/部分完成；`blocked` 缺必要输入或权限；`error` 执行失败。进程正常退出不代表完成。
- `validation.schema` / `validation.consistency`：程序检查状态；未执行必须标 `not_run`，不得默认 passed。`validation.missing_values` 为非负整数计数（详情见事实记录）。具体科研数据内部结构由任务决定，框架不强制固定复杂 Schema；纯解释任务可直接回答、不强制文件。

### C5.3 一致性规则

- 数据表、报告、正式回答与主控摘要共享同一份确认后的结构化事实；精确数值、对象、单位、条件必须与来源一致。错配样例（把 C 的值写到 B 上）必须被程序检查拒绝；修复后正确绑定通过；重排行、重复显示名、版本替换不得影响绑定。
- 程序负责可直接验证的检查（数值与结构化结果一致、对象匹配、单位、文件存在、来源归属、表格行列完整、缺失值说明）；模型/人工负责解释合理性与证据边界。非结构化自由文本只校验可定位绑定，其余标待复核。
- 缺少必交项按现有协议判 `partial`/`blocked`；可选信息缺失不自动判失败；失配时阻止受影响版本发布，优先从源重渲染并保留失败记录；主控重新组织后仍须复核关键事实，不能把一次校验通过当作全链路通过。
- 来源冲突指出位置与影响；未解决差异不得写成已验证结论；已有三项有效结果而一项缺失时保留三项，不为表格完整补造数值。

---

## C6｜委派需求来源（C6 v1.0.0）

**生产方**：S06（`dist/rules/agents/principal.md`、`dist/rules/agents/pocket.md`、`roles/templates.py`、`roles/contracts/agent.py`、`execution/dependency.py`、`execution/dispatcher.py`、新增委派范围模块）
**消费方**：S07、S08；P10

### C6.1 字段

```json
{
  "user_request": "string",
  "confirmed_context": {},
  "explicit_requirements": [],
  "necessary_preconditions": [],
  "inferred_requirements": [],
  "optional_extensions": [],
  "required_outputs": [],
  "constraints": []
}
```

| 字段 | 语义（冻结） |
|---|---|
| `user_request` | 保留用户原始问题/原话中决定范围和交付形式的条件（夹具中为合成文本，示例不得硬编码进产品规则）。 |
| `confirmed_context` | 已经核实可用的上下文、对象、输入与事实；不得把推测写进已确认上下文。 |
| `explicit_requirements` | 用户明确提出的要求（如全面核查、独立复核、指定方法、完整数据、正式文件、固定顺序、排除项等）；逐项保留。 |
| `necessary_preconditions` | 保证结果正确/可行所必需、但用户未显式写出的前提条件；**必交项只能追溯到 `explicit_requirements` 或本字段**。 |
| `inferred_requirements` | 为完成当前问题做出的合理推断，可用于指导方法，但**默认不转成完成门槛**。 |
| `optional_extensions` | 可能有帮助的附加内容（额外打分、图谱、研究方向等）；渲染时标为“仅在影响主问题时考虑”，**不得写入必交清单或完成门槛**。 |
| `required_outputs` | 必须交付的输出清单；每项必须可追溯到用户明确要求或不可省略的正确性前提。 |
| `constraints` | 用户指定的边界与限制（范围、格式、排除项、顺序、权限等）。 |

### C6.2 规则

- 空项省略；必须能输出“用户要求 → 委派字段 → 子任务 → 交付检查”的可追溯对应关系；无法追溯的内容不得写成强制要求。
- 主控先判断已有证据是否足够：够用直接回答、不强派发；只缺局部时仅传递对应问题、已知条件与获准引用，避免让专业角色重找已有输入；显著改变对象/范围/费用的歧义只追问必要项并继续独立可做部分。
- 禁止按固定关键词、句子长度或角色名决定任务深度；不因专业角色具备某能力就要求其使用或生成额外文件；不预先规定无必要的工具调用顺序、指标、文件数量或分析对象数量。
- 可选扩展失败不阻塞主问题；明确要求的独立核查、原文、完整数据、固定顺序与排除项不得在摘要中丢失；必需条件不足时不得假完成；不得追加用户未要求的打分、图谱、研究方向或正式状态变更。
- 渲染模板与下游依赖判断必须同步变化，不能只改提示词不改结构。

---

## C7｜执行成本反馈（C7 v1.0.0）

**生产方**：S07（新增执行反馈模块、新增通用编程规则参考文件，建议 `dist/rules/references/programming.md`）
**消费方**：S08；P10

### C7.1 反馈事件字段

```json
{
  "task_id": "task_x",
  "attempt": 1,
  "step_no": 3,
  "tool_calls": 4,
  "context_estimate": 47000,
  "reusable_results": [{"result_id": "result_01", "version": "v1", "scope": "string"}],
  "repeated_read_count": 2,
  "reason": "string",
  "scope": "string",
  "gap": "string",
  "dedupe_key": "string",
  "message_len": 120
}
```

| 字段 | 语义（冻结） |
|---|---|
| `task_id` / `attempt` | 当前任务与尝试标识；重试是新尝试，不继承旧提醒去重状态。 |
| `step_no` | 当前尝试内的步骤编号（单调递增）。 |
| `tool_calls` | 当前尝试截至该反馈节点的累计工具调用次数（客观计数，不是限额）。 |
| `context_estimate` | 当前上下文规模估算（Token 整数；不可观察时为 `null`/`unknown`）；本地估算不得冒充供应商用量。 |
| `reusable_results` | 可复用结果引用列表（`result_id`/`version`/`scope`，引用 C3，不复制正文）；无可靠范围时为空。 |
| `repeated_read_count` | 对同一已获取范围/结果的无新证据重复读取次数。 |
| `reason` | 触发原因码（如 `repeated_read`、`unchanged_rerun`、`display_truncated_reread`、`context_growth`、`cost_growth_no_gap_change`、`delivery_ready`、`repeated_failure_same_condition`）。 |
| `scope` | 反馈覆盖的目标范围/输入版本；无可靠范围时为空。 |
| `gap` | 尚未补足的信息缺口；交付就绪时可为空，提醒必须与缺口对应。 |
| `dedupe_key` | 确定性去重键，至少包含 `task_id`、`attempt`、`reason` 与版本/范围；相同原因未出现新证据不得反复注入。 |
| `message_len` | 注入反馈文本自身的字符数（反馈文本自身也计入上下文）。 |

### C7.2 成本与复用规则

- 复用判断依据：工具调用 ID、输入版本、参数、目标范围、执行状态与已发布结果引用；**不得用命令字符串相似度断言等价**。修改条件、独立复核、主动刷新、用户重做、失败修正分别标记原因（`modified_condition`、`independent_review`、`active_refresh`、`user_redo`、`failure_fix`）。
- 仅在连续操作只覆盖已获取范围、结果因展示裁剪被重复请求、成本明显增长且缺口未变等有选择价值的节点生成**简短可选提示**；新证据出现后清除过期提醒；不得阻断用户明确要求的完整处理、独立验证或全量覆盖，不设固定调用次数/步骤上限，也不使用“剩余步数”式额度提示。
- 成本由请求记录、实际 I/O、授权事件和进程计时提供；执行、排队、审批分别计量，重叠时段不直接相加；供应商数据不可得时标 `unknown`，不从缓存命中量推导价格。
- 通用编程规则只向具备相应能力的角色生效：告知读取受控解释器已验证能力、按需展示、不例行扫描安装目录、不安装软件、不把安装版本当功能验证；用户指定方法/库不可用时明确限制及影响。删除旧固定工具顺序、重复环境提醒、无条件脚本示例。
- 保存每次提醒的触发证据、消息长度和后续选择；离线模拟只能证明机制正确，不能证明模型实际采纳或真实成本下降。

---

## C8｜共享集成钩子协议（C8 v1.0.0）

**使用方**：S01–S07 交付并行集成说明；P10 在 Wave 2 按此接线；S08 核对接线完整性。

### C8.1 并行集成说明（每个并行包回执必须附）

每个并行包必须交付一份结构化“并行集成说明”，至少包含以下字段（JSON 形状见 `tests/fixtures/rt5_parallel/rt5_contract_stubs.py::IntegrationNote`）：

| 字段 | 内容 |
|---|---|
| `owned_modules` | 自有模块/文件清单（与所有权矩阵一致）。 |
| `public_interfaces` | 公开函数/类型/入参/出参及契约版本。 |
| `contract_version` | 使用的契约版本（`rt5-parallel-contracts/1.0.0`）。 |
| `shared_entry_hooks` | 期望接入的共享入口与位置（文件路径、锚点符号/行号、期望行为）；不直接改共享入口时写清所需适配器。 |
| `adapters` | 需要的适配器/转换层（入参出参映射、调用时机）。 |
| `contract_test_file` | 本包独立契约测试文件（`tests/test_rt5_sXX_parallel.py`）。 |
| `independent_test_command` | 可单独运行的测试命令与预期退出码。 |
| `uncovered_e2e_scenarios` | 未覆盖的端到端场景（留给 P10/S08）。 |
| `known_conflict_risks` | 与其他包/共享入口的已知冲突风险。 |
| `fixtures_used` | 消费的 P00 夹具路径与版本。 |

### C8.2 共享入口与接线约束

共享入口至少包括：`execution/loop.py`、`execution/spawn.py`、`roles/prompt.py`、`execution/turn_record.py`、`execution/runtime_metrics.py`、`execution/dispatcher.py`，以及实际调用链上的 `vsagent/screens/permission.py`、`vsagent/core/agent/permission.py` 等未列入任一 Wave 1 包所有权的文件。**Wave 1 只能修改所有权表指定的文件；共享入口由 P10 在 Wave 2 统一接线。** 若某包发现必须修改禁止列表中的文件，先在自己的新模块实现，并在集成说明中提交接入需求。

- P10 接线顺序按依赖：S01 输入/运行状态 → S02 环境能力 → S03 结果引用/投影 → S04 上下文生命周期 → S05 数据一致性 → S06 委派范围 → S07 成本反馈；每接一步验证对应包独立测试仍通过。
- 真实入口上只能存在**一条有效路径**：一份动态环境块、一次合法投影、一个有效上下文视图、一份准入/授权判定、一套委派来源字段、一套成本计量；出现双写/重复提示/互相覆盖即按契约合并并删除旧路径。
- P10 只做接口适配、共享入口接线、冲突收敛与集成验证，不重写并行包自有模块内部逻辑；发现接口不满足契约时记录不一致并做最小适配，不借集成扩大功能范围；不得改变权限边界或把测试替身接入生产默认值。
- 测试零收集不计通过；关键回归不得以跳过代替通过；删除被替代的旧分支、旧字段别名、兼容回退与专属测试需列明删除前后引用。

---

## 4. 文件所有权矩阵（Wave 1 及周边）

| 包 | 独占拥有（可直接修改/新增） | 只读消费 | 禁止直接修改 |
|---|---|---|---|
| **P00** | `docs/autonomy/RT5-PARALLEL-CONTRACTS.md`、`tests/fixtures/rt5_parallel/**`（含契约桩）、`.probe/rt5-p00/**` | 只读基线采集 | 任何现役产品行为与 S01–S07 文件 |
| **S01** | `execution/workspace.py`、`execution/scientific_runtime.py`、`execution/task_grant.py`、新增输入契约模块（名称在回执登记）、`tests/test_rt5_s01_parallel.py` | P00 契约与夹具、C1 | `loop.py`、`spawn.py`、`roles/prompt.py`、`turn_record.py`、`runtime_metrics.py` |
| **S02** | `execution/spawn.py`（仅环境说明/首条消息文案与能力注入区）、新增环境上下文模块、相关环境规则文本（不得改 S06 拥有的 `dist/rules/agents/pocket.md`）、`tests/test_rt5_s02_parallel.py` | C1、C2、S01 公开接口、P00 夹具 | `scientific_runtime.py`、`workspace.py`、`task_grant.py`、`roles/prompt.py` |
| **S03** | `roles/prompt.py`（输出限制、投影与恢复提示区）、`execution/read_cache.py`、新增结果存储/统一投影模块、`tests/test_rt5_s03_parallel.py` | C1、C2、C3、C8、P00 夹具 | `spawn.py`、`loop.py`、`turn_record.py`、`runtime_metrics.py` |
| **S04** | `planning/context.py`、`execution/turn_record.py`、`execution/runtime_metrics.py`、新增上下文生命周期模块、`tests/test_rt5_s04_parallel.py` | C2、C3、C4、C8、P00 夹具 | `loop.py`、`roles/prompt.py`、`spawn.py` |
| **S05** | `execution/reports.py`、`execution/report.py`、新增事实绑定/一致性校验模块、`tests/test_rt5_s05_parallel.py` | C1、C3、C4、C5、P00 夹具 | `spawn.py`、`dispatcher.py`、`roles/contracts/agent.py`、`turn_record.py` |
| **S06** | `dist/rules/agents/principal.md`、`dist/rules/agents/pocket.md`、`roles/templates.py`、`roles/contracts/agent.py`、`execution/dependency.py`、`execution/dispatcher.py`、新增委派范围模块、`tests/test_rt5_s06_parallel.py` | C5、C6、C8、P00 夹具 | `spawn.py`、`loop.py`、`roles/prompt.py` |
| **S07** | 新增执行反馈模块、新增通用编程规则参考文件（建议 `dist/rules/references/programming.md`）、`tests/test_rt5_s07_parallel.py` 及所需夹具引用 | C1–C7、P00 夹具 | `roles/prompt.py`、`turn_record.py`、`runtime_metrics.py`、`scientific_runtime.py`、`pocket.md`（建议写入回执，由 P10 按所有权合并） |
| **P10** | Wave 1 完成后的共享入口接线、集成适配模块、集成测试、冲突收敛与 `.probe/rt5-p10/**` | 全部契约、全部并行包公开接口与回执 | 不重写任何并行包自有模块内部逻辑；不改权限边界；不改 P00 已冻结字段语义 |
| **S08** | 独立验收测试与证据、`.probe/rt5-s08/**` | 全部契约、P00/P10 与并行包回执、最终候选版本 | 不修改产品功能代码 |

> 未在任何行中列出的共享文件（含 `vsagent/screens/permission.py` 等）Wave 1 不得直接修改；其接线由 P10 负责，或由相关包在集成说明中列出适配需求。

## 5. 合成夹具登记（`rt5-parallel-fixtures/1.0.0`）

位置：`tests/fixtures/rt5_parallel/`（项目约定位置；未覆盖既有 `tests/fixtures/` 文件）。

| 组 | 路径 | 覆盖 | 主要消费者 |
|---|---|---|---|
| 1 混合输入 | `01_mixed_input/` | 普通文件、普通目录、报告目录（入口/附表）、未授权同级文件与目录内未列成员、单文件对照、C1 形状 `input_declaration.json` | S01、S02、S05、S08 |
| 2 输出边界 | `02_output_boundary/` | JSON/CSV/表格/错误日志/普通文本 × 3,999、4,000、4,001 与 12,000 字符超预算；`boundary_manifest.json` 记录字符/字节/sha256/尾标记 | S03、S04、S05、S08 |
| 3 A/B/C/D 错配 | `03_abcd_mismatch/` | A=null、B=5.56、C=3.35、D=3.13；重排行、重复显示名、版本替换、长表尾行 `TAIL_CONFLICT_ROW`、错误/正确报告 | S05、S06、S08 |
| 4 五轮回放 | `04_five_round_replay/` | 五轮原文（仅离线回放）、A 缺失、B/C 不同、D=0、v1→v2 仅修改 B（5.56→5.90）、长表尾行冲突 | S08、P10、S05 |
| 5 权限替身 | `05_permission_stubs/` | `permission.ask`/`permission.displayed`/选择 once·task·deny/grant 命中与撤销事件脚本、期望轨迹与替身 | S01、S08 |
| 6 环境故障 | `06_environment_faults/` | 后端不可用、只读破坏、目录成员变更、过期引用、无权读取、必交文件不存在 | S01、S02、S03、S05、S08 |
| 7 角色×模式 | `07_role_modes/` | 主会话、任务子角色、维护模式、无工具角色 × 中文/英文规则与快照 | S02、S06、S08 |
| 契约桩 | `rt5_contract_stubs.py` | C1–C8 TypedDict/Protocol/空实现（只读共享输入） | S01–S07、P10、S08 |

- 文件数：67（不含 `MANIFEST.json` 自身）；总字节：196113；`MANIFEST.json` sha256：`07500b0f2f90dd494e3ed716f87b6858112c3a8a7cb2a732635f8d2cd931d4ff`。
- 字符口径：`02_output_boundary` 的 `chars` 指 Unicode 码点数（Python `len(str)`）；文件为 ASCII，UTF-8 字节数相同。
- 说明文档：`tests/fixtures/rt5_parallel/README.md`；机器清单：`tests/fixtures/rt5_parallel/MANIFEST.json`。
- 夹具为合成数据，不含真实用户会话、真实结构文件或密钥；并行期间只读共享，不得修改。变更须登记原因、影响阶段与版本号。

## 6. 基线与证据路径

- 主基线：`.probe/rt5-p00/baseline.md`（`rt5-p00-baseline/1.0.0`）
- 基线测试日志：`.probe/rt5-p00/baseline_test_pocket_workspace_inputs.log`（退出码 0，通过 137 项）、
  `.probe/rt5-p00/baseline_test_rt5_runtime.log`（退出码 0，通过 132 项）、
  `.probe/rt5-p00/baseline_check_all.log`（退出码 1，既有 `test_pk3_runtime` 失败，详见基线与回执）、
  `.probe/rt5-p00/baseline_test_pk3_runtime.log`（独立复跑同样退出码 1）。
- 回执：`.probe/rt5-p00/receipt.md`（逐项验收、命令/退出码、未决问题与人工确认停止点）。
- 历史观察基线（ses_0089）只作为 S08 对照参考，不冒充本版本实测结果。

## 7. 已知限制与未决事项（交接 P10/S08）

1. 基线采集期间并发会话在共享仓库提交/改写了 git 元数据（工作树内容树与文件哈希已记录在基线；P00 未提交/推送）。后续阶段以基线记录的内容树/文件哈希对照，避免依赖易变 HEAD 符号。
2. `tools/check_all.py` 在既有 `tests/test_pk3_runtime.py::_run` 第 228 行断言“无输出查询不冒充产物”失败（退出码 1）；独立复跑可复现，P00 不修改产品逻辑，保留为基线已知失败；后续判据因脚本遇错即停未执行（NOT RUN）。
3. 真实供应商模型标识/采样参数在仓库内不可观察（仅测试连接配置 `fake-model`）；基线标 `unknown`，待 S08 在授权对照中补齐。
4. `vsagent/screens/permission.py`、`vsagent/core/agent/permission.py` 等共享文件未列入任一 Wave 1 包所有权，若需改动由 P10 统一接线。
5. 各并行包“新增模块”的具体文件名/公开接口由各包在集成说明中登记；P10 接线时需核对与本契约字段语义一致，不得形成第二套输入/环境/投影/上下文/一致性/委派/成本实现。

## 8. 变更记录

| 版本 | 日期 | 变更内容 | 原因 | 影响阶段 |
|---|---|---|---|---|
| `rt5-parallel-contracts/1.0.0` | 2026-12-24 | 初版冻结 C1–C8 字段与语义、所有权矩阵、C8 集成说明协议、夹具 v1.0.0 登记与基线路径 | RT5-P00 Wave 0 前置契约 | S01–S07、P10、S08 |
