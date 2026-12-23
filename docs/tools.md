# 工具清单

> 生成物，不要手改。改完工具或角色配置之后跑 `python tools/gen_tools_doc.py`；`tools/check_tools_doc.py` 会逐字节比对。

本文列出 VSAgent 当前装配的全部工具，按「常驻」与「领域」两层分开写。每一条给出用途、参数与关键限制。

数据来源是 `vsagent/core/agent/coretools.py` 的 `build_core_tools()` 与 `vsagent/core/agent/domain/all_tools.py` 的 `domain_tools()`，共 **80 个**：常驻 22 个，领域 58 个（31 个模块）。模型实际能看见哪些，由 `roles/agents.toml` 里的角色名单决定。

---

## 0. 怎么读这份清单

**清单由角色决定。** 每个角色能看见哪些工具，写在 `vsagent/core/agent/roles/agents.toml` 里：每个角色一条名单，会话开始时就定下来，中途不能自己装卸。常驻工具按三档装配（`orchestrator` / `worker` / `full`），领域工具逐条列出。改名单只改这个文件，不用动代码。

**按问题选择角色。** 根会话拿到 `orchestrator` 档的常驻工具，可以直接回答、查阅或整理资料；需要领域计算时，用 `dispatch_campaign` 委派给获准的专业角色，避免让根会话直接调用未授权的领域工具。

**参数表的读法。** 「必填」指请求里必须带这个键，缺了工具直接报错；「选填」指可以不带，不带时按说明里的默认值处理。类型取自工具声明的 JSON Schema，`array` 表示字符串数组。

**引用一律用编号。** 登记表里的产物用 `receptor#1`、`ligandset#3`、`artifact#4` 这样的编号引用。领域工具里只有 `load_structure`（source=file）、`import_ligandset`、`corpus`（action=import）、`record_assay` 收本机路径，因为这几样的来源在磁盘上，模型编不出来。其余领域工具收路径一律视为错误用法。

**写盘类工具有预演。** `prepare_receptor`、`prepare_ligands`、`fit_affinity`、`switch_receptor` 默认只报告会发生什么，带 `confirm=true` 才真正执行；`dispatch_campaign` 不接受 `confirm` 或 `preview`，按 `agent`、`task` 与可选的 `inputs`、`requested_outputs` 提交。第一次调用不带 `confirm`，看过影响范围再决定。

**需要本机依赖的工具。** 化学相关的工具（准备受体、准备配体、相似度、形状、对接、类药性、构效关系、药效团）需要 RDKit、Meeko、Vina 等依赖；亲和力那两件需要独立的 DTA 环境；`pose(action=contacts)` 的相互作用指纹需要 PLIP。缺依赖时工具返回安装指引，不抛异常。

---

## 1. 常驻工具（22 个）

常驻工具的顺序就是请求体里的顺序。子会话看不到 `dispatch_campaign`。

### 1.1 文件与命令

#### bash

当没有专用工具可用时（要查环境、跑项目自带脚本），执行一条 shell 命令，返回合并后的标准输出与标准错误。读文件、搜文本、改文件不要用它——`read` / `grep` / `write` / `patch` 会留下可核查的记录。每调用一次都是一个全新的解释器，换目录要写在同一句里（`cd 目录 && 命令`）；默认 600 秒超时，超时会杀掉整棵进程树。命令会改动磁盘，执行前先确认；非零退出码不算异常，按输出判断。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `command` | string | 是 | 要执行的命令。换目录写 `cd 目录 && 命令`，不要拆成两次调用；只读命令也走这里。示例：`ls -la runs \| head` |

#### read

当你要看一个文件的内容时用它。要看已经移出上下文的会话某一步，用 `read_turn`；要读本地语料原文用 `corpus action=read`；要读论文正文用 `literature action=read`。读取时每行带文件里的绝对行号，默认最多 2000 行；用 offset 与 limit 读其中一段。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | string | 是 | 文件路径，相对路径按工作目录 |
| `offset` | integer | 否 | 起始行号，从 1 数起；默认 1 |
| `limit` | integer | 否 | 最多行数，默认 2000 |
| `refresh` | boolean | 否 | 用户明确要求刷新时重新读文件，默认 false |

#### write

新建文件、或整份重写一个文件时用它：原有的内容会被整份替换掉，覆盖之后不可撤销。父目录不存在时会自动建出来。只改其中一处时用 `patch` 更安全。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | string | 是 | 文件路径，相对路径按工作目录 |
| `content` | string | 是 | 写入的完整内容 |

#### patch

改文件里的一处时用它，不要整份重写（那是 `write`，覆盖后不可撤销）。old 必须在文件里唯一出现，出现零次或多次都会失败；失败时把 old 写长一些，带上前后几行把位置定下来。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | string | 是 | 文件路径，相对路径按工作目录 |
| `old` | string | 是 | 被替换的文字，须在文件里唯一出现 |
| `new` | string | 是 | 替换文字；空串表示删除 |

#### grep

当你要在一段代码或文本里找某个标识符或模式时用它；要看命中处的上下文，再用 `read` 按行号读。按正则表达式搜索文件内容，输出命中的文件、行号与那一行。path 可以是目录也可以是单个文件；glob 用来限定文件名，不给出时只搜代码与常见文本后缀。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `pattern` | string | 是 | 正则表达式 |
| `path` | string | 否 | 搜索目录或文件，默认工作目录 |
| `glob` | string | 否 | 文件名通配，如 *.py |
| `ignore_case` | boolean | 否 | 不分大小写，默认否 |
| `offset` | integer | 否 | 从第几条命中开始，默认 0；翻页用上一次的 next_offset |

### 1.2 记忆、任务与假设

#### remember

把一条项目事实写进项目记忆，跨会话保留。只记打分与筛选之前就存在的东西：受体、结合位点、配体库、参考活性物。**引用一律写文件路径**（相对路径按工作目录解释），不要写 handle——handle 只在本次会话有效，换个会话就指向别的东西。kind=preference 只记用户明确说过的长期做法，没有明确表态时用 fact；kind=experience 记带条件与结果的教训。只在用户明确要求、或一条事实确实值得跨会话复用时才调用。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | string | 是 | 一行事实：是什么、在哪个文件 |
| `kind` | string | 否 | 可选值：`fact` / `preference` / `experience`。默认 fact；preference 需用户明确表态 |
| `nature` | string | 否 | 可选值：`fact` / `observation` / `inference` / `prediction`。性质：事实、观察、推断、预测；默认事实 |
| `refs` | array[string] | 否 | 引用的文件路径，可多个 |
| `ttl_days` | number | 否 | 多少天后过期；省略长期有效 |
| `conflicts` | array[string] | 否 | 矛盾的记忆编号；只标确实不符，数值更新写新条用 supersedes |
| `source_type` | string | 否 | 可选值：`user` / `experiment` / `literature` / `database` / `corpus`。来源类别，默认 user；文献、数据库、语料与实验须带 refs；不记原始查询结果 |

#### recall

按关键词检索项目记忆，返回之前记住的项目事实。只有当前任务确实依赖某条已记住的事实、而关键细节缺失时才查；记忆是跨会话的，上一轮做过的事情这里可能已经有记录。留空 query 则返回全部记忆。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | string | 否 | 关键词；留空返回全部 |
| `kind` | string | 否 | 可选值：`fact` / `preference` / `experience`。只看 fact / preference / experience；省略返回三类 |

#### task

当用户提出新要求、完成一步、或遇到阻塞时，更新本会话的任务状态。记四类：目标、用户提出的约束、已完成、待办、阻塞。这段状态每一步都会完整发给模型，不会因为对话变长被丢掉，所以**用户提的要求一律记进 `constraints` 参数**，别指望聊天记录还记得住。只填这次真正要改的字段，没填的字段不动。`constraints` 是累加的：这次没写出来的旧约束不会被删掉。这里记的是本会话自己的要求。委派时在 `dispatch_campaign` 的 `task` 中说明当前问题与用户限制，不要把整份清单原样抄过去；需要传引用时使用 `inputs`。done / todo / blockers 是整段替换：要改就把这一类完整重写一遍，传空数组表示这一类清空。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `goal` | string | 否 | 本会话目标，一句话；覆盖旧目标 |
| `constraints` | array[string] | 否 | 用户新要求，逐条追加；旧约束保留 |
| `done` | array[string] | 否 | 已完成步骤，整段替换 |
| `todo` | array[string] | 否 | 待办步骤，整段替换 |
| `blockers` | array[string] | 否 | 当前阻塞，整段替换 |

#### finish_task

结束本次委派任务前，登记完成程度与缺口。主控按这份声明判断能否交付，不再从正文措辞里猜。

status：completed（用户要求全部满足）、partial（有可用结果但仍有缺口）、blocked（缺少必要输入或前置条件，无法继续）、failed（执行失败且没有可用结果）。

completed：已满足的要求或已交付物，逐条写；gaps：仍未满足的要求，逐条写；blocked 时用 blocked_reason 写缺少的必要条件及影响；next_action 写解除阻塞后先做什么。声明 completed 时不要留 gaps；声明 blocked 时必须写 blocked_reason。

只登记事实，不要用程序退出或文件生成代替完成判断。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `status` | string | 是 | 可选值：`completed` / `partial` / `blocked` / `failed`。本次任务的完成程度 |
| `summary` | string | 否 | 可交付概要：一两句话说清交出了什么；摘要超长时主控优先用它 |
| `completed` | array[string] | 否 | 已满足的要求或已交付物，逐条写 |
| `gaps` | array[string] | 否 | 仍未满足的用户要求，逐条写 |
| `blocked_reason` | string | 否 | status=blocked 时必填：缺少的必要条件及影响 |
| `next_action` | string | 否 | 下一步先做什么；没有时留空 |

#### hypothesis

**产出单位是假设，不是排名。** 一条假设要能判真假：主张、机制、证据、检验、预期与否证条件。

一个完整结合模式对应一条机制假设，局部相互作用作为模式特征写入报告；新构象先评价已有假设，整体模式或预期变化才用 propose 加 revision_of 新建。

`test` 与 `expected` 是硬门槛；`expected` 要有数、阈值或对照，没有实验阈值时写相对对照（例如「较母体下降 ≥10 倍」），不编造阈值。

`kind` 按问题选：`strategy` 是这一轮怎么筛，`mechanism` 是这批分子为什么活；只解释结合模式不必建假设。

机制假设要带 `evidence_refs`，创建后不能改，后来结果用 add_evidence 挂上；`update` 只改 claim、mechanism、evidence。

两条假设预期不同时写 `rivals` 与 `discriminator`；同一批竞争假设用 `action=group` 一次提出。

`close` 必须写 result；supported / refuted 要引用已登记的 experimental 或 user_data 证据对象或 assay 产物。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`propose` / `group` / `update` / `close` / `list`。propose 新建；group 批量 2–4 条；update 改内容；close 结案；list 查看 |
| `id` | string | 否 | 假设编号 hyp#N；update/close 必填 |
| `kind` | string | 否 | 可选值：`strategy` / `mechanism`。strategy 筛库 / mechanism 机理 |
| `mode` | string | 否 | 可选值：`expand` / `narrow`。strategy 必填：expand 新骨架 / narrow 组内优化 |
| `claim` | string | 否 | 一句话主张，可判真假 |
| `mechanism` | string | 否 | 成立机制 |
| `evidence` | string | 否 | 支持依据；引用放 evidence_refs |
| `evidence_refs` | array[string] | 否 | 已登记证据 handle 或 target:/pocket:/ligand:/evidence: 对象；mechanism 至少 1 项，创建后不可改 |
| `revision_of` | string | 否 | 修订已有假设时填 hyp#N；有实质变化才新建，仅改措辞用 update |
| `test` | string | 否 | 检验动作与观测量 |
| `expected` | string | 否 | 含数值、阈值或对照；无实验阈值写相对对照 |
| `rivals` | array[string] | 否 | 预期不同的竞争假设编号；填了须写 discriminator |
| `discriminator` | string | 否 | 与对手的区分结果；有 rivals 时必填 |
| `items` | array[object] | 否 | group 的 2–4 条假设；组内用 key 互指 |
| `status` | string | 否 | 可选值：`supported` / `refuted` / `inconclusive`。close 结论 |
| `result` | string | 否 | close 依据：证据对象 ID 或 assay 产物 handle；supported/refuted 必须引用，不能纯文本 |

### 1.3 会话历史

#### read_turn

按步号取回会话里某一步的原文（那一步的助手正文与工具输出）。工具输出被归档成一行占位、或整步已经移出上下文时，用占位行与省略清单里的 step 序号读回。默认不含思考过程，要当时的推演传 reasoning=true。offset / limit 按行分页，默认 200 行；每次最多返回 4000 token。要看文件当前内容用 `read`，按主题找历史用 `recall_event`。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `step` | integer | 是 | 步号，省略清单 step N 的 N |
| `offset` | integer | 否 | 起始行，默认 0 |
| `limit` | integer | 否 | 最多行数，默认 200，上限 400 |
| `reasoning` | boolean | 否 | 带思考过程，默认 false |
| `refresh` | boolean | 否 | 用户明确要求刷新时重新取数，默认 false |

#### search_history

