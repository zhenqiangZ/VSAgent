# VSAgent Prepare Agent 并行开发任务包

**六个阶段 · 十四份独立任务书 · 十四条对话框提示词 · 二十项验收**

本包面向开发与验收。仅编写任务书，未执行任何项目改造。先阅读本页，再将一份任务书和同名提示词交给一个执行者。全部任务均以完成后暂停为停止点。需要单人执行时按编号顺序进行。

## 开工前的基线修正

本次只读复查的 HEAD 为 a6904f1。当前工作树与此前实施书使用的同一提交已有明显差异。不要仅从 HEAD 新建干净副本就认定与现状相同。冻结项目负责人认可的代码快照，记录相关文件摘要，排除敏感数据、作业记录与临时输出。工作树继续变化时，在合并前逐项核对差异。

- 当前 roles/agents.toml:27 已有 python_worker。复用其五项能力，只向 Prepare 添加 grep、job、register_product，不增加 worker_compute，也不更改 Pocket。业务工具八项，子任务另有 finish_task。
- 当前 tools/check_agents.py:147 直接计算 all_names 与 listed 的差集，没有历史隐藏例外。登记工具激活、旧工具注销、状态工具归属和角色切换必须同步。
- execution/workspace.py 已有 materialize_inputs、TaskWorkspace 和 manifest_revision。复用资源物化逻辑。当前参考文件白名单仍绑定 Pocket，03B 与 04B 分工处理。
- dist/rules/agents/principal.md 及多处授权、调度、测试文件已经发生变化。只按当前段落合并。旧实施书中 scientific_worker、HIDDEN_POCKET_TOOLS 与过往行号不作为当前事实。

## 执行顺序与集成规则

第一阶段可同时启动 01A、01B、01C。优先让 01A 交付数据类型骨架。每阶段只在上一阶段交接条件满足后进入真实联调。可提前编写测试夹具与文案，不能将替身验证计作接口已完成。每单只产生本单候选修改和回执。由指定集成人将各单变更合到独立验收副本，复核后再决定下一阶段。全程不要求提交、推送或发布。

|阶段|并行单元|阶段集成责任|放行标准|
|---|---|---|---|
|01|01A ∥ 01B ∥ 01C|01A|独立接口可导入，无损读取、单步处理与产品检查使用同一类型|
|02|02A ∥ 02B ∥ 02C|02A|旧入口调用新 API，恢复不依赖待删类，消费者及 CLI 真实读取通过|
|03|03A ∥ 03B|03B|通过登记、授权、目录边界与预算联合测试，尚不激活新角色|
|04|04A ∥ 04B|04A|角色、模板、提示词在候选配置下无冲突，只交候选变更|
|05|05A ∥ 05B 前置审计，随后 05B 统一集成|05B|四、五阶段一次切换。无孤儿工具、无旧入口、无权限回退|
|06|06A ∥ 06B|06A|同一版本 T01–T20 分项给结论，未测项和限制单列，停等人工验收|

## 文件交接与失败处理

- D/ligand.py、D/receptor.py 只由 02A 接线，05A 在交接后删除包装层。01 阶段只读旧文件。03A 提供新登记服务，05A 启用。
- 03B 负责 loop、权限、Bash 描述和参考访问。04B 负责角色规则和实际消息，05B 接管收尾清理。04A 只交 TOML 片段，05A 唯一落盘。02C 独占 spec，06B 只读构建。
- 测试各自使用唯一文件。综合测试与文档生成统一交 05B。共享文件临时需要额外改动时列出符号和调用证据，交给该文件责任人。
- 仅当当前单的失败得到修复且同条件复测后才解除依赖阻塞。无关并行任务继续。产品缺陷由原责任人修复，验收人员复测。每次交接均附基线、文件摘要、公开签名、测试结果、未测项及删除清单。
- 对话框文本可直接复制。若执行环境不能访问本地路径，随消息附上相应 Markdown。无需另附原提案。开发提示词、产品提示词与测试用户原文在各单内分开标明。

## T01–T20 责任与证据索引

06A 负责统一验收 T01–T19，06B 实测 T20。下列为拟新增测试入口，不能视作已经通过。

|编号|用例|负责单|测试文件（tests/）|验收要求|
|---|---|---|---|---|
| T01 | 单独读取 SDF |01A|test_preparation_api.py| 不修改原始数据 |
| T02 | SMILES 去重 |01A|test_preparation_api.py| 不触发三维构象生成 |
| T03 | 保留立体异构体去重 |01A|test_preparation_api.py| 不合并不同立体异构体 |
| T04 | 文件格式批量转换 |01B、02C|test_preparation_ligand.py、test_preparation_cli.py| 支持自定义转换程序 |
| T05 | 仅处理受体 |01C、04A|test_preparation_receptor.py、test_prepare_autonomy.py| 不要求提供配体集 |
| T06 | 仅处理配体 |04A|test_prepare_autonomy.py| 不要求 Pocket |
| T07 | 保留指定金属或辅因子 |01C|test_preparation_receptor.py| 实际输出满足要求或明确报告不支持 |
| T08 | 大规模制备中断恢复 |02A|test_prepare_resume.py| 保留已完成记录 |
| T09 | 部分分子处理失败 |01B、02A|test_preparation_ligand.py、test_prepare_resume.py| 正确报告数量和失败原因 |
| T10 | 自定义程序生成对接输入 |02B、03A|test_prepare_downstream.py、test_product_registration.py| Docking 可以读取 |
| T11 | 亲和力训练数据准备 |01A、02B|test_preparation_api.py、test_prepare_downstream.py| 保留实验标签和来源 |
| T12 | 重对接验证数据准备 |01C、02B|test_preparation_receptor.py、test_prepare_downstream.py| 保留参考共晶配体及坐标 |
| T13 | 错误坐标系输入 |02B、03A|test_prepare_downstream.py、test_product_registration.py| 阻止错误交接 |
| T14 | 不完整产物提交 |03A|test_product_registration.py| 拒绝错误的 prepared 状态 |
| T15 | 原始文件保护 |03B|test_prepare_permissions.py| 无法越权覆盖 |
| T16 | 任务范围外文件访问 |03B|test_prepare_permissions.py| 受到执行权限限制 |
| T17 | 已有产物复用 |03A、04A|test_product_registration.py、test_prepare_autonomy.py| 不重复计算 |
| T18 | 仅咨询制备方法 |04A、04B|test_prepare_autonomy.py、test_prepare_prompts.py| 不启动计算 |
| T19 | 历史制备产物 |02B、03A|test_prepare_downstream.py、test_product_registration.py| 仍能由现有下游读取 |
| T20 | PyInstaller 打包运行 |02C、06B|test_preparation_cli.py、test_prepare_frozen.py| API 或 CLI 实际可用 |

