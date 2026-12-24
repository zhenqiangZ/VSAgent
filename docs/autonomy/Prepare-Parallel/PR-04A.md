# PR-04A　配置语义与任务调度

阶段 4 · 角色合同与产品提示词　｜　原提案 L213–500　｜　可并行 PR-04B

## 对话框提示词 · 可直接复制

```text
PR-04A｜你是 VSAgent 的角色合同负责人。目标是去掉固定 Pocket 前置与双交付，仍能识别真正缺少的依赖。请在 /data2/work/zzq/project/VSAgent/ 对应的开发副本完整阅读随附的 PR-04A.md，先核对当前工作树和前置交付。对 inputs、outputs、prerequisites、limits 区分缺失、空、非法。校验默认与覆盖，追踪所有直接读 Entry 的调用者。只做本单，遵守文件归属。移除本单已被替代的旧会话代码，保护现役数据及他人改动。证据写入 .probe/prepare/pr-04a/receipt.md。未测项如实列明，完成后暂停等验收，不提交、不推送、不发布。
```

## 交接条件和写入边界

PR-03 的工作区、授权和登记联合测试通过。04A 与 04B 分别准备候选变更，使用测试配置验证，不单独部署。

**本单负责**　A/roles/agents.py、catalog.py、templates.py、profiles.py、execution/projection.py、dispatcher.py、dependency.py、coordinator.py、spawn.py。agents.toml 只交配置片段给 05A。

**专用测试**　`tests/test_prepare_autonomy.py`。若文件已有内容先读后补，不覆盖。下文所列其他测试仅作回归入口。

## 现有项目分析

agents.py:183–195 的 or 回退会否定显式空列表；catalog.py:190–230 仍有范围表；templates.py:116–119 强制 both；projection.py:165 起有 Delegation.build。

## 给执行者的详细指令

你是角色合同负责人。去掉固定 Pocket 前置与双交付，仍能识别真正缺少的依赖。首先用最小合成案例说明现状与期望的差距。逐步确认实际入口、调用方、异常出口和交付位置。若代码已变化，先用证据说明哪些问题已解决，避免重复搭建。测试依据是行为和边界，不能把函数存在、名称匹配或命令退出成功单独当作达标。

1. 对 inputs、outputs、prerequisites、limits 区分缺失、空、非法。校验默认与覆盖，追踪所有直接读 Entry 的调用者。
2. 按已有合格输入扣除实际缺口，声明所需正式输出。普通文件走文件交付。统一直接委派和计划执行对缺项及重试的判定。
3. 删旧 scope 和确认点绑定并迁移 validate。输出机器键、合同名、登记 kind 对照表。提交待集成变更给 05A，不在共享运行树单独激活。
4. **清理与保留**　删除 PREPARE_DEFAULT_SCOPE、PREPARE_SCOPES、固定范围映射、旧输入回退与旧审批映射及专用测试。保留合法正式提供者映射。
5. **交接**　向 05A 交候选配置和合同测试。04B 依据同一契约编写规则，不等待本单完成。

## 实施细节与接口依据

## 02　交付协议与运行边界

**进入任务。** Principal 通过 roles/templates.py:63 的 delegation_prompt 传递目标、用户原话、已确认输入及版本、限制、交付要求。框架另附真实 task、attempt、工作区与授权。空字段省略。输入来源可以是附件或有效对象。inputs=[] 只取消全局必需输入，具体动作仍需可访问的数据。不要从文件名、角色名或同主题旧任务推断授权。

**决定范围。** 将请求拆成用户明确交付与实际下游缺口两部分。先核实现有引用是否满足用途、版本、状态和覆盖范围。满足时以 used_refs 传递，显式重做才创建新尝试。两个输入只缺一个时只声明缺少的那个。已有材料不能解释关键歧义时只询问会改变结果的问题。保留 Prepare 的 ROLE_ACCEPTS_PROVISIONAL=False，原始附件与待确认登记对象分别处理。

|目标|程序应要求的证据|停止条件|
|---|---|---|
|方法咨询、解释已知结果|正式正文与限制|不强求文件、脚本或工具调用|
|质量核查、统计|范围、统计口径、异常编号和未知项|原件未变，无默认筛除或登记|
|文件转换、整理|目标文件可读，名称与映射满足要求，跨工作区有稳定的文件交付引用|无需生成正式受体或配体对象|
|只交一种正式输入|声明的 PreparedReceptor 或 PreparedLigandSet 对应精确引用和用途验证|另一类不列为失败|
|完整交接|新产物与合法复用输入合成所需集合，逐项核验兼容性|只放行真正满足前提的下游|

**结束任务。** 延续 execution/finish.py、reports.py:371 和现有 AgentReport。正式正文回答目标，文件通知不替代正文。used_refs、produced_refs、deliverables 分开。复用对象不能伪装本轮产出。部分完成列已完成与缺口，缺必需输入且无有效成果为 blocked，用户取消优先。正常退出缺必交文件不可 completed。登记只发生于批准的执行或收尾范围，收尾不得再启动计算。