按关键词检索已封存的历史主题，返回主题编号、结论、产物与原文位置。先看当前对话与任务状态；只有关键细节确实缺失、判断不出所指时用它；默认只查本会话；scope=all 查这台机器上的全部会话（不含子 agent），命中行带会话编号，原文用 recall_event session_id=… event=… 取回。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | string | 是 | 关键词，如结合位点、4HJO |
| `scope` | string | 否 | 可选值：`current` / `all`。current 仅本会话（默认）；all 全部会话 |
| `limit` | integer | 否 | 主题数，默认 8，上限 20 |

#### close_topic

一个主题做完、要转去做另一件不相干的事时调一次。本轮已经给用户写过正文时，这一步结束时封存，原文不再随请求发出，只留结构化输出与流水；本轮还没有正文时只记账，封存留到轮末。答复前调用只记账，不要靠它交付。同一目标只收一次；步数多不代表必须收。

它自己不算一步。要看细节用 recall_event；原文取不回来，依据写进结论。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `title` | string | 是 | ≤40 字，写做成什么，不写调用工具 |
| `conclusion` | string | 否 | 结论：产出、关键数字、放弃项；无产出如实写 |
| `limits` | string | 否 | 边界、限制与放弃方法；可空 |
| `open_issues` | array[string] | 否 | 未解决事项或失败工具；可空 |
| `handoff` | string | 否 | ≤200 字；后续依赖的产物、数字或限制，无则「无」 |
| `session_title` | string | 否 | ≤20 字；会话名，仅首次传 |

#### recall_event

不带参数时列出全部主题；带 event 编号时给出该主题的流水、结论与原文。带 step 时只给那一步的原文（工具输出正文）。封存之后只有摘要留在上下文里，要核对参数或原始输出时用它。默认读当前会话；session_id 指向别的会话，跨会话检索的命中行里带着它。默认不含思考过程，要当时的推演传 reasoning=true。原文按 offset / limit 分页，默认 120 行，每次最多 4000 token。query 按 handle、路径或关键词检索主题；不知道编号时先用它。用户明确要求刷新时传 refresh=true，重新从会话取数。文件内容用 `read`。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event` | string | 否 | 主题编号，如 evt_0003 |
| `query` | string | 否 | 按 handle、路径或关键词搜主题 |
| `session_id` | string | 否 | 其他会话编号，如 ses_0019；省略读本会话 |
| `step` | integer | 否 | 只看该步原文；步号见流水行首 |
| `offset` | integer | 否 | 起始行，默认 0 |
| `limit` | integer | 否 | 最多行数，默认 120 |
| `reasoning` | boolean | 否 | 带当时思考过程，默认 false |
| `refresh` | boolean | 否 | 用户明确要求刷新时重新取数，默认 false |

### 1.4 开工盘点

#### survey_structures

把一个靶点的**全部实验结构**铺开：命中多少套、每一套里有什么，按配体分组，每组给套数、最佳分辨率与代表条目。**这是全景，不是挑几套。**

用户没有指定具体结构（只说了靶点名、或「看看这个靶点」）时先调它；用户已经点名某个编号时不必调。

一套结构可能出现在多组：小分子配体按 `chem_comp` 代号分组，结晶添加剂、离子、糖与不属于本靶点的聚合物链各自单列，组内计数之和会大于结构总数。

不下载坐标、不算口袋、不核对序列、不判哪个配体算「真配体」。产物是一份 `kind=survey` 的 artifact，全表在页面里（用 `open_viewer` 取地址）。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `accession` | string | 是 | 靶点的 UniProt 编号，例如 Q15858 |
| `method` | string | 否 | 只看某种实验方法，例如 ELECTRON MICROSCOPY、X-RAY DIFFRACTION；不给就全部 |
| `ligand_class` | string | 否 | 可选值：`any` / `small_molecule` / `other_polymer` / `apo`。只看某一类结构：any 全部（默认）；small_molecule 含小分子配体（已排除离子、缓冲液、糖）；other_polymer 含不属于本靶点的聚合物链；apo 两者都没有 |
| `limit` | integer | 否 | 最多取回多少套的明细，默认 400，上限 1000 |

### 1.5 呈现与交付

#### write_run

把一个受体（可选的对接产物）写成**运行目录**（`meta.json` / `receptor.pdb` / `ligands/`），登记成 artifact，网页端据此渲染结构页；两个 view 都会先做预处理。

口袋来源三选一：给了 `pockets` 直接用那份口袋集（`detect_pockets` 的产物）；给了 `candidates` 就走先验（核对编号与链序列，按 CA 叠合后用共晶配体圈口袋，`source=ligand`）；都没给就搜该蛋白的带配体复合物。三路都拿不到就写空口袋并说明原因。

`uniprot` 是蛋白编号（如 P00519），**不是** PDB 编号；只给 `pdb_id` 会让主来源只剩手上这一份结构。center / score / min_distance 一律现算，不要自己编。

返回运行目录的 artifact handle 与结构页地址，附本次处理摘要；失败时说明卡在哪一步，旧 meta.json 不会被改动。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `receptor` | string | 是 | 受体条目，例如 receptor#1 |
| `ligands` | string | 否 | 配体集条目，例如 ligandset#2；给了 docking 就别传 |
| `docking` | string | 否 | 对接产物 handle，例如 artifact#4；会写入最佳位姿与分数 |
| `run_id` | string | 否 | 运行目录名（字母数字与 . _ -），留空按 pdb_id 生成 |
| `uniprot` | string | 否 | 蛋白的 UniProt 编号（如 P00519），主来源据此搜全部复合物 |
| `pdb_id` | string | 否 | PDB 条目号（如 1IEP），用于命名运行目录与标参考配体；缺省时沿受体血缘找 |
| `name` | string | 否 | 运行显示名 |
| `candidates` | string | 否 | 先验清单：PDB 编号，逗号或空格分隔（如 "1M17,2ITY,4HJO"）。给了它就不再按 UniProt 检索复合物 |
| `pockets` | string | 否 | 口袋集 handle（detect_pockets 的产物）。给了就直接用它，不再自己算口袋——多路叠合的结果原样上网页 |
| `affinity` | string | 否 | 亲和力产物 handle（kind=affinity，score_affinity 的产物）。与 docking 一起给；按分子 id 把 pK 写进 molecules[].affinity_pk |
| `comparison` | string | 否 | 可选：pose_comparison 产物 handle，把叠合信息写入 provenance.overlay |
| `interactions` | string | 否 | 可选值：`none` / `top` / `all`。接触与作用：top（默认）所有位姿算几何接触与几何氢键、前 8 个再算 PLIP；all 给全部位姿加 PLIP；none 不算 |
| `view` | string | 否 | 可选值：`pockets` / `structure`。pockets（默认）算口袋；structure 只展示结构，不联网 |

#### open_viewer

给一个已写出的产物返回它在**本地网页**上的地址。运行目录形如 `http://127.0.0.1:<port>/#/structure/<run_id>`；`survey_structures` 写的结构全景形如 `#/survey/<survey_id>`。

消息里出现具体的结构、口袋、位姿或相互作用时，必须用这个工具取地址；不要自己拼接。默认只返回地址，需要打开浏览器时传 open_browser=true。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `run` | string | 否 | 产物条目引用，如 artifact#3；留空指向首页 |
| `open_browser` | boolean | 否 | 用系统浏览器打开，默认否 |
| `pocket` | string | 否 | 口袋编号，如 P2 |
| `molecule` | string | 否 | 分子 id，如 mol-7 |
| `view` | string | 否 | 可选值：`local` / `whole`。pocket 取景：local（默认）或 whole |

#### record_view_page

这个结构页面要作为交付物留下句柄吗？

**输入：** run 填运行、结构全景或 pose_comparison 产物；后两者之外可给 pocket 与 molecule（最多一个），view 取 local 或 whole。

**输出：** kind=view 的 artifact，里面记页面路由、地址与查看条件；pose_comparison 生成参考与候选叠合页（含关键相互作用与药效匹配线），报告引用它的句柄。

**边界：** 只登记页面，不改运行目录与结构数据；服务没启动时地址留空，路由仍可查。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `run` | string | 是 | 运行目录或结构全景的 artifact 句柄（artifact#3） |
| `pocket` | string | 否 | 口袋编号，例如 P2；与 molecule 最多给一个 |
| `molecule` | string | 否 | 分子 id，例如 mol-7；与 pocket 最多给一个 |
| `view` | string | 否 | 可选值：`local` / `whole`。口袋取景，默认 local（局部）；whole 是整份结构 |

### 1.6 派发与假设采纳

#### dispatch_campaign

将一个明确的问题委派给获准的专业助手。选定助手并说明任务、用户限制和需要解决的问题，按需附上可用输入与期望产物。根据实际返回的状态、证据和局限判断下一步。恢复工作前先查看已有进展，避免重复执行。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `agent` | string | 是 | 可选值：`research` / `pocket` / `prepare` / `docking` / `affinity` / `analysis` / `mechanism` / `visualization`。专业角色名 |
| `task` | string | 是 | 非空自然语言工作说明 |
| `inputs` | object | 否 | 输入引用：用途→已登记句柄或事实 |
| `requested_outputs` | array[string] | 否 | 交付要求；已登记句柄按必须返回的产物核对，其他文字作为期望说明；留空为纯文字咨询 |

#### record_screening_plan

这一轮定了什么筛选策略？把 plan 登记成产物，让后续候选与报告能追溯到当时的策略版本。

**输入：** plan（策略、配体来源与候选目的），可选 task_id/revision。

**输出：** 一版 screening_plan artifact。

**边界：** 只记录，不修改任务状态；plan 为空时失败。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `plan` | object | 是 |  |
| `task_id` | string | 否 |  |
| `revision` | integer | 否 |  |

#### adopt_hypothesis

报告里的提案，要正式采纳哪几条？

**输入：** report 是报告 handle，proposals 是提案 ID 数组。

**输出：** 新建 hyp#N 与来源。

**边界：** 只导入选中提案；研究报告须核对原文、版本与授权，重复、未知或失效证据整批不写。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `report` | string | 是 | 报告 handle |
| `proposals` | array[string] | 是 | 提案 ID |

#### record_research_decision

研究方向为什么调整或停下？登记 iteration、被放弃的选项、瓶颈与下一步，后续轮次能看出路线为什么变。terminate 还要 stop_reason。产物不改假设状态；终止分支不等于否证假设；同一内容不重复写盘。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `question` | string | 是 |  |
| `iteration` | string | 是 | deepen / expand / revise / branch / terminate |
| `options` | array[object] | 是 |  |
| `selected_action` | string | 是 |  |
| `bottleneck` | string | 是 | none / knowledge / data / method / compute / decision |
| `rationale` | string | 是 |  |
| `next_step` | string | 是 |  |
| `stop_reason` | string | 否 | terminate 时 answered / blocked / low_value |
| `revisit_if` | string | 否 |  |
| `evidence_refs` | array[string] | 否 |  |
| `hypothesis_refs` | array[string] | 否 |  |
| `relations` | array[object] | 否 |  |
| `previous` | string | 否 |  |
| `supersedes` | string | 否 |  |

---

## 2. 领域工具（31 个模块，58 个）

领域工具按模块列，模块顺序与装配顺序一致。

### 2.1 `listing` 浏览登记表（2 个）

#### registry

登记表里有哪些产物，某个编号指的是哪一份？

**输入：** handles 编号清单，留空列清单；kind、meta 过滤。

**输出：** 每行开头是可用 handle；detail 读明细，分页给 total、next_cursor。

**边界：** 传参用 handle；明细一次一个。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `handles` | array[string] | 否 | 要展开的编号，如 receptor#1；留空列清单 |
| `detail` | string | 否 | 可选值：`summary` / `members` / `rows` / `detail`。detail 逐个（默认）/ summary 计数 / members 配体 / rows 对接 |
| `status` | string | 否 | 按状态过滤：ok/degraded/failed/skipped/unverified/no_pdb |
| `limit` | integer | 否 | members/rows 每页条数，默认 20，上限 200 |
| `cursor` | string | 否 | 上一页的 next_cursor |
| `kind` | string | 否 | 可选值：`receptor` / `ligandset` / `artifact`。只列一类；留空全部 |
| `meta` | object | 否 | 按 meta 键值过滤 |
| `include_archived` | boolean | 否 | 含搁置的旧条目 |
| `include_inactive` | boolean | 否 | 含失效、被替代、待重验条目 |
| `include_lineage` | boolean | 否 | 展开时回溯完整血缘，默认 true |

#### switch_receptor

这个会话现在用的是哪一份受体，换一份会作废哪些结果？

**输入：** receptor 填受体 handle；confirm 默认 false，只预演影响范围。

**输出：** 预演列出会移出默认视图的条目；confirm=true 才真正切换，文件保留在磁盘上。

**边界：** 只改默认作用对象，不删除任何产物；旧产物用 registry(include_archived=true) 仍可查到。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `receptor` | string | 是 | 目标受体 handle，如受体 receptor#2；勿传路径 |
| `confirm` | boolean | 否 | true 才执行；默认仅预演 |

### 2.2 `artifacts` 产物生命周期（4 个）

#### invalidate_artifact

一个对象被证伪或不再适用时，怎么让它和下游一起退出可用状态？