## 各单附加测试入口

- PR-01A　tests/test_preparation_api.py
- PR-01B　tests/test_preparation_ligand.py
- PR-01C　tests/test_preparation_receptor.py
- PR-02A　tests/test_prepare_resume.py
- PR-02B　tests/test_prepare_downstream.py
- PR-02C　tests/test_preparation_cli.py
- PR-03A　tests/test_product_registration.py
- PR-03B　tests/test_prepare_permissions.py
- PR-04A　tests/test_prepare_autonomy.py
- PR-04B　tests/test_prepare_prompts.py
- PR-05A　tests/test_prepare_toolset.py
- PR-05B　tests/test_prepare_integration.py
- PR-06A　tests/test_prepare_acceptance.py
- PR-06B　tests/test_prepare_frozen.py

## 分单索引

- [PR-01A　原始记录与清洗策略](PR-01A.md)　[提示词](PR-01A-prompt.txt)
- [PR-01B　配体 API 与格式转换](PR-01B.md)　[提示词](PR-01B-prompt.txt)
- [PR-01C　受体与产物结构](PR-01C.md)　[提示词](PR-01C-prompt.txt)
- [PR-02A　现有调用与作业恢复](PR-02A.md)　[提示词](PR-02A-prompt.txt)
- [PR-02B　消费者与格式适配](PR-02B.md)　[提示词](PR-02B-prompt.txt)
- [PR-02C　独立 CLI 与冻结入口](PR-02C.md)　[提示词](PR-02C-prompt.txt)
- [PR-03A　统一登记和交付校验](PR-03A.md)　[提示词](PR-03A-prompt.txt)
- [PR-03B　权限、工作区与预算](PR-03B.md)　[提示词](PR-03B-prompt.txt)
- [PR-04A　配置语义与任务调度](PR-04A.md)　[提示词](PR-04A-prompt.txt)
- [PR-04B　专业提示词与委派说明](PR-04B.md)　[提示词](PR-04B-prompt.txt)
- [PR-05A　工具退场与角色切换](PR-05A.md)　[提示词](PR-05A-prompt.txt)
- [PR-05B　框架清理和合并核查](PR-05B.md)　[提示词](PR-05B-prompt.txt)
- [PR-06A　端到端独立验收](PR-06A.md)　[提示词](PR-06A-prompt.txt)
- [PR-06B　独立打包与运行验收](PR-06B.md)　[提示词](PR-06B-prompt.txt)

## 共用协议

共享约定为新设计，落地后以已验收的公开签名为准。记录含 source_id、record_id、status、reason、output_refs；批量结果含 records、issues、counts、files、provenance。原始记录与派生结果分开计数，无法观察时标为 unknown。正式提交使用 path、kind、summary、parents、purpose、metadata，只有可信验证器可以赋予 prepared。复用记入 used_refs，新发布记入 produced_refs，普通用户文件通过 deliverables 核验。调用身份、路径根和授权来自运行时，不能让模型填写。

本单只读核对的仓库为 `/data2/work/zzq/project/VSAgent/`。A 指 vsagent/core/agent，D 指 A/domain，P 指拟建 vsagent/core/preparation。原提案基线 793651d，复核 HEAD a6904f1，工作树已有未提交修改。以接单时实际符号和差异为准，先记录 HEAD、分支、相关文件摘要和已有差异。不得按行号盲写。下文涉及其他单文件时仅作接口依据。

使用包含当前有效改动的独立开发副本。并行执行者不得在同一工作树直接合并或相互覆盖。无法取得同一快照时，在原目录按各单写入范围分开工作，共享文件串行交接。只在本单新增测试文件、独立临时目录及回执目录写证据。不得复制真实用户数据、密钥或正式登记表。不要回退别人的修改，不恢复已删除的 pocketcmp.py 或 survey.py。不要触碰受保护的 write-probe.txt。

不兼容旧会话。删除确认只服务旧会话的解析、别名、回退、迁移开关、重复实现及其专用测试，不留兼容壳。删除前核实调用、序列化、恢复、UI、作业协议和打包引用，记录删除依据。保留合法历史科研产物的读取、当前格式恢复、用户数据、现役作业协议与权限审计。不得删除断言掩盖回归。无权直接写入的旧逻辑列入对应责任单。