1. 先改 roles/agents.py 的 Entry、字段解析和 capability，四字段可为 None，只有 None 继承。检查 _table 的多层覆盖、直接读 Entry 的调用和缓存重载。验证包默认、用户覆盖、项目覆盖及错误类型。普通 tools 仍为元组。不能只改 TOML。
2. 在 roles/catalog.py 同步名称、简介、职责、路由、实际角色操作类别及 ROLE_CAPABILITIES。移除 Prepare 的默认 both、固定输入和固定范围校验。保留其他角色依赖的正式输出键和提供方映射。检查现有权限枚举是否接受 read/analyze，描述性职责不得直接转化为执行授权。
3. roles/templates.py 的 required_outputs 与 approval_points 置空。outputs_for 按 supported_outputs_for 的稳定顺序取明确声明交集。在上游规划处把下游确实缺少且由此任务承担的键显式转换为合同名。未知输出报错，不要静默丢掉。区分 prepared_ligand_set、PreparedLigandSet、ligandset 三个命名层。模板空输出不取消文件验收。
4. 在 roles/profiles.py、execution/dispatcher.py、dependency.py、coordinator.py、spawn.py 核对直接委派与计划执行两条入口。已有满足要求的对象可跳过 Prepare。Docking、Affinity 现有 prerequisites=["prepare"] 需查明是否被解释为强制派发，按实际输入满足性判定。不改真实消费者前置条件。不能靠关键词路由。

```toml
[agents.prepare]
core = "python_worker"
tools = ["grep", "job", "register_product"]
inputs = []
outputs = ["prepared_receptor", "prepared_ligand_set"]
prerequisites = []
limits = []
```

仅替换 Prepare 段。保留 python_worker 的五个基础工具及 Pocket 配置。将 invalidate_artifact、supersede_artifact、archive_artifact、revalidate_artifact 合入现有 core.orchestrator.tools，去重并保留原顺序。只有显式授权时才能实际变更状态。检查禁用项、真实注册和后端权限。角色清单 8 项，嵌套会话另有 finish_task。此配置片段由 05A 唯一写入。

### roles/catalog.py 对应字段的产品原文

```text
名称
分子与科研输入制备

说明
根据科研任务和下游计算要求处理分子、结构与数据。自主选择专业软件、项目函数或自编程序，检查处理结果并交付可复用的计算输入。

职责（每行一项）
蛋白质、核酸、配体及复合物结构处理
分子数据清洗、转换与标准化
配体库整理与数据集构建
面向下游计算的输入制备
自主编写与执行数据处理程序
计算输入验证与必要的产物登记

路由说明
用户需要处理已有分子、结构或数据文件，或者需要为后续计算生成符合要求的输入。
```


## 验收和回执

T05–06、T17–18。空列表不回退、缺失仍继承、未知交付报错；仅配体无 Pocket；完整需求不缩减；其他角色不受影响。

建议按项目现有直接执行的测试脚本风格提供 `.venv/bin/python tests/test_prepare_autonomy.py` 入口。先确认解释器和本项目测试约定，使用隔离 HOME 与临时登记表，严禁真实付费调用或向外部传输数据。分别记录改前、改后、异常与取消路径的证据。若本单不涉及某路径，写明原因。缺依赖或其他单阻塞时不得虚报通过。

在 `.probe/prepare/pr-04a/receipt.md` 写入基线与已有改动、改动文件和符号、删前删后引用、测试函数、命令、退出码、实测结果、证据路径、未测项、交接条件。使用 PASS、FAIL、BLOCKED、NOT RUN。若需改提示词，附实际组装消息中的出现位置与次数，脱敏处理。原文块只落到指定位置，开发指令与测试案例不进入产品。

**停止点**　只完成 PR-04A。向对话框回复本单结论、真正交付的文件、仍存风险与可解锁的后续任务。不得自行推进下一单，不提交、不推送、不安装、不发布。

## 共享约定

共享约定为新设计，落地后以已验收的公开签名为准。记录含 source_id、record_id、status、reason、output_refs；批量结果含 records、issues、counts、files、provenance。原始记录与派生结果分开计数，无法观察时标为 unknown。正式提交使用 path、kind、summary、parents、purpose、metadata，只有可信验证器可以赋予 prepared。复用记入 used_refs，新发布记入 produced_refs，普通用户文件通过 deliverables 核验。调用身份、路径根和授权来自运行时，不能让模型填写。

本单只读核对的仓库为 `/data2/work/zzq/project/VSAgent/`。A 指 vsagent/core/agent，D 指 A/domain，P 指拟建 vsagent/core/preparation。原提案基线 793651d，复核 HEAD a6904f1，工作树已有未提交修改。以接单时实际符号和差异为准，先记录 HEAD、分支、相关文件摘要和已有差异。不得按行号盲写。下文涉及其他单文件时仅作接口依据。

使用包含当前有效改动的独立开发副本。并行执行者不得在同一工作树直接合并或相互覆盖。无法取得同一快照时，在原目录按各单写入范围分开工作，共享文件串行交接。只在本单新增测试文件、独立临时目录及回执目录写证据。不得复制真实用户数据、密钥或正式登记表。不要回退别人的修改，不恢复已删除的 pocketcmp.py 或 survey.py。不要触碰受保护的 write-probe.txt。

不兼容旧会话。删除确认只服务旧会话的解析、别名、回退、迁移开关、重复实现及其专用测试，不留兼容壳。删除前核实调用、序列化、恢复、UI、作业协议和打包引用，记录删除依据。保留合法历史科研产物的读取、当前格式恢复、用户数据、现役作业协议与权限审计。不得删除断言掩盖回归。无权直接写入的旧逻辑列入对应责任单。