**输入：** handle 填要失效的对象，reason 写明原因；cascade 默认 true，连同下游一起失效。

**输出：** 失效了哪些条目；文件与血缘保留，供事后追溯。

**边界：** 不删除任何文件。只是替代关系用 supersede_artifact，不要用这一件。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `handle` | string | 是 | 要失效的 handle，例如 artifact#5 |
| `reason` | string | 是 | 为什么失效；下游条目会带上这句原因 |
| `cascade` | boolean | 否 | 是否连同血缘下游一起失效，默认 true |

#### supersede_artifact

同一个科研对象重新算了一版、旧版还留着时，怎么建立替代关系？

**输入：** old 是旧 handle，new 是新 handle；reason 说明为什么替代。

**输出：** 旧版转为被替代，新版记录替代来源，下游转为待重新验证。

**边界：** 不删除旧文件；下游恢复可用要重新跑或显式 revalidate_artifact。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `old` | string | 是 | 被替代的旧 handle |
| `new` | string | 是 | 替代它的新 handle |
| `reason` | string | 否 | 替代原因 |

#### archive_artifact

一个对象不再参与当前研究、但历史结论还要保留时，怎么只让它退出候选？

**输入：** handle 与可选的 reason。

**输出：** 条目转为归档，不再出现在默认清单里。

**边界：** 归档不等于证伪；确认对象错误请用 invalidate_artifact。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `handle` | string | 是 | 要归档的 handle |
| `reason` | string | 否 | 归档原因 |

#### revalidate_artifact

临时产物或上游被替代后的旧产物，经确认仍然可用时，怎么恢复它的状态？

**输入：** handle 与 basis（依据：看了什么、为什么仍可用）；by 可选，记录操作者。

**输出：** 条目回到 active；上游已失效时拒绝恢复。

**边界：** 只有 provisional 与 needs_revalidation 能恢复；active 不需要这一步。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `handle` | string | 是 | 要恢复的 handle |
| `basis` | string | 是 | 恢复依据，必须写清检查了什么 |
| `by` | string | 否 | 操作者或角色名，可选 |

### 2.3 `uniprot` 靶点信息（1 个）

#### target_lookup

这个靶点在 UniProt 里是哪一条，它的功能与可用结构是什么？

**输入：** query 与 accession 二选一。query 填名称、基因名或 UniProt 检索式；accession 填编号（形如 P00533）。

**输出：** 按名称查给候选清单（编号、基因名、长度、是否人工审阅、蛋白名与物种）；按编号查给功能、定位、结构域与实验结构，并把条目登记成 artifact。

**边界：** 编号必须是查出来的，不要自己拼；同一编号再次调用读本地缓存，只有确认远端注解已更新才带 refresh=true。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | string | 否 | 检索词，例如 EGFR、epidermal growth factor receptor、kinase inhibitor。可带 UniProt 检索语法（gene:EGFR、organism_id:9606） |
| `accession` | string | 否 | UniProt 编号，例如 P00533；可带同工型后缀（P00533-2）。填了这一项就不再按名称检索 |
| `organism` | string | 否 | 限定物种，可填 taxid（9606）、英文/中文常见名（human、小鼠）或学名（Sus scrofa）；留空则跨物种检索 |
| `reviewed_only` | boolean | 否 | 只取人工审阅的条目（Swiss-Prot）。默认 true；这类条目里没有命中时会自动放宽并说明，不会让你空手而归 |
| `limit` | integer | 否 | 最多返回多少条候选，上限 50（再多就该细化检索式，而不是翻页） |
| `refresh` | boolean | 否 | 按编号查时忽略本地缓存强制重新下载（认为远端注解已更新时才用） |

### 2.4 `rsearch` 实验结构检索（1 个）

#### search_pdb

某条蛋白或某组条件下有哪些 PDB 结构，各自的配体是什么？

**输入：** query、uniprot、ligand 或 method 至少给一项；属性条件与 query 同给时优先属性检索；detail=ids 只取编号。

**输出：** 实际生效条件、命中与展示数量；full 模式再取条目元数据。

**边界：** 这是候选，不筛配体、不判结合位点；文本检索的结果随说法变，不要用它猜条目。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | string | 否 | 文本检索词，例如 Nav1.7 ProTx-II。与 uniprot 同时给出时，以 uniprot（属性搜）为准 |
| `uniprot` | string | 否 | UniProt 编号（如 Q15858）。给出它就走属性搜，按该蛋白列结构 |
| `ligand` | string | 否 | 配体**代号**（chem_comp id，三位字母数字，如 STI、9SR）。给出它则按「含该配体」筛。名称（如 tetrodotoxin）要先换成代号，请核对名称与数据库代号的对应关系 |
| `method` | string | 否 | 实验方法（如 X-RAY DIFFRACTION）。给出它则按方法筛 |
| `limit` | integer | 否 | 最多列多少条，上限 100；命中更多时会在末尾写明 |
| `detail` | string | 否 | 可选值：`full` / `ids`。ids 仅列编号，不取配体等详情；默认 full |

### 2.5 `structure` 实验结构与预测结构（3 个）

#### load_structure

这个 PDB 条目、AlphaFold 模型或本机坐标文件里有什么，坐标能不能直接用于对接？

**输入：** source=pdb 填 pdb_id（四位条目号，来自 target_lookup），可选 refresh；source=alphafold 填 uniprot_id（UniProt 编号或 AF- 编号），可选 refresh；source=file 填 path（本机 .pdb 或 .ent，mmCIF 不收）。

**输出：** 坐标写盘并登记成状态 raw 的受体；实验结构给方法、分辨率、链与共晶配体，预测模型给逐残基 pLDDT，本机文件按内容判重且不重复登记。

**边界：** UniProt 编号不是 PDB 条目号；预测结构没有配体与水；导入后一律用 handle，不再传路径。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `source` | string | 是 | 可选值：`pdb` / `alphafold` / `file`。pdb 取实验结构；alphafold 取预测模型；file 导入本机坐标 |
| `pdb_id` | string | 否 | source=pdb 时必填：四位 PDB 条目编号，例如 1M17（大小写不敏感） |
| `uniprot_id` | string | 否 | source=alphafold 时必填：UniProt 编号（P00533）或模型编号（AF-P00533-F1） |
| `path` | string | 否 | source=file 时必填：本机坐标文件路径，建议给绝对路径 |
| `refresh` | boolean | 否 | source=pdb / alphafold 时有效：忽略本地缓存重新下载 |

#### assess_structure

这套结构的质量够不够用来对接，缺了哪几段？

**输入：** structure 填结构或受体的 handle。

**输出：** 实验方法、分辨率、模型套数、每条链声明与观测的残基范围、缺口、金属离子、共晶配体与交替构象。

**边界：** 没有 SEQRES 时缺口写「无法判断」，不报 0；NMR 的多套模型只统计第一套；只读，不登记。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `structure` | string | 是 | 受体 handle（raw 或 prepared 都收） |

#### align_structures

两套结构叠得上不上，哪个残基的位置差得最多？

**输入：** fixed 是参考结构，moving 是要搬过去的那一套；mode 选 chain（默认，整条链配对）或 residue（只按 residues 里列出的残基配对）。

**输出：** 整体 RMSD、差值最大的几个残基、把 moving 搬到 fixed 的 4×4 变换矩阵；不输出坐标。

**边界：** 只按 CA 原子算，不做侧链叠合；两套结构的链序列对不上时明说，不勉强给一个数。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `fixed` | string | 是 | 参考结构或受体的 handle |
| `moving` | string | 是 | 要叠到参考上的结构或受体的 handle |
| `mode` | string | 否 | 可选值：`chain` / `residue`。chain 用整条链的 CA（默认）；residue 只用 residues 列的残基 |
| `residues` | string | 否 | mode=residue 时用：残基号，逗号分隔，例如 745,788,790 |
| `top` | integer | 否 | 偏差最大的残基列几个，默认 10，上限 50 |

### 2.6 `pockets` 结合口袋（2 个）

#### detect_pockets

这个受体上有哪些结合口袋，各自长什么样？

**输入：** receptor 必填；sources 选来源。auto（默认）按共晶配体、先验编号、复合物的顺序取第一个非空的；all 叠加全部可用来源；也可写 ligand,complex 指定。

**输出：** 口袋集（中心、半径与盒子现算），每处附画像：配体的元素组成与尺寸、壁按芳香/疏水/极性/带电四类计数、最近残基与 3.5 埃内的残基数。

**边界：** 不接受模型传的坐标；脂质、磷脂与去垢剂先剔掉并报数；空集不是失败，会分清「确实没有」与「没查成」；画像里没有分数。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `receptor` | string | 是 | 受体 handle（raw 或 prepared 都收），例如 receptor#1 |
| `radius` | number | 否 | 口袋残基判据（埃），默认 5，范围 3–8 |
| `padding` | number | 否 | 由中心算盒子时四周留多少埃，默认 8，上限 20 |
| `sources` | string | 否 | 来源，逗号分隔：auto / all / ligand / complex / prior。auto 只取第一个非空的来源；all 叠加全部可用来源 |
| `uniprot` | string | 否 | 蛋白编号（如 P00519），复合物来源要用；不给就只能看手上这份结构 |
| `candidates` | string | 否 | 先验清单：PDB 编号，逗号或空格分隔（如 "1M17,2ITY"） |
| `limit` | integer | 否 | 最多列几处，默认 5，上限 20 |

#### define_pocket

已确定的单个区域或完整候选集合需要正式登记吗？

**输入：** 单项可选 pockets+index、receptor+residues 或 receptor+center+size；集合用 receptor+collection_file，各路互斥。

**输出：** 核对来源、归属和文件后返回单个口袋或完整集合的稳定引用。

**边界：** 临时分析无需登记；登记不代表确认，也不自动计算画像。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `pockets` | string | 否 | 已有可用的口袋集 handle，例如 artifact#3 |
| `index` | integer | 否 | 口袋集里的序号（从 1 开始） |
| `receptor` | string | 否 | 受体 handle；用 residues / center+size 时必填 |
| `residues` | string | 否 | 残基清单，链:序号，逗号或空格分隔，例如 "A:315,A:319,A:330" |
| `center` | string | 否 | 盒子中心，例如 "12.3,4.5,8.9"，与 size 成对给 |
| `size` | string | 否 | 盒子边长（埃），例如 "22,18,20"，与 center 成对给 |
| `padding` | number | 否 | 由残基算盒子时四周留多少埃，默认 8，上限 20 |
| `name` | string | 否 | 显示名，例如 ATP 位点 |
| `site` | string | 否 | 位点标识，例如 pore_region、VSD4；同一受体不同位点靠它区分 |
| `frame` | string | 否 | 坐标参照，例如 8I5G:A；留空时尽量从受体登记信息取 |
| `evidence_class` | string | 否 | 证据等级：experimental / transferred / predicted / inferred；留空按来源推断 |
| `replaces` | string | 否 | 被本口袋替代的旧口袋 handle；给了才建立替代关系 |
| `collection_file` | string | 否 | 已生成的候选集合 JSON；与单对象输入互斥 |

### 2.7 `script_artifact` 普通文件交付（1 个）

#### register_artifact

这份本任务已生成的普通文件需要留作可复核交付吗？

**输入：** path 为本任务输出文件，summary 为说明；parents 与 label 可选。

**输出：** 核对并保存实际文件版本，返回可读取的 artifact 引用及来源状态。

**边界：** 只收普通文件；原始输入、临时中间件和正式口袋对象不能冒充普通交付。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | string | 是 | 当前任务输出文件路径 |
| `summary` | string | 是 | 非空的交付说明 |
| `parents` | array[string] | 否 | 实际用到的登记来源 handle |
| `label` | string | 否 | 可选的简短文件标签 |

### 2.8 `pocket_intel` 口袋情报（1 个）

#### search_pocket_information

这个靶点有哪些已知的口袋，哪些残基在口袋里？

**输入：** target 填 UniProt 编号。

**输出：** 口袋情报 artifact，以及一张按位点、结构依据、组别偏好、关键残基与特点、其他信息分列的口袋表。模型只列能容纳配体或表位的封闭或半封闭腔；界面与残基带写进对应口袋的特点。

**边界：** 只使用模型先验；所有条目的证据类别都是 inference，不查数据库、不登记正式口袋；模型不可用或输出不合规时直接失败。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `target` | string | 是 | UniProt 编号，例如 P00533；来自 target_lookup |

### 2.9 `pocketcmp` 口袋比较（1 个）

#### compare_pockets

两个口袋差在哪几个残基，或者本靶没有配体时哪个邻近受体的口袋最像？

**输入：** mode=anti 填 target 与 anti（受体 handle），pocket 给 define_pocket 的产物，或用 residues 写残基（A:745,A:788），可选 radius；mode=similar 填 accession（UniProt 编号）与 candidates（至多 8 个，逗号分隔），residues 或 pocket 定窗口，可选 window、actives。

**输出：** anti 只报口袋中心 8 埃以内的残基，逐条写明抗靶那边更大还是更小、性质变了没有；similar 按口袋窗口的局部序列相似度排序，各带活性条数并给一个推荐。

