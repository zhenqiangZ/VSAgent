# PR-03A　统一登记和交付校验

阶段 3 · 登记、权限和预算　｜　原提案 L862–1020、1638–1656　｜　可并行 PR-03B

## 对话框提示词 · 可直接复制

```text
PR-03A｜你是 VSAgent 的产物及数据血缘负责人。目标是确保正式结果真实、可追溯且严格归属当前任务。请在 /data2/work/zzq/project/VSAgent/ 对应的开发副本完整阅读随附的 PR-03A.md，先核对当前工作树和前置交付。实现 RegisterProductTool 及可单测服务。取可信任务身份与获准路径，禁止通过 metadata 指定 stage、授权根或对象状态。目录逐项检查，以受控副本为验证对象。只做本单，遵守文件归属。移除本单已被替代的旧会话代码，保护现役数据及他人改动。证据写入 .probe/prepare/pr-03a/receipt.md。未测项如实列明，完成后暂停等验收，不提交、不推送、不发布。
```

## 交接条件和写入边界

PR-02 消费者与恢复测试通过。03A 和 03B 先交换登记请求、拒绝结果及路径校验接口，再并行实现，最后共同验证目录登记。

**本单负责**　D/registration.py、D/script_artifact.py 的共用复制服务、A/validators/output_contract.py、acceptance.py、A/execution/reports.py。

**专用测试**　`tests/test_product_registration.py`。若文件已有内容先读后补，不覆盖。下文所列其他测试仅作回归入口。

## 现有项目分析

D/ligand.py:1091–1114 未传 parents，3337、3691、4057 已传。D/receptor.py 的 _register_prepared 含同指纹重验逻辑。verify_handle 有 hit[-1] 通用路径。

## 给执行者的详细指令

你是产物及数据血缘负责人。确保正式结果真实、可追溯且严格归属当前任务。首先用最小合成案例说明现状与期望的差距。逐步确认实际入口、调用方、异常出口和交付位置。若代码已变化，先用证据说明哪些问题已解决，避免重复搭建。测试依据是行为和边界，不能把函数存在、名称匹配或命令退出成功单独当作达标。

1. 实现 RegisterProductTool 及可单测服务。取可信任务身份与获准路径，禁止通过 metadata 指定 stage、授权根或对象状态。目录逐项检查，以受控副本为验证对象。
2. 依据 02B 契约验证用途与来源。验证失败返回缺项。成功才持久化并登记。并发重复、登记失败、同指纹归档、待确认、空目录和文件被替换必须有独立测试。
3. 将本次声明引用传入正式验收。区分新产出与复用。普通文件独立验收，框架不得借用无关同类历史对象。提供权限检查接口给 03B；暂不注册到全局 MODULES。
4. **清理与保留**　删除 Prepare 正式路径中的最新同类对象猜测、隐式状态重验及旧会话别名。保留 Pocket register_artifact 当前行为及其他合同。
5. **交接**　提交工具 schema、权限目标、正式句柄和错误分类给 03B、04A、05A。

## 实施细节与接口依据

**接口。** D/registration.py 新建 RegisterProductTool，参数沿用原文 888–893。path、kind、summary 必填。parents 有科研来源时必填，纯附件记录受控输入标识与内容指纹。正式用途必须提供 purpose。metadata 仅接纳白名单描述项，拒绝模型指定 stage、状态、授权根、指纹和当前对象。artifact 可表达普通复用文件，原始结构不因 kind=receptor 自动成为 prepared。保留 Pocket 的 register_artifact，对 D/script_artifact.py:91–142 提取共用复制逻辑，避免两套文件发布策略。

1. 在可信框架中解析真实任务、尝试、批准范围和请求标识。检查普通文件或目录所有成员、清单相对路径及链接。限制目录大小、成员数和类型，拒绝越界或变化中的输入。用户原件只读。
2. 校验 parents 存在、可见、未失效并与本次输入相关。受体保留 source_handle 和实际使用的 pocket_handle。D/ligand.py:1105 补 parents，3337、3691、4057 已有来源的分支保留。没有父对象时记录附件来源，不造句柄。
3. 从本次工作区复制至受控暂存，针对副本检查结构、索引、覆盖率和下游要求。由适配器生成内部清单，不能根据文件名臆造缺失的身份或标签。普通文件可以交付，失败的正式验证返回缺项，不能静默降级为已完成。
4. 对稳定内容、规范参数、方法版本、来源与用途计算复用标识。命中时再验证状态、权限、覆盖和实际内容。已归档、待确认或失效项不能自动激活。D/receptor.py:1514 附近的自动 revalidate 与新职责冲突。并发重复登记只产生一个有效发布结果。
5. 先完成持久化再调用 SessionLedger.add，显式避免默认绑定或切换当前受体。失败只清理本次自建暂存，已发布副本与登记不一致时记录待恢复状态。返回 handle、实际用途、验证结论、复用标志和限制。工作目录清理后交付仍可读取。
6. validators/output_contract.py:277–346 对正式 Prepare 输出新增按精确 handle 的验证路径。核对本次声明或明确复用、对象类型、有效状态、用途、文件版本、来源及坐标参照。不要让全表已有同类项补足失败任务。同步 validators/acceptance.py、execution/reports.py 与 dispatcher 的父级结算。