**边界：** 两个靶点的对接分数不能互相比较，蛋白不同、没有共同零点；相似度高不等于活性多，借来的配体排序误差更大。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `mode` | string | 是 | 可选值：`anti` / `similar`。anti 比同靶与抗靶的口袋；similar 找局部序列相似的口袋 |
| `target` | string | 否 | mode=anti 时必填：本靶的受体 handle |
| `anti` | string | 否 | mode=anti 时必填：抗靶的受体 handle |
| `pocket` | string | 否 | 口袋 handle；与 residues 二选一 |
| `residues` | string | 否 | mode=anti 填本靶残基（A:745,A:788）；mode=similar 填 UniProt 编号（741,745,788） |
| `radius` | number | 否 | mode=anti：只比口袋中心这么远以内的残基（默认 8） |
| `accession` | string | 否 | mode=similar 时必填：本靶的 UniProt 编号 |
| `candidates` | string | 否 | mode=similar 时必填：候选受体的 UniProt 编号，逗号分隔，至多 8 个 |
| `window` | integer | 否 | mode=similar：窗口在两端各多取几个残基（默认 4） |
| `actives` | boolean | 否 | mode=similar：是否查每个候选的活性条数（默认查） |

### 2.10 `chembl` 已知活性（1 个）

#### chembl

ChEMBL 里这个靶点有哪些已知活性分子，或者和某个分子结构相近的化合物？

**输入：** action=actives 填 accession，可选 min_pchembl、measure_types、min_confidence、max_rows、refresh、pocket；action=analogs 填 query，可选 min_similarity、max_rows、refresh。

**输出：** actives 给靶点层级配体集，带口袋时另给口袋层级；analogs 给按相似度排序的配体集。

**边界：** actives 只收单一蛋白靶点、精确定量与置信度足够的记录；analogs 只看结构，与活性无关。两者都会登记配体集。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`actives` / `analogs`。actives 取靶点已知活性；analogs 按结构找类似物 |
| `accession` | string | 否 | action=actives：UniProt 编号，例如 P00533；来自 target_lookup |
| `query` | string | 否 | action=analogs：ChEMBL 分子编号（如 CHEMBL939）或一段 SMILES |
| `min_pchembl` | number | 否 | action=actives：活性下限，越大越严；6≈1 μM、7≈100 nM、8≈10 nM（默认 6） |
| `measure_types` | string | 否 | action=actives：定量测定类型，默认 IC50,Ki,Kd；加 EC50 是另一套量纲 |
| `min_confidence` | integer | 否 | action=actives：测定置信度下限，8 是直接测定（默认 8） |
| `pocket` | string | 否 | action=actives：可选，工作区里的口袋对象 ID，用来分出能归入该口袋的配体 |
| `min_similarity` | integer | 否 | action=analogs：相似度下限，40–100 的整数（默认 85） |
| `max_rows` | integer | 否 | 最多取回多少条；actives 上限 5000，analogs 上限 1000 |
| `refresh` | boolean | 否 | true 时忽略本地缓存重新检索 |

### 2.11 `pubchem` 化合物身份（1 个）

#### pubchem

这个化合物是什么，或者 PubChem 里有哪些结构相近的已知化合物？

**输入：** action=identity 填 compound（名称、CID、SMILES、InChIKey 或 ChEMBL 编号），可选 synonyms；action=similar 填 smiles，可选 threshold、limit。

**输出：** identity 给 PubChem 身份、计算性质与 ChEMBL 成药画像；similar 给按接口顺序的候选 CID 清单。

**边界：** 计算性质不是实验值；相似接口不给分数，不要拿它和本地 Tanimoto 比较。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`identity` / `similar`。identity 查单个化合物；similar 按结构找近亲 |
| `compound` | string | 否 | action=identity：名称、CID（2244）、SMILES、InChIKey 或 ChEMBL 编号 |
| `synonyms` | boolean | 否 | action=identity：true 时多取一次别名，最多列 8 个 |
| `smiles` | string | 否 | action=similar：查询结构，通常来自 identity 的规范 SMILES |
| `threshold` | integer | 否 | action=similar：相似度下限，50–100（默认 90） |
| `limit` | integer | 否 | action=similar：最多列几个化合物，上限 20 |

### 2.12 `opentargets` 可成药性与临床证据（1 个）

#### target_profile

这个靶点值不值得做，或者这个疾病有哪些候选靶点？

**输入：** target 与 disease 二选一。target 填基因名或 Ensembl 编号，可选 disease_limit、drug_limit；disease 填疾病名或 EFO / MONDO 编号，可选 limit。

**输出：** target 方向给可成药性、化学探针、安全性、临床分子与关联疾病；disease 方向给关联靶点及证据分解。

**边界：** 关联分是证据加权后的排序分，不是概率；孤儿靶点上可成药性证据缺失，对接结果没有基准；同一天内重复查读本地缓存。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `target` | string | 否 | 基因符号（EGFR）、蛋白名或 Ensembl 编号（ENSG00000146648） |
| `disease` | string | 否 | 疾病名（英文，如 lung adenocarcinoma）或编号（MONDO_0005061） |
| `disease_limit` | integer | 否 | target 方向列几条关联疾病，默认 5，上限 20 |
| `drug_limit` | integer | 否 | target 方向列几个临床分子，默认 5，上限 20 |
| `limit` | integer | 否 | disease 方向列几个靶点，默认 10，上限 25 |

### 2.13 `literature` 文献检索（1 个）

#### literature

文献库里有哪些候选，某篇论文的某一节又写了什么？

**输入：** action=search 填 query（可选 source、sort、limit）；action=read 填 article（PMCID / PMID / DOI，可选 section、max_chars）。

**输出：** search 给编号、标题、期刊、年份与摘要片段；read 给那一节正文与原始长度。

**边界：** search 只给候选，不含相关性判断；read 只有开放获取条目有全文，预印本与订阅文献会明说没有。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`search` / `read`。search 检索候选；read 读某篇的全文或某一节 |
| `query` | string | 否 | action=search：检索式，例如 EGFR T790M inhibitor |
| `source` | string | 否 | 可选值：`pubmed` / `europepmc`。action=search：pubmed（默认）只查期刊文献；europepmc 含预印本 |
| `sort` | string | 否 | 可选值：`relevance` / `cited` / `date`。action=search 且 source=europepmc 时的排序 |
| `limit` | integer | 否 | action=search：最多列多少条，上限 50 |
| `article` | string | 否 | action=read：PMCID（PMC12545111）、PMID 或 DOI |
| `section` | string | 否 | action=read：章节标题子串，例如 results / methods；留空给摘要与章节清单 |
| `max_chars` | integer | 否 | action=read：这一节最多返回多少字，默认 4000，上限 12000 |

### 2.14 `corpus` 本地语料（1 个）

#### corpus

本地语料里有什么，某个引用号的原文又写了什么？

**输入：** action=import 填 path；action=search 填 query（可选 limit）；action=read 填 ref（doc#… / web#…，可选 page、max_chars）。

**输出：** import 逐条报新增与重复；search 给引用号与片段；read 给原文片段与页数。

**边界：** 免费、离线，搜索先查这里再联网；只收工具返回过的引用号，不收文件路径；扫描件没有文本层时会照实失败。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`import` / `search` / `read`。import 收本机文献；search 检索本地语料；read 按引用号读原文 |
| `path` | string | 否 | action=import：本机文件或目录，目录只收直接包含的 .pdf / .md / .txt |
| `query` | string | 否 | action=search：检索词，中英文都行 |
| `limit` | integer | 否 | action=search：返回几组，默认 8，最多 20 |
| `ref` | string | 否 | action=read：引用号，形如 doc#ab12cd34ef 或 web#ab12cd34ef |
| `page` | integer | 否 | action=read：第几页（从 1 起），只对文献有效 |
| `max_chars` | integer | 否 | action=read：最多返回多少字，默认 3000，最多 8000 |

### 2.15 `websearch` 联网检索（1 个）

#### web

网上有没有关于这个问题的资料，某个网页的正文又写了什么？

**输入：** action=search 填 query（可选 count、refresh）；action=fetch 填 url（可选 max_chars、refresh）。

**输出：** search 给引用号、标题、站点、日期与摘要；fetch 给正文并存成全文源。

**边界：** 计费，5 元 / 1000 次成功请求；先查 corpus action=search，本地已有同样的 query 再搜不花钱；命中 0 条不是失败。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`search` / `fetch`。search 联网检索；fetch 抓单个网页正文 |
| `query` | string | 否 | action=search：搜索词，1～128 个字符 |
| `count` | integer | 否 | action=search：列几条，默认 5，最多 10 |
| `url` | string | 否 | action=fetch：http / https 网页地址，通常来自 search 的返回 |
| `max_chars` | integer | 否 | action=fetch：这次返回多少字，默认 3000，夹取到 500～8000 |
| `refresh` | boolean | 否 | true 时忽略本地档案重新联网，会再付一次费 |

### 2.16 `receptor` 准备受体（1 个）

#### prepare_receptor

这套原始结构要怎么准备，才能直接交给对接？

**输入：** structure 填状态 raw 的受体；chain 选链；pocket 给口袋；altloc 必须显式选；confirm=true 才写盘。

**输出：** 一个受体目录（结构、参数、盒子、体检报告），登记成状态 prepared 的受体。

**边界：** 默认只预演，列出会删掉的水与杂原子、盒子位置与匹配不上的残基；只出刚性受体，不生成 3D 坐标、不指派质子化态。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `structure` | string | 是 | raw 状态的受体 handle，例如 receptor#1 |
| `chain` | string | 否 | 留哪条链：单字母 / 逗号分隔 / all；单链结构可留空 |
| `ligand` | string | 否 | 共晶配体：残基名、残基名:链、残基名:链:序号，或 残基名:链:序号:插入码；只有这里选中的配体会写成 ligand.pdb；whole 盲对接；none 不取 |
| `pocket` | string | 否 | 口袋 handle（define_pocket 的产物）；给了就用它的盒子，与 box_center / box_size 互斥。ligand 仍可用来抽走共晶配体 |
| `box_center` | string | 否 | 盒子中心，例如 "21.7, 0.3, 52.1"，与 box_size 成对给 |
| `box_size` | string | 否 | 盒子边长（埃），例如 "24, 13, 15" |
| `padding` | number | 否 | 由配体算盒子时四周留多少埃，默认 4，上限 20 |
| `altloc` | string | 否 | 交替构象取哪个（通常是 A）；留空时遇到交替构象会拒绝 |
| `keep_hetero` | string | 否 | 要保留在 receptor.pdb 里的杂原子残基名，逗号分隔（金属离子、糖基化位点）；不会生成 ligand.pdb |
| `relax` | boolean | 否 | true 时允许丢掉模板匹配不上的残基，默认 false（拒绝并报告） |
| `confirm` | boolean | 否 | true 才真正写盘与登记，默认 false 只做预演 |

### 2.17 `ligand` 配体库（6 个）

#### import_ligandset

本机这份配体文件里有多少个可用分子？

**输入：** path 填 .sdf、.sd、.smi 或 .csv；CSV 至少要有 smiles 列，也认 canonical_smiles。path 也可以填一个装着 .pdbqt 的目录或单个 .pdbqt 文件，直接登记成已准备配体集，不必再跑 prepare_ligands。

**输出：** 原始配体集；每条去盐、按规范 SMILES 去重，无效的跳过并逐条报原因。导入 PDBQT 时输出已准备配体集，可直接给 dock。

**边界：** 同一份内容与同参数重复导入不会重复登记；单条 SMILES 写成 .smi 的一行，不收 SMILES 字符串本身；目录里没有 .pdbqt 时失败。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `path` | string | 是 | 本机配体文件或目录的路径，建议给绝对路径；支持 .sdf / .sd / .smi / .csv，或装着 .pdbqt 的目录 |
| `name` | string | 否 | 配体集显示名；留空用文件名 |
| `smiles_column` | string | 否 | CSV 里 SMILES 的列名；留空依次尝试 smiles / canonical_smiles |
| `limit` | integer | 否 | 最多保留多少个有效分子，默认 20000，上限 50000 |

#### ingest_ligand_directory

这个装着 PDB 的目录能不能直接变成可对接的配体集？

**输入：** source 填装着 .pdb 的目录；limit 与 offset 分批；confirm=true 才转换并写盘。

**输出：** 状态 prepared 的配体集（PDBQT），登记成 ligandset；每条记录转换路线与质量；background=true 时立即返回作业编号。

**边界：** 单条失败不中断，整批全失败不登记；主路线失败后直转的分子标 degraded；不指派质子化态；后台作业要 confirm=true，用 job 查看、取消或续跑。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `source` | string | 是 | 装着配体 PDB 的目录，建议给绝对路径；只收 .pdb，跳过子目录与符号链接 |
| `name` | string | 否 | 配体集显示名；留空用目录名 |
| `limit` | integer | 否 | 本批最多转换多少个，默认 500，上限 5000 |
| `offset` | integer | 否 | 从第几个文件开始，用于分批；默认 0，两批不重叠 |
| `confirm` | boolean | 否 | true 才转换并写盘；缺省或 false 只扫描预演 |
| `background` | boolean | 否 | true 时立即返回作业编号，转换在后台继续；要同时给 confirm=true |

#### prepare_ligands

这批原始配体能不能生成可对接的 3D 构象？

**输入：** ligands 填原始配体集；limit 与 offset 分批；confirm=true 才生成坐标。

**输出：** 状态 prepared 的配体集（PDBQT），同一组参数按内容指纹复用，不覆盖旧产物。

**边界：** 默认只预演，不写盘；单条失败不中断整批，整批一个都没成功时不登记；大库按 offset 分批，两批不重叠。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ligands` | string | 是 | 原始配体集 handle，例如 ligandset#2。**不要传文件路径** |
| `limit` | integer | 否 | 这一批最多准备多少个（去重后按源顺序取），默认 200，上限 2000 |
| `offset` | integer | 否 | 从第几条开始取（去重后的序号），默认 0；大库分批用 |
| `seed` | integer | 否 | ETKDGv3 的随机种子，默认 42；0 表示随机。换 seed 会生成另一组构象 |
| `confirm` | boolean | 否 | true 才真正写盘与登记；默认 false 只预演 |
| `include_oversized` | boolean | 否 | 是否处理重原子超过 200 的超大分子。默认 false，先处理其余分子；传 true 会把整批重新算一遍，包括已经成功的普通分子 |
| `jobs` | integer | 否 | 并行的工作进程数，默认 4；不得超过 VSA_COMPUTE_CPU_BUDGET（默认 8） |

#### curate_ligands

待筛库该先去掉哪些分子？

**输入：** ligands 填配体集；理化窗口都是闭区间，不给就不设限；mode 选 drop（默认，真删）或 flag（只标注）。

**输出：** 筛过的配体集，命中的规则写进 flags 列，可直接交给 prepare_ligands。

**边界：** 判据由代码算（PAINS、Brenk、描述符），没有让模型自己判的开关；mode=flag 时一行都不删。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ligands` | string | 是 | 原始配体集的 handle（已经 prepare 过的不能筛） |
| `min_mw` | number | 否 | 分子量下限，0–2000；不给则不设下限 |
| `max_mw` | number | 否 | 分子量上限，0–2000，常用 500；不给则不设上限 |
| `max_logp` | number | 否 | logP 上限，−20–40；不给则不设上限 |
| `max_tpsa` | number | 否 | TPSA 上限（Å²），0–1000；不给则不设上限 |
| `max_hbd` | integer | 否 | 氢键供体数上限，0–50；不给则不设上限 |
| `max_hba` | integer | 否 | 氢键受体数上限，0–50；不给则不设上限 |
| `max_rotb` | integer | 否 | 可旋转键数上限，0–100；不给则不设上限 |
| `pains` | boolean | 否 | 是否查 PAINS_A/B/C，默认 true |
| `brenk` | boolean | 否 | 是否查 Brenk 不稳定/反应性片段，默认 true |
| `dedupe` | string | 否 | 去重键：none / canonical / inchikey（默认）/ scaffold（InChIKey 前 14 位） |
| `mode` | string | 否 | drop（默认，真删）/ flag（只标注，保留全集） |
| `name` | string | 否 | 显示名，只影响产物目录名 |

#### build_reference_set

哪些已知活性分子能当筛选的参考集？

**输入：** actives 填 chembl(action=actives) 的产物；min_pchembl 是下限；max 控制条数。

**输出：** 状态 reference、label=active 的配体集，按活性排序，可直接当 screen(action=rank) 的查询集。

**边界：** 同一分子只取最强的那条；PAINS 命中只标不删；少于 10 条会标 too_small，分档之前先看一眼。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `actives` | string | 是 | chembl(action=actives) 的产物 handle（也接受 import_ligandset 的目录） |
| `min_pchembl` | number | 否 | 活性下限，默认 6（≈1 μM）；越大越严 |
| `max` | integer | 否 | 最多保留多少条，默认 500，上限 5000 |
| `pains` | boolean | 否 | 是否标注 PAINS，默认 true（只标不删） |
| `name` | string | 否 | 显示名，只影响产物目录名 |

#### align_ligands

这组配体能不能叠到同一个参考分子上？

**输入：** ligands 填配体集；reference 指定参考分子；rmsd_cutoff 与 min_atoms 控制接受条件。

**输出：** 状态 aligned 的配体集（aligned.sdf 与 ligands.csv），可直接交给 build_pharmacophore。