|消费者|真实代码依据与兼容要求|
|---|---|
|D/docking.py:983–1029|受体检查 meta.stage、pdbqt_file 与适用搜索空间；配体检查条目和 manifest 双重 stage、有效 records 与可访问文件。沿用 D/ligand.py:48 的 ligands/ 相对路径，原文 979 的 pdbqt/ 仅为示意，不能再拼一层。|
|D/affinity.py:336–400|检查受体 pdb_file 与中心，以及模型接受的配体集或兼容对接结果。不能把 Docking 的格式要求套给全部消费者。|
|D/finetune.py:300,774,1282–1357|迁移 CSV_FILE 与依赖检查，保留显式兼容口袋与共晶参考两条路线。标签、单位、来源及坐标缺失分别报错。|
|D/screen.py:100–103,636–642,956,1320；admet.py:40,252；sar.py:1316；pharmacophore.py:782|迁移共享列、异常、manifest 与文件读取 API。产品目录解析集中实现。Analysis、Mechanism 分别做可读性和引用回归。|
|D/compatibility.py:180；D/receptor.py:1538–1553|保留状态、结构指纹、site/frame、box_file、pdb_file、pdbqt_file、ligand_file 和来源检查。清单保留 D/ligand.py:1013–1034 的 schema_version、engine、params_fingerprint、counts、records 等字段。|
### RegisterProductTool.description 原文

```text
将已经生成并检查过的文件或目录登记为可复用科研对象。提供实际路径、对象类型、内容摘要及已有输入来源。需要交给其他 Agent 使用时说明下游用途。系统核查文件、来源和适用性，计算指纹并返回正式引用或具体缺项。登记不会执行制备、切换当前对象、覆盖已有文件或替代旧产物。临时文件和无需复用的普通交付文件不必登记。path 的相对路径以任务 work/ 目录为根（不是任务根目录），建议直接写绝对路径。purpose 只写简短标识：receptor 用 prepared_receptor / raw_receptor；ligandset 用 prepared_ligand_set / ligand_set；artifact 用 file 等简短名，不能写整句描述。prepared_receptor 要登记产物目录：含 receptor.pdb、receptor.pdbqt、box.txt（可带 manifest.json、params.json、report.json），parents 带原始 receptor 句柄（有口袋时加实际使用的口袋句柄）；prepared_ligand_set 要登记含 manifest.json 的产物目录：manifest 有 kind=ligandset、stage=prepared、schema_version、engine、params、params_fingerprint、counts、records（status=ok 的记录带 pdbqt 相对路径），parents 带配体集句柄。
```


## 验收和回执

T09–14、T17、T19。未通过验证不发布，清理工作区后正式文件仍可读，二次登记不重复发布，取消时无虚假交付。

建议按项目现有直接执行的测试脚本风格提供 `.venv/bin/python tests/test_product_registration.py` 入口。先确认解释器和本项目测试约定，使用隔离 HOME 与临时登记表，严禁真实付费调用或向外部传输数据。分别记录改前、改后、异常与取消路径的证据。若本单不涉及某路径，写明原因。缺依赖或其他单阻塞时不得虚报通过。

在 `.probe/prepare/pr-03a/receipt.md` 写入基线与已有改动、改动文件和符号、删前删后引用、测试函数、命令、退出码、实测结果、证据路径、未测项、交接条件。使用 PASS、FAIL、BLOCKED、NOT RUN。若需改提示词，附实际组装消息中的出现位置与次数，脱敏处理。原文块只落到指定位置，开发指令与测试案例不进入产品。

**停止点**　只完成 PR-03A。向对话框回复本单结论、真正交付的文件、仍存风险与可解锁的后续任务。不得自行推进下一单，不提交、不推送、不安装、不发布。

## 共享约定

共享约定为新设计，落地后以已验收的公开签名为准。记录含 source_id、record_id、status、reason、output_refs；批量结果含 records、issues、counts、files、provenance。原始记录与派生结果分开计数，无法观察时标为 unknown。正式提交使用 path、kind、summary、parents、purpose、metadata，只有可信验证器可以赋予 prepared。复用记入 used_refs，新发布记入 produced_refs，普通用户文件通过 deliverables 核验。调用身份、路径根和授权来自运行时，不能让模型填写。

本单只读核对的仓库为 `/data2/work/zzq/project/VSAgent/`。A 指 vsagent/core/agent，D 指 A/domain，P 指拟建 vsagent/core/preparation。原提案基线 793651d，复核 HEAD a6904f1，工作树已有未提交修改。以接单时实际符号和差异为准，先记录 HEAD、分支、相关文件摘要和已有差异。不得按行号盲写。下文涉及其他单文件时仅作接口依据。

使用包含当前有效改动的独立开发副本。并行执行者不得在同一工作树直接合并或相互覆盖。无法取得同一快照时，在原目录按各单写入范围分开工作，共享文件串行交接。只在本单新增测试文件、独立临时目录及回执目录写证据。不得复制真实用户数据、密钥或正式登记表。不要回退别人的修改，不恢复已删除的 pocketcmp.py 或 survey.py。不要触碰受保护的 write-probe.txt。

不兼容旧会话。删除确认只服务旧会话的解析、别名、回退、迁移开关、重复实现及其专用测试，不留兼容壳。删除前核实调用、序列化、恢复、UI、作业协议和打包引用，记录删除依据。保留合法历史科研产物的读取、当前格式恢复、用户数据、现役作业协议与权限审计。不得删除断言掩盖回归。无权直接写入的旧逻辑列入对应责任单。