**边界：** 叠不上的逐条列出原因，不静默丢掉；它们本来就不是同一个系列，叠出来的药效团没有意义。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ligands` | string | 是 | 待叠合的配体集 handle |
| `reference` | string | 否 | 可选：用哪个分子当参考（另一个配体集 handle）；默认用第一个能叠的分子 |
| `rmsd_cutoff` | number | 否 | 叠合后 RMSD 上限（埃），默认 2.5 |
| `min_atoms` | integer | 否 | 公共骨架至少多少个原子，默认 6 |
| `name` | string | 否 | 显示名，只影响产物目录名 |

### 2.18 `screen` 不看靶点的粗筛（1 个）

#### screen

这个库按哪种相似性排序，最像参考的前几条是哪几个，或者从中挑一批彼此不像的？

**输入：** action=rank 填 source（待筛配体集），method 选 similarity（默认，2D 指纹）、shape（3D 形状）或 pharmacophore（药效团），再按方法给 query、smiles 或 pharmacophore；action=pick 填 source（候选表或配体集），可选 poses 做位姿去重、limit 控制个数。

**输出：** rank 给一张候选表（分数列随方法变化），pick 给状态 selected 的配体集；两者都登记成配体集，可直接交给 rank_candidates 或实验。

**边界：** rank 的三种分数不可比，不要混着排序；shape 与 pharmacophore 是粗筛，精细排序靠 dock；pick 不看分数，选不满时如实报数，不降低门槛凑数。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`rank` / `pick`。rank 按相似性排序；pick 挑彼此不像的一批 |
| `source` | string | 否 | 待筛配体集或候选表的 handle（两个 action 都必填） |
| `method` | string | 否 | 可选值：`similarity` / `shape` / `pharmacophore`。action=rank：similarity（默认）/ shape / pharmacophore |
| `query` | string | 否 | action=rank：similarity 的参考集 handle（与 smiles 二选一）；shape 的已备 3D 配体集或准备过的受体 |
| `smiles` | string | 否 | action=rank：similarity 时的单个查询分子 |
| `pharmacophore` | string | 否 | action=rank：pharmacophore 时用 build_pharmacophore 的产物 |
| `metric` | string | 否 | action=rank：similarity 用 ecfp4 / maccs / atompair；shape 用 shape_tanimoto / overlap |
| `smarts` | string | 否 | action=rank：similarity 时的子结构查询；给了它就不再算相似度 |
| `cutoff` | number | 否 | action=rank：similarity 与 shape 的分数下限（0–1），默认 0 |
| `tolerance` | number | 否 | action=rank：pharmacophore 时距离直方图的档宽（埃），默认 1.5 |
| `top` | integer | 否 | action=rank：最多保留多少条，默认 100，上限 2000 |
| `poses` | string | 否 | action=pick：对接产物 handle；给了才按位姿体积去重 |
| `limit` | integer | 否 | action=pick：挑几个，默认 20，上限 200 |
| `max_similarity` | number | 否 | action=pick：两两 ECFP4 Tanimoto 的上限，默认 0.6；越小越严 |
| `per_scaffold` | integer | 否 | action=pick：同一骨架最多几个，默认 3 |
| `previous` | string | 否 | action=pick：上一轮的候选表或挑选结果；给了才算重合与新增骨架 |
| `name` | string | 否 | 显示名，只影响产物目录名 |

### 2.19 `docking` 对接（1 个）

#### dock

已准备的受体和一组配体，对出来哪个位姿最可信？

**输入：** receptor 与 ligands 必须来自准备产物；backend 选 vina（默认）或 gnina；scoring 选 vina（默认）、vinardo 或 ad4；limit 与 offset 分批，jobs 控制 Vina 并发，only_ids 或 exclude_ids 收窄编号。

**输出：** 对接产物（位姿、分数与结果表），分数越低越好，登记成 artifact；background=true 立即返回作业编号。

**边界：** Vina、GNINA 与不同力场的分数互不可比，不跨受体或盒子比较，不混排；gnina 可用 GPU（device、gpu_id），CNN 分数另记；ad4 需要 autogrid4 且盒子边长不超过 40 埃；参数由用户定；后台作业用 job 查看、取消或续跑。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `receptor` | string | 是 | 已准备的受体 handle，例如 receptor#2；不要传原始结构 |
| `ligands` | string | 是 | 已准备的配体集 handle，例如 ligandset#3；不要传原始配体集 |
| `backend` | string | 否 | 可选值：`vina` / `gnina`。对接引擎，默认 vina；gnina 支持 GPU 与 CNN 打分 |
| `scoring` | string | 否 | 可选值：`vina` / `vinardo` / `ad4`。力场，默认 vina；vinardo 是改良版；ad4 需 autogrid4。不同力场分数不可比 |
| `device` | string | 否 | 可选值：`auto` / `cpu` / `cuda`。设备，默认 auto；vina 只能用 auto/cpu；gnina 自动选 GPU 或 CPU |
| `gpu_id` | integer | 否 | gnina 用哪张卡，默认 0，范围 0–15；同一卡独占执行 |
| `cnn_scoring` | string | 否 | 可选值：`none` / `rescore` / `refinement` / `all`。gnina 的 CNN 打分模式，默认 rescore；vina 只接受默认值或省略 |
| `exhaustiveness` | integer | 否 | 搜索强度，默认 8，范围 1–64 |
| `num_modes` | integer | 否 | 每个配体最多保留的位姿数，默认 9，范围 1–20 |
| `seed` | integer | 否 | 随机种子，默认 42；0 为随机 |
| `cpu` | integer | 否 | 每个任务的 CPU 线程数，默认 0；vina jobs=1 时用全部，范围 0–256，受 VSA_DOCK_CPU_BUDGET 约束 |
| `jobs` | integer | 否 | 同时运行的 Vina 进程数，默认 1，范围 1–64；GNINA 固定 1；总线程受 VSA_DOCK_CPU_BUDGET 约束 |
| `energy_range` | number | 否 | 保留位姿的能量窗口 kcal/mol，默认 3，范围 0.1–100；GNINA 不使用 |
| `limit` | integer | 否 | 本批最多对接几个配体，默认 50，上限 500 |
| `offset` | integer | 否 | 从第几个配体开始（按配体集顺序），默认 0 |
| `only_ids` | array[string] | 否 | 只对接这些编号，与 exclude_ids 二选一；未知编号报错 |
| `exclude_ids` | array[string] | 否 | 跳过这些编号，与 only_ids 二选一；未知编号报错 |
| `force` | boolean | 否 | true 时忽略已有同输入产物新建执行版本；默认 false 复用 |
| `timeout` | number | 否 | 单条超时秒数，默认 900，范围 10–3600；只跳过该配体 |
| `background` | boolean | 否 | true 时立即返回作业编号，进度用 job 查看 |

### 2.20 `jobs` 后台作业（1 个）

#### job

之前提交的后台对接或配体准备跑到哪了，能不能停或接着跑？

**输入：** job_id 与 action；status 只看，cancel 停，retry 按原参数重来，resume 从记录的剩余部分继续。

**输出：** 状态、进度、产物 handle 与错误摘要；取消或恢复后给出下一步。

**边界：** 只服务 dock 与 ingest 两个后台作业；恢复前核对输入指纹，输入变了直接拒绝；不会因为 resume 而重复已经完成的分子。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`status` / `cancel` / `retry` / `resume`。status 只看；cancel 停；retry 原参数重来；resume 从剩余部分继续 |
| `job_id` | string | 是 | 提交时返回的作业编号 |
| `wait` | number | 否 | status 等待秒数（默认 30，0 立即返回，上限 600） |

### 2.21 `finetune` 微调亲和力模型（1 个）

#### fit_affinity

这个靶点的实测活性够不够微调一个亲和力模型？

**输入：** receptor 填已准备的受体，ligands 填带实测结合 Ki 的活性配体集，pocket 填定义好的口袋；confirm=true 才真训。

**输出：** kind=model 的 artifact，之后交给 score_affinity 推理。

**边界：** 至少要 40 个去重后的化合物，重复测定先取中位数合并；不给 pocket 时受体必须留了共晶配体；给了 pocket 时按它的中心与盒子边长截，要求口袋与受体在同一条结构线上、坐标参照一致、来源结构指纹相同，不兼容直接报错，不改用共晶配体，也不自动换口袋；只对训练时的受体与口袋有效，训练单位固定 Ki，换受体、换口袋或换单位都要重训；40–100 个活性时排序力有限，结论要报样本量。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `receptor` | string | 是 | 已准备的受体 handle（receptor#2）；没给 pocket 时要留了共晶配体 |
| `pocket` | string | 否 | 定义好的口袋 handle（pocket#4）；给了就按它的中心与盒子边长截受体，受体可以没有共晶配体 |
| `ligands` | string | 是 | 带实测活性的配体集 handle（ligandset#3），来自 chembl(action=actives)；需要 pchembl_value、standard_type=Ki、standard_units=nM、assay_type=B |
| `mode` | string | 否 | 可选值：`full` / `head`。full=训全部参数（默认，能恢复排序）；head=只训最后一层（只修绝对尺度，排序不变好） |
| `epochs` | integer | 否 | 训练轮数，默认 20；600 个化合物约 20 轮收敛 |
| `lr` | number | 否 | 学习率，默认 1e-05；再大一点就会把预训练权重冲掉 |
| `seed` | integer | 否 | 训练种子，默认 444 |
| `split` | string | 否 | 可选值：`scaffold` / `random`。训练/验证切分方式，默认 scaffold（骨架互斥，指标更可信）；random 只用于与旧实验对齐 |
| `batch` | integer | 否 | 训练批大小，默认 32 |
| `conformer_jobs` | integer | 否 | 生成构象时并行的工作进程数，默认 4；不得超过 VSA_COMPUTE_CPU_BUDGET（默认 8） |
| `device` | string | 否 | 可选值：`auto` / `cpu` / `cuda`。训练设备，默认 auto（DTA 的 torch 能用 CUDA 就用，否则 CPU）；显式 cuda 不可用时直接失败 |
| `gpu_id` | integer | 否 | cuda 时用哪张卡，默认 0；同一张卡同一时刻只跑一个 GPU 任务 |
| `confirm` | boolean | 否 | false（默认）只预演并报告将训练多少条；true 才真跑 |

### 2.22 `affinity` 亲和力预测（1 个）

#### score_affinity

这批配体的结合亲和力大概是多少？

**输入：** receptor 与 ligands 填准备产物；model 填 fit_affinity 的产物；aff_unit 默认 Ki。

**输出：** 预测表（pK），分数越高越好（pK 越大结合越强），登记成 artifact。

**边界：** 受体与 aff_unit 必须与训练一致，不一致直接拒绝；与 dock 的 kcal/mol 方向相反，不能跨受体、跨口袋、跨模型比较；pK 是预测值，不是实验值；外推弱，结论要报样本量与训练范围；亲和力运行使用主环境的 torch 与 dgl。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `receptor` | string | 是 | 已准备的受体 handle，例如 receptor#2；不要传原始结构 |
| `ligands` | string | 是 | 已准备的配体集 handle（ligandset#3），或 dock 的产物 handle（artifact#4，此时按对接姿势打分） |
| `aff_unit` | string | 否 | 可选值：`Kd` / `Ki` / `IC50`。条件单位，默认 Ki；它会影响预测值 |
| `pocket_radius` | number | 否 | 口袋半径（埃），默认 10，范围 3–20；以受体盒子的中心为球心截残基 |
| `offset` | integer | 否 | 可评分记录的起点，从 0 开始，同一输入续用 next_offset |
| `limit` | integer | 否 | 本次最多打多少个配体，默认 50，上限 500 |
| `timeout` | number | 否 | 整批超时秒数，默认 900，范围 60–7200 |
| `device` | string | 否 | 可选值：`auto` / `cpu` / `cuda`。推理设备，默认 auto（有 GPU 用 GPU，否则 CPU） |
| `gpu_id` | integer | 否 | cuda 时用哪张卡，默认 0；同一张卡同一时刻只跑一个 GPU 任务 |
| `model` | string | 是 | 必填：fit_affinity 产出的模型 artifact（kind=model）。用它自己的权重与口袋打分。先微调再推理，零样本不进入流程 |

### 2.23 `analysis` 结果分析（10 个）

#### rank_candidates

这批分子按多路分数合起来该怎么排，前几名里哪几个是对照？

**输入：** sources 必填，填产物 handle，逗号分隔；多份同条件的对接产物可以合并成多批次，条件不同会被拒绝；combine 选同一分子按哪批参与综合排名。with_controls=true 时再从生成的表里挑对照，可带 pocket 与 hypothesis。

**输出：** 一张候选表（原始分数、批内秩、批内分位、综合秩、分档、并列组），登记成 artifact；with_controls=true 时后面附三类对照与各自的理由。

**边界：** 只合并、不重算，某一路缺这个分子时该列留空；分位数只表示批内位置，不是绝对结合能力；平均秩没有物理单位，1 kcal/mol 以内分不出高低。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `sources` | string | 是 | 产物 handle，逗号分隔，例如 artifact#4,artifact#5 |
| `cutoffs` | string | 否 | 两个百分位，默认 5,20；第一个是 high 的上界，第二个是 medium 的上界 |
| `top` | integer | 否 | 返回里列几行，默认 20，上限 200 |
| `with_controls` | boolean | 否 | true 时在生成的候选表里挑正向、阴性、背离三类对照 |
| `pocket` | string | 否 | with_controls 时用：这批对照对应哪处口袋；可选 |
| `hypothesis` | string | 否 | with_controls 时用：这批对照检验哪条假设，如 hyp#1；可选 |
| `limit` | integer | 否 | with_controls 时每类最多挑几个（默认 1，最多 3） |
| `name` | string | 否 | 显示名，只影响产物目录名 |
| `combine` | string | 否 | 可选值：`best` / `mean` / `latest`。多批同一分子按哪条参与综合排名：best 取最好批内秩，mean 取各批平均，latest 取最后一批；默认 best |

#### annotate_candidates

候选表里的分子各自是什么用途？

**输入：** source 是候选表 handle；annotations 是 {分子 id: {purpose, hypothesis_refs, expected_readout}}；purpose 取 hit_discovery、mechanism_probe、negative_control、reference。

**输出：** 一份新的候选表 artifact，原有分数、排名与分档不变，只多用途字段。

**边界：** mechanism_probe 必须给 hypothesis_refs 与 expected_readout；没有假设的分子不要标成探针；同一分子可以有多用途。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `source` | string | 是 | 候选表 handle，例如 artifact#7 |
| `annotations` | object | 是 | 键是候选表里的分子 id，值是该分子的用途标注 |
| `name` | string | 否 | 显示名，只影响产物目录名 |

#### pareto_front

按多个评价目标哪些候选没有被别的候选全面超过？

**输入：** source 是候选表 handle；objectives 可选，写成 dock:min,affinity:max；不写时按各来源的方向判断。

**输出：** 非支配集合、被谁支配与因缺值跳过的分子，登记成 artifact。

**边界：** 只做非支配筛选，不合成单一排名，也不代替可获得性、合成难度与实验成本判断；缺目标的分子不补 0，单独列出。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `source` | string | 是 | 候选表 handle |
| `objectives` | string | 否 | 可选，例如 dock:min,affinity:max；不写按来源方向 |
| `top` | integer | 否 | 输出里列几条被支配关系，默认 20 |
| `name` | string | 否 | 显示名，只影响产物目录名 |

#### pose

这个位姿靠什么撑住、还有没有别的摆法、整份产物挤在哪、高分是不是虚的？

**输入：** action 选 list / contacts / alternatives / coverage / hydrophobic / profile；docking 填对接产物（contacts 与 profile 可改用 source 对象，字段 source / ligand_id / molecule / pose_index，与 docking/molecule 二选一）；contacts、alternatives、hydrophobic 还要 molecule，coverage、list 不要。

**输出：** list 按分数分页；contacts 给接触残基、氢键与冲突；alternatives 按占据空间聚簇；coverage 给整份产物的残基接触频次表；hydrophobic 给疏水匹配与脱水账；profile 给配体、几何、接触、极性/芳香/疏水作用、占据、药效特征与质量九个模块，登记 pose_profile 产物并返回 handle，缺数据写 unavailable 与原因。

**边界：** 只读动作不登记；profile 写出产物明细；距离由代码算；单个位姿的相互作用指纹用 contacts，整批分子的口袋分布用 coverage。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`list` / `contacts` / `alternatives` / `coverage` / `hydrophobic` / `profile`。list 分页列分子；contacts 接触与氢键；alternatives 多模式聚簇；coverage 整份产物的接触频次表；hydrophobic 疏水匹配；profile 位姿画像 |
| `docking` | string | 否 | 对接产物的 handle，如 artifact#3；profile/contacts 可用 source 代替 |
| `molecule` | string | 否 | 分子 id（dock 产物里的 id 列）；coverage、list 不需要 |
| `source` | object | 否 | 位姿来源：受体 handle、对接产物 handle 或 pose:对象 ID；与 docking/molecule 二选一 |
| `offset` | integer | 否 | action=list：从第几条开始，默认 0 |
| `limit` | integer | 否 | action=list：本页几条，默认 20 |
| `cutoff` | number | 否 | 接触判据（埃），默认 4，范围 2.5–6；contacts、alternatives、coverage 用 |
| `hbond` | boolean | 否 | action=contacts：是否算氢键，默认 true |
| `interactions` | boolean | 否 | action=contacts：是否加 PLIP 交互指纹（盐桥 / π 堆积 / 疏水 / 卤键 / 水桥 / 金属配位），默认 false |
| `max_poses` | integer | 否 | action=alternatives：最多看几个模式，默认 9 |
| `jaccard` | number | 否 | action=alternatives：判同簇的体积重叠下限，默认 0.5 |
| `top` | integer | 否 | action=alternatives 列几簇；action=coverage 列几个残基；默认取各自动作的小值 |
| `radius` | number | 否 | action=hydrophobic：接触半径（埃），默认 4，范围 3–6 |

#### pose_geometry

这个分子的位姿落在盒子的哪一侧、离最优摆法有多远？

**输入：** docking 与 molecule 必填；max_poses 控制看几个模式；cutoff 是接触判据。

**输出：** 每个模式的配体重原子质心、到盒子中心的距离、与最优位姿的 RMSD、接触残基数与几何状态（盒子内外、摆法是否接近、有没有接触）。

**边界：** RMSD 只在同一分子的模式之间按原子顺序配对，不做对称等价原子校正；盒子信息取自对接产物，没记盒子时距离与内外判定留空；只读，不登记。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `docking` | string | 是 | 对接产物的 handle，如 artifact#3 |
| `molecule` | string | 是 | 分子 id（dock 产物里的 id 列，不是序号） |
| `max_poses` | integer | 否 | 最多看几个模式，默认 9，上限 50 |
| `cutoff` | number | 否 | 接触判据（埃），默认 4，范围 2.5–6 |

#### efficiency_profile

榜单前面那几个是不是分子肥胖？

**输入：** docking 填对接产物；actives 填带 pchembl_value 的配体集时才算 LLE；sort 与 top 控制排序与条数。

**输出：** 每个分子的原始对接分数、LE、LELP，有活性时另给 LLE，并标出「大而油」（logP 不低于 4 且 LELP 不低于 6）。

**边界：** 从对接分数算的 LE 不等于从 ΔG 算的 LE，只能在同一批、同一引擎、同一力场里比；只读，不登记。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `docking` | string | 是 | 对接产物的 handle，如 artifact#3 |
| `actives` | string | 否 | 可选：带 pchembl_value 的配体集 handle（chembl(action=actives) → build_reference_set，或自己导入的活性表）。给了才算 LLE |
| `sort` | string | 否 | 可选值：`lelp` / `le` / `score`。排序依据，默认 lelp（LELP 升序，越低越好）；le 是降序、score 是升序 |
| `top` | integer | 否 | 显示前多少条，默认 20，上限 200 |

#### validate_docking

这套对接参数把共晶配体放回原位了吗？

**输入：** receptor 填准备后的受体（必须有 ligand.pdb），docking 填包含共晶配体的那次对接产物；cutoff 是 RMSD 阈值。

**输出：** 重对接 RMSD，作为 gates.redock_rmsd 进候选表，超过阈值的分子降到 below_cutoff。

**边界：** 这是对协议体检，不是对候选打分；没有参照结构、或对接里没有共晶配体时直接说做不了；原子数或元素对不上时逐条说明，不给一个假的数。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `receptor` | string | 是 | 准备后的受体 handle（必须有 ligand.pdb） |
| `docking` | string | 是 | 对接产物 handle |
| `cutoff` | number | 否 | 通过阈值（埃），默认 2，范围 0.5–5 |
| `name` | string | 否 | 显示名，只影响产物目录名 |

#### compare_poses

同一个受体里，两个位姿差在哪？

**输入：** 旧写法 docking_a / molecule_a 与 docking_b / molecule_b 各一组；新写法 reference 与 candidate 各给来源对象（source / ligand_id / molecule / pose_index，受体、对接产物或 pose:对象）；批量写法 references 与 candidates（candidates 可给 molecules 展开）。可加 alignment（auto/chain/pocket）、pocket 口袋 handle、metrics 选 shape/mapping/interaction/pharmacophore/quality，省略时全部计算；三种写法互斥。

**输出：** 旧写法给配体 RMSD、接触残基与氢键差异；单对给可比性、叠合方式、空间重叠、原子映射、相互作用差异、药效特征匹配、质量限制与 pose_comparison 产物 handle；批量给逐对汇总表与 pose_comparison_batch 产物 handle；不同骨架不给整体 RMSD。

**边界：** 比较的是蛋白坐标系里的空间关系，不做配体自由叠合；只给比较证据，不给综合分数。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `docking_a` | string | 否 | 旧写法：第一份对接产物的 handle |
| `molecule_a` | string | 否 | 旧写法：第一份里的分子 id |
| `docking_b` | string | 否 | 旧写法：第二份对接产物的 handle |
| `molecule_b` | string | 否 | 旧写法：第二份里的分子 id |
| `reference` | object | 否 | 新写法：参考位姿来源对象，字段 source / ligand_id / molecule / pose_index |
| `candidate` | object | 否 | 新写法：候选位姿来源对象，字段同 reference |
| `alignment` | string | 否 | 可选值：`auto` / `chain` / `pocket`。叠合方式：auto 自动选择，chain 整链 CA，pocket 局部口袋；默认 auto |
| `pocket` | string | 否 | 口袋产物 handle，用于局部口袋叠合与占据变化；可省略 |
| `metrics` | array[string] | 否 | 要算的模块，省略时全部计算 |
| `cutoff` | number | 否 | 接触判据（埃），默认 4，范围 2.5–6 |
| `top` | integer | 否 | 每类差异最多列几条，默认 20 |

#### compare_computations

这两份计算结果能不能互相印证，还是只是同一来源换了说法？

**输入：** sources 必填，填两个及以上计算产物 handle，逗号分隔；focus 选 ranking、binding_mode、affinity、interaction 或 protocol。

**输出：** 来源关系、候选覆盖、名次一致性与质量摘要，登记成 artifact。

**边界：** 只比较、不合并分数；不同受体或不同协议的原始分数不并列；名次一致不等于机制证据；单路结果也可以交付。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `sources` | string | 是 | 两个及以上计算产物 handle，逗号分隔，例如 artifact#4,artifact#5 |
| `focus` | string | 否 | 可选值：`binding_mode` / `ranking` / `affinity` / `interaction` / `protocol`。这次比较最关心的问题，默认 ranking |
| `question` | string | 否 | 要回答的具体问题，可选，最多 500 字符 |
| `top` | integer | 否 | 每类最多列几条，默认 20，上限 50 |

#### interaction_knowledge

这一批位姿或共晶配体里，哪些残基以什么方式反复参与？

**输入：** docking 填一份或多份对接产物；cocrystal 填带 ligand.pdb 的受体；molecules 只筛对接 id；cutoff 是接触判据；top 控制文本行数。

**输出：** 按证据类别与受体分组的残基覆盖率（结构、配体、骨架三种分母）、来源与最近距离，以及复合物 × 特征矩阵；登记为 interaction_knowledge 产物并返回 handle。

**边界：** 对接位姿标 prediction，共晶配体标 experimental_structure，两组不合并覆盖率；每个分子只取一条记录位姿；共同相互作用不等于结合机制或结合能贡献。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `docking` | ['string', 'array'] | 否 | 一份或多份对接产物 handle；与 cocrystal 至少给一个 |
| `cocrystal` | array[string] | 否 | 带共晶配体的受体 handle；从产物里的 ligand.pdb 提取相互作用 |
| `molecules` | array[string] | 否 | 只汇总这些对接分子 id；省略时汇总全部结果 |
| `cutoff` | number | 否 | 接触判据（埃），默认 4，范围 2.5–6 |
| `top` | integer | 否 | 文本最多列几条，默认 30，上限 100 |
| `name` | string | 否 | 可选显示名，不影响产物复用 |

### 2.24 `admet` 类药性（1 个）

#### predict_admet

这批分子的类药性指标是多少？

**输入：** ligands 填配体集；endpoints 选要算的项，默认全算。

**输出：** 状态 admet 的配体集，原有 id 与 SMILES 不变，多出几列数值。

**边界：** 只做规则层，每个数都能追到公式；hPPB 与 CYP 抑制明确不支持，宁可说没有也不编一个数；解析失败的分子该行留空。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ligands` | string | 是 | 配体集 handle |
| `endpoints` | string | 否 | 算哪些端点，逗号分隔，默认 solubility,veber,bbb；可选 solubility, veber, bbb, cyp |
| `name` | string | 否 | 显示名，只影响产物目录名 |

### 2.25 `sar` 构效关系（2 个）

#### sar

这批分子能分成哪些骨架组、共有的子结构是什么，哪些只差一处基团，或者这个骨架还能怎么改？

**输入：** action=groups 填 source（候选表或配体集），可选 level、min_size；action=mcs 填 source，可选 min_atoms、timeout；action=pairs 填 source（带分数的候选表），可选 max_cut、min_delta；action=enumerate 填 scaffold（groups 的产物）与 group，可选 max、max_mw、max_logp。

**输出：** groups 给每组的分子数与代表分子；mcs 给共同子结构与覆盖不到的分子及原因；pairs 给匹配分子对与两侧分数差；enumerate 给新配体集，可直接进 prepare_ligands。

**边界：** 这是二维骨架，三维形状用 pose；pairs 只做单侧切分；只有用户要新分子时才用 enumerate，枚举结果没有算过活性，只是结构上成立。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`groups` / `mcs` / `pairs` / `enumerate`。groups 骨架分组；mcs 共同子结构；pairs 匹配分子对；enumerate 枚举类似物 |
| `source` | string | 否 | groups / mcs / pairs 的输入：候选表或配体集 handle |
| `level` | string | 否 | action=groups：murcko（默认，保留元素）/ generic（杂原子抹成碳） |
| `min_size` | integer | 否 | action=groups：小于它的组不单列，默认 2 |
| `min_atoms` | integer | 否 | action=mcs：共同子结构至少几个原子，默认 8 |
| `timeout` | integer | 否 | action=mcs：每次最多算几秒，默认 10 |
| `max_cut` | integer | 否 | action=pairs：单侧最多切几个键，默认 10（切得越多越慢） |
| `min_delta` | number | 否 | action=pairs：分数变化下限，默认 0.5 |
| `scaffold` | string | 否 | action=enumerate：groups 的产物 handle |
| `group` | integer | 否 | action=enumerate：用第几组（从 1 开始，对应 groups 返回的序号） |
| `max` | integer | 否 | action=enumerate：最多生成多少，默认 200，上限 2000 |
| `max_mw` | number | 否 | action=enumerate：分子量上限；不给则不筛 |
| `max_logp` | number | 否 | action=enumerate：logP 上限；不给则不筛 |
| `top` | integer | 否 | groups 默认 20、mcs 默认 10、pairs 默认 50，上限 200 |
| `name` | string | 否 | 显示名，只影响产物目录名 |

#### record_assay

用户测回来的这批数据怎么记，假设能不能结案？

**输入：** file 填实验数据 CSV（至少要有分子标识与数值两列）；campaign 与 assay 定这张表；batch 填这一批的配体集。

**输出：** 写进 runs/<campaign>/assay.csv；给了 hypothesis 就逐条比预期，返回达标、不达标与判不了各几条，并改假设状态。

**边界：** 同一个分子与测定的重复记录保留最新一条，旧值进 assay-history.csv；写盘是原子的，别的 campaign 一个字节都不动。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `file` | string | 是 | 实验数据 CSV 的路径 |
| `campaign` | string | 是 | 项目名，落 runs/<campaign>/ |
| `assay` | string | 是 | 测定类型，如 IC50 |
| `hypothesis` | string | 否 | 要结案的假设编号（hyp#1）。给了就按它的 expected 与这批实测比，自动改状态；不给只记数据 |
| `batch` | string | 否 | 这一批候选的 handle（pick_diverse 的产物，或候选表）。给了就算本批的账：实测几个、未测哪几个、达标几个、产出率多少 |

### 2.26 `pharmacophore` 药效团（1 个）

#### build_pharmacophore

这组已知活性分子或实验构象有哪些共同的特征点？

**输入：** actives 填活性配体集；或用 poses 填共晶/对接位姿来源对象数组（与 actives 二选一，至少 2 个）；给 docking 就用对接位姿，否则现场生成构象并叠到第一个分子；min_support 是共识阈值。

**输出：** 药效团产物，含疏水、氢键供体、氢键受体、芳香四类特征点；poses 路径记录叠合方式、变换与使用的构象。

**边界：** actives 少于 5 个可用分子直接拒绝；poses 允许 2 个以上并标样本警告；叠不上的分子会列出来，不静默丢掉；筛的时候不叠合，共识只用来定特征与距离。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `actives` | string | 否 | 参考活性集的 handle |
| `poses` | array[object] | 否 | 共晶或对接位姿来源对象数组，与 actives 二选一，至少 2 个 |
| `docking` | string | 否 | 可选：对接产物 handle，用它里面同名分子的位姿当 3D |
| `min_support` | number | 否 | 一个点至少要在多少比例的分子里出现，默认 0.6 |
| `tolerance` | number | 否 | 同类型特征聚类的距离上限（埃），默认 1.5 |
| `name` | string | 否 | 显示名，只影响产物目录名 |

### 2.27 `research` 研究对象与证据（3 个）

#### workspace

科研工作区里有哪些对象，一个对象怎么登记？

**输入：** action 选 register 或 list。register 要给 kind 与 key，可带 label、source、refs；list 可只列某一类，默认不含已停用的对象。

**输出：** register 回对象 ID 与版本，同一个身份键再登记一次是更新；list 回总数、每类几个与逐条对象，超过 limit 时写明还剩多少。

**边界：** 大文件不要放进来，只记 handle 或路径；证据走 add_evidence，它还要定等级，登记之后不能改。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `action` | string | 是 | 可选值：`register` / `list`。register 登记一个对象；list 看工作区里有哪些 |
| `kind` | string | 否 | 可选值：`target` / `structure` / `pocket` / `ligand` / `pose` / `score` / `evidence` / `hypothesis` / `report`。对象类别 |
| `key` | string | 否 | register 必填：PDB 编号 / UniProt 登录号 / ChEMBL 编号 / 受体 handle 加口袋序号 / 由输入拼出的位姿键 |
| `label` | string | 否 | 一句话名称，例如「EGFR 激酶域」 |
| `source` | string | 否 | 谁产出的：工具名、数据库或文献出处 |
| `refs` | array[string] | 否 | 指向的登记表 handle 或 runs/ 下的路径 |
| `include_retired` | boolean | 否 | list 时连已经停用的对象一起列，默认不列 |
| `limit` | integer | 否 | list 时最多列多少条，默认 40 |

#### add_evidence

这条材料算不算证据，它支持或反驳哪条假设？

**输入：** evidence_class 与 key 必填；supports 与 refutes 填假设编号。

**输出：** 一条证据，等级从强到弱共七种，登记之后不能改。

**边界：** 实测活性、实验结构、用户数据必须带至少一个引用；没有出处的实测结果与模型编的预测在文字上分不出来；假设写 hyp#1 或 hypothesis:<键> 都认。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `evidence_class` | string | 是 | 可选值：`experimental_activity` / `experimental_structure` / `database` / `literature` / `user_data` / `prediction` / `inference`。证据类别，从强到弱：experimental_activity、experimental_structure、database、literature、user_data、prediction、inference。只有前两类能让假设结案 |
| `key` | string | 是 | 身份键：文献用 DOI/PMID，活性用「分子@靶点@测定方式」，预测用产物 handle |
| `source` | string | 是 | 出处：数据库、文献、工具或用户 |
| `label` | string | 否 | 一句话说明这条证据说了什么 |
| `refs` | array[string] | 否 | 编号、handle 或文件路径 |
| `supports` | array[string] | 否 | 支持的假设编号，例如 ["hyp#1"] |
| `refutes` | array[string] | 否 | 反驳的假设编号 |

#### review_hypothesis

这条假设现在站不站得住？

**输入：** hypothesis 是假设编号；apply=true 才写回状态。

**输出：** 支持、削弱、需要修正、暂缓、否定之一，并摆出支持与反证；每次评审产出一份 hypothesis_review 产物并返回 handle。

**边界：** 只有实验级证据能改假设状态，预测与推断只记录；找不到编号不新建；证据不足时建议暂缓并说明缺什么。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `hypothesis` | string | 是 | 假设编号，例如 hyp#1 或 hypothesis:selectivity-hinge |
| `apply` | boolean | 否 | 是否把意见写回任务状态里的假设，默认 false（只看不改） |

### 2.28 `dossier` 调研档案（1 个）

#### submit_dossier

调研做完了，把结论、靶点、口袋、配体与证据整理成一份结构化档案？

**输入：** question、targets 必填；pocket_overview 在涉及口袋时填写；pockets 的 ref 必须是工作区里的证据支持口袋，prior_pockets 只能记模型推断，ligands 的 ref 必须是登记表里的配体集；ligand_space 可选，写配体空间假设与建议。

**输出：** 内容寻址的 research_dossier artifact，并挂到靶点、口袋与报告对象上。

**边界：** handle 不存在、证据类别不认识或字段缺失时直接失败，不写半份文件；模型推断只能进 prior_pockets，不能混进证据支持的口袋；没有已登记口袋时 pockets 传空数组。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | integer | 是 | 可选值：`1`。 |
| `question` | string | 是 | 这次调研要回答的问题 |
| `pocket_overview` | string | 否 | 口袋层面的总体结论；涉及口袋时填写，纯靶点身份可以留空 |
| `scope` | string | 否 | 可选值：`target` / `pocket`。档案覆盖靶点层级还是口袋层级，默认 target |
| `targets` | array[['string', 'object']] | 是 | 至少一条。可以给 UniProt 字符串，或 {ref/uniprot, name, role, evidence_class, note}；ref 必须是已有 target 对象 |
| `pockets` | array[object] | 是 | 只收已登记的 pocket 对象，没有就传空数组；research 不登记正式口袋。每条 {ref, artifact_ref, evidence_class, note}，evidence_class 不能是 inference |
| `prior_pockets` | array[object] | 是 | 模型推断的口袋，每条必填 name、confidence（high/medium/low）、evidence_class=inference、artifact_ref（pocket_intel 产物）、key_residues（数组，至多 20 条，可照抄口袋情报）；其余字段可选 |
| `ligands` | array[object] | 是 | 已知活性配体集。每条 {ref, pocket_ref, evidence_class, note}：ref 是 ligandset，evidence_class 必填，pocket_ref 可选且必须是已登记 pocket |
| `ligand_space` | object | 否 | 可选：配体空间假设。candidate_space 写候选空间，rationale 写依据，evidence_refs 收 handle 或对象 ID，limitations 写局限，suggested_strategy 只是建议，不决定最终策略 |
| `binding_notes` | array[object] | 否 | 可选：已知配体的结合记录。每条含 pocket_ref、ligand_ref、evidence_class、note、refs；refs 收 handle、对象 ID 或命名空间编号 |
| `conclusions` | array[string] | 是 | 结论，一条一句 |
| `evidence_refs` | array[string] | 是 | 证据引用：handle、工作区对象 ID 或文献编号 |
| `limitations` | array[string] | 是 | 这次调研的局限 |
| `unresolved_questions` | array[string] | 是 | 还没解决的问题 |

### 2.29 `mechanism_report` 机制报告（2 个）

#### submit_mechanism_report

机制分析做完了，结合模式、相互作用、功能解释与选择性要怎样整理成一份可追溯的报告？

**输入：** question、claim_scope、mechanism_level、subjects、observations、proposed_hypotheses、selectivity、conclusions、unexplained、evidence_refs、limitations；conclusions 每条带 grade 与 evidence_refs；验证计划只写实验组织与读出，预期与否证条件留给假设。

**输出：** 内容寻址的 mechanism_report artifact，带正式假设引用与提案清单；schema_version=2 可带 reference_binding_mode 与 binding_mode_comparison。

**边界：** 不修改正式假设状态；提案不是结论，必须由主控用 adopt_hypothesis 导入；functional 结论要有实验或文献观察；computed 与 experimental 分开写；字段缺失或证据失效时整份不写；先用 validate_mechanism_report 自检可提前看到问题。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | integer | 是 | 可选值：`1` / `2`。1 基础报告；2 可带参考结合模式或结合模式比较块 |
| `reference_binding_mode` | object | 否 | 参考结合模式：靶点、口袋、实验复合物与模式特征 |
| `binding_mode_comparison` | object | 否 | 候选构象与参考结合模式的比较结论 |
| `question` | string | 是 | 这份报告回答的问题 |
| `claim_scope` | string | 是 | 可选值：`binding` / `functional`。binding 只解释结合，functional 要解释功能后果 |
| `mechanism_level` | string | 是 | 可选值：`site` / `pose` / `interaction` / `functional`。site 位点 / pose 构象 / interaction 相互作用 / functional 功能 |
| `subjects` | array[object] | 是 | 分析对象；molecule.source 写 ligandset#N、artifact#N 或 ligand:对象 ID |
| `observations` | array[object] | 是 | 逐条观察；除 inference 外都要有 evidence_refs |
| `proposed_hypotheses` | array[object] | 是 | 新假设提案；expected 要有数值、阈值或对照，写 rivals 就要写 discriminator；修订已有假设时用 revision_of 指向原编号，原假设保留 |
| `competing_explanations` | array[object] | 是 | 竞争解释；hypothesis_refs 指正式假设，proposal_refs 指本报告提案 |
| `selectivity` | object | 是 |  |
| `validation_plan` | array[object] | 是 | 实验组织与读出；指向正式假设或待导入提案，不重复写预期 |
| `conclusions` | array[object] | 是 | 结论逐条标 grade；没有证据的只能写 inferred 或 unresolved |
| `unexplained` | array[string] | 是 | 现有证据解释不了的问题 |
| `evidence_refs` | array[string] | 是 | 整份报告的证据引用 |
| `limitations` | array[string] | 是 | 方法与数据局限 |

#### validate_mechanism_report

提交前想确认机制报告能不能通过校验，又不想留下半份产物？

**输入：** report，结构与 submit_mechanism_report 的参数相同。

**输出：** 通过时列出解析后的对象、提案与证据引用，不通过时逐条给出路径、错误码与修法。

**边界：** 只读校验，不写报告、不登记对象、不改正式假设；校验通过后仍要用 submit_mechanism_report 正式提交。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `report` | object | 是 | 与 submit_mechanism_report 相同的报告对象，字段名与结构不要改 |

### 2.30 `candidate_evaluation` 候选决策报告（1 个）

#### submit_candidate_evaluation

已有候选结果怎么整理成一份能支持研究决策的报告？

**输入：** candidates_source 填候选表 handle；criteria 写评价维度与方向；evaluations 逐候选写用途、档位、各维度评价与建议动作。sources 可选，分别填 ADMET、相互作用、构象比较、计算比较、Pareto 与机制报告产物。

**输出：** candidate_evaluation 产物，完整记录写入 artifact，返回摘要。

**边界：** 只读取并校验已有产物，不重新计算评分，不生成综合分。某一维度质量 fail 只让该维度不可用，不自动排除候选；缺少维度写信息缺口，不当成负面证据，也不补零。建议排除必须写理由；建议探针必须带假设与预期读出。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `candidates_source` | string | 是 | 候选表 artifact handle，例如 artifact#7 |
| `question` | string | 是 | 这批候选要回答的研究问题 |
| `criteria` | array[object] | 是 | 评价维度与方向；direction 默认 qualitative |
| `evaluations` | array[object] | 是 |  |
| `sources` | object | 否 | 可选的补充产物 handle |
| `next_steps` | array[string] | 否 | 下一步实验或计算建议 |
| `limitations` | array[string] | 否 | 方法与数据局限 |
| `name` | string | 否 | 显示名，只影响产物目录名 |

### 2.31 `reporting` 自由研究报告（3 个）

#### save_report

写完一份自由格式的研究报告后，怎样把它保存为可追溯的版本？

**输入：** title 是标题，content 是完整 Markdown 原文，references 是可选来源引用 handle 数组。

**输出：** 生成新的 research_report 产物与 handle；实际撰写会话、家族、角色、任务与时间由运行上下文登记，同名保存会产生新版本。

**边界：** 只收当前会话登记表里有效且可用的引用；正文为空或引用无效时整份不保存，不接受模型指定会话、角色或存储位置。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `title` | string | 是 | 报告标题，简短说明主题 |
| `content` | string | 是 | 完整 Markdown 原文；按原样保存，不在服务端套模板 |
| `references` | array[string] | 否 | 可选来源引用数组，每项写当前登记表里的 handle，例如 ["artifact#3"] |

#### read_report

一份已保存的报告，怎样按 handle 查看元数据并分页读取正文？

**输入：** handle 是报告产物编号；offset 为起始行号，从 1 数起；column 为起始行内字符位置，从 1 数起且默认 1；limit 为本页最多行数。

**输出：** 标题、编号、实际撰写会话、家族、角色、任务、时间与来源引用，随后是带行号的正文分页、下一段的行列位置与是否到末尾。

**边界：** 只能读取当前登记表里可用且完整的报告；失效、被替代或不在本会话的报告不能读取，不返回磁盘位置；单行超过本页输出上限时按行内位置续读并标明未展示全文。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `handle` | string | 是 | 报告产物的 handle，例如 artifact#4 |
| `offset` | integer | 否 | 从第几行开始读，从 1 数起；默认 1 |
| `column` | integer | 否 | 从该行第几个字符开始读，从 1 数起；默认 1；单行过长时填上一页下一页参数的 column |
| `limit` | integer | 否 | 本页最多读多少行，默认 200，上限 2000 |

#### search_reports

要在已保存的报告里按关键词找内容时，用哪一个入口？

**输入：** query 是必填的非空关键词；offset 为结果序号，从 1 数起；limit 是本页最多条数。

**输出：** 匹配报告的 handle、标题、作者角色、撰写会话、时间与内容片段，并给总数和下一段序号。

**边界：** 只搜当前会话登记表里可用且完整的报告，标题与正文都参与匹配且忽略大小写；空查询直接拒绝；结果按保存时间倒序、同时间按编号倒序；条数默认 5、上限 50，单页受输出预算限制可能少于 limit；片段不代替全文，完整正文用 read_report。

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` | string | 是 | 关键词，在报告标题与正文里匹配，忽略大小写 |
| `offset` | integer | 否 | 结果从第几条开始看，从 1 数起；默认 1 |
| `limit` | integer | 否 | 本页最多几条，默认 5，上限 50 |

---

## 3. 速查

### 3.1 模块与数量

| 模块 | 工具数 | 工具 |
|---|---|---|
| `listing` | 2 | `registry`、`switch_receptor` |
| `artifacts` | 4 | `invalidate_artifact`、`supersede_artifact`、`archive_artifact`、`revalidate_artifact` |
| `uniprot` | 1 | `target_lookup` |
| `rsearch` | 1 | `search_pdb` |
| `structure` | 3 | `load_structure`、`assess_structure`、`align_structures` |
| `pockets` | 2 | `detect_pockets`、`define_pocket` |
| `script_artifact` | 1 | `register_artifact` |
| `pocket_intel` | 1 | `search_pocket_information` |
| `pocketcmp` | 1 | `compare_pockets` |
| `chembl` | 1 | `chembl` |
| `pubchem` | 1 | `pubchem` |
| `opentargets` | 1 | `target_profile` |
| `literature` | 1 | `literature` |
| `corpus` | 1 | `corpus` |
| `websearch` | 1 | `web` |
| `receptor` | 1 | `prepare_receptor` |
| `ligand` | 6 | `import_ligandset`、`ingest_ligand_directory`、`prepare_ligands`、`curate_ligands`、`build_reference_set`、`align_ligands` |
| `screen` | 1 | `screen` |
| `docking` | 1 | `dock` |
| `jobs` | 1 | `job` |
| `finetune` | 1 | `fit_affinity` |
| `affinity` | 1 | `score_affinity` |
| `analysis` | 10 | `rank_candidates`、`annotate_candidates`、`pareto_front`、`pose`、`pose_geometry`、`efficiency_profile`、`validate_docking`、`compare_poses`、`compare_computations`、`interaction_knowledge` |
| `admet` | 1 | `predict_admet` |
| `sar` | 2 | `sar`、`record_assay` |
| `pharmacophore` | 1 | `build_pharmacophore` |
| `research` | 3 | `workspace`、`add_evidence`、`review_hypothesis` |
| `dossier` | 1 | `submit_dossier` |
| `mechanism_report` | 2 | `submit_mechanism_report`、`validate_mechanism_report` |
| `candidate_evaluation` | 1 | `submit_candidate_evaluation` |
| `reporting` | 3 | `save_report`、`read_report`、`search_reports` |

常驻 22 个，领域 58 个，合计 80 个。

### 3.2 按任务找工具

| 你要做什么 | 先看这几个 |
|---|---|
| 查靶点是谁、有哪些结构 | `target_lookup`、`target_profile`、`search_pdb`、`survey_structures`、`literature` |
| 找口袋、比两个口袋 | `detect_pockets`、`define_pocket`、`compare_pockets` |
| 准备受体与配体 | `prepare_receptor`、`import_ligandset`、`prepare_ligands`、`curate_ligands` |
| 从库里挑一批候选 | `chembl`、`pubchem`、`screen`、`build_reference_set` |
| 对接与打分 | `dock`、`validate_docking`、`rank_candidates`、`rank_candidates(with_controls=true)` |
| 比较两路计算 | `compare_computations` |
| 候选用途与非支配筛选 | `annotate_candidates`、`pareto_front` |
| 记录筛选策略 | `record_screening_plan` |
| 记录研究方向变化或终止 | `record_research_decision` |
| 看位姿对不对 | `pose`（action=contacts / alternatives / coverage / hydrophobic）、`compare_poses` |
| 亲和力 | `fit_affinity`（先微调）、`score_affinity`（再打分） |
| 构效关系 | `sar`、`record_assay` |
| 假设与证据 | `workspace`、`add_evidence`、`review_hypothesis`、`hypothesis` |
| 机制报告与提案 | `submit_mechanism_report`、`adopt_hypothesis` |
| 保存、读取与搜索自由报告 | `save_report`、`read_report`、`search_reports` |
| 画图与交付 | `write_run`、`open_viewer`、`record_view_page` |

### 3.3 参数里的常见约定

- **handle 的前缀**：`receptor#` 受体、`ligandset#` 配体集、`artifact#` 其余产物（口袋、位姿、分数表、报告）。编号只在本次会话有效，跨会话要重新登记。
- **`confirm`**：写盘动作的预演开关。不带只报影响范围，带 `true` 才执行；`dispatch_campaign` 不使用 `confirm` 或 `preview`，当前接口只有 `agent`、`task`、`inputs`、`requested_outputs`。
- **分数方向**：`dock` 的分数越低越好（负得越多越好）；`score_affinity` 给的是 pK，越高越好。两者不可比较，也不能混在一张表里排序。
- **`top` 与 `limit`**：都是截断条数，默认值与上限写在各自的参数说明里；返回值末尾会写「还有多少条没显示」。
- **`name`**：只影响产物目录名与显示，不参与计算，也不要拿它当编号。
