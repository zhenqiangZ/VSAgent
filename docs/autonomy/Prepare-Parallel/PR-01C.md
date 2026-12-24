# PR-01C　受体与产物结构

阶段 1 · 独立计算接口　｜　原提案 L562–612、951–992　｜　可并行 PR-01A、PR-01B

## 对话框提示词 · 可直接复制

```text
PR-01C｜你是 VSAgent 的结构文件及产品格式负责人。目标是把结构处理、质量判断、文件落盘和正式登记解耦。请在 /data2/work/zzq/project/VSAgent/ 对应的开发副本完整阅读随附的 PR-01C.md，先核对当前工作树和前置交付。将结构读入放在 01A 的 io 接口，分离选择与提取，保留操作前后身份映射。以已有操作为依据定义公开接口，未支持的参数返回明确错误。只做本单，遵守文件归属。移除本单已被替代的旧会话代码，保护现役数据及他人改动。证据写入 .probe/prepare/pr-01c/receipt.md。未测项如实列明，完成后暂停等验收，不提交、不推送、不发布。
```

## 交接条件和写入边界

先记录同一份工作树快照。01A 先交字段定义，其余可按下方约定用合成夹具并行，阶段结束必须换成真实类型。

**本单负责**　P/receptor.py、P/products.py、P/validation.py。

**专用测试**　`tests/test_preparation_receptor.py`。若文件已有内容先读后补，不覆盖。下文所列其他测试仅作回归入口。

## 现有项目分析

D/receptor.py:274、354、416、488、722 依次可定位到参数化、选择、解析、构建和写盘。当前工作树 _register_prepared 在 1499，_report 在 1577，行号已偏移。

## 给执行者的详细指令

你是结构文件及产品格式负责人。把结构处理、质量判断、文件落盘和正式登记解耦。首先用最小合成案例说明现状与期望的差距。逐步确认实际入口、调用方、异常出口和交付位置。若代码已变化，先用证据说明哪些问题已解决，避免重复搭建。测试依据是行为和边界，不能把函数存在、名称匹配或命令退出成功单独当作达标。

1. 将结构读入放在 01A 的 io 接口，分离选择与提取，保留操作前后身份映射。以已有操作为依据定义公开接口，未支持的参数返回明确错误。
2. 从 _report 提取结构化检查结果，从 _write_product 提取可复跑的文件输出。保持现有消费者识别的元数据、坐标参照和可选文件。
3. 针对不同下游分别返回适用性与缺项，验证器无登记副作用。保留旧格式合法产品读取样本。
4. **清理与保留**　计算包不含 SessionLedger、UI、权限决定或自动 revalidate。先保留 D/receptor.py 的现役调用，避免覆盖工作树已有调整。
5. **交接**　产品清单格式、验证结果和错误字典交 02A、02B、03A。

## 实施细节与接口依据

| 当前函数或类 | 迁移位置 | 处理方式 |
|---|---|---|
| `_select_chains()` | `preparation/receptor.py` | 改为公开 API |
| `_resolve_ligand()` | `preparation/receptor.py` | 改为公开 API |
| `_build()` | `preparation/receptor.py` | 拆分结构操作 |
| `parameterize()` | `preparation/receptor.py` | 保留计算核心 |
| `_write_product()` | `preparation/products.py` | 保留文件生成 |
| `_report()` | `preparation/products.py` | 保留质量数据 |
| `_register_prepared()` | `domain/registration.py` | 统一登记 |
| `_render_preview()` | — | 删除固定交互文案 |
| `_render_done()` | — | 删除 |
| `_render_rejection()` | — | 保留错误信息，删除固定指令 |
| `PrepareReceptorTool` | — | 迁移完成后删除 |

单独选择不执行全流程。优先统一从 P/io.py 导出 read_structure，修正原文 587 的调用路径。原文 method 与 keep_hetero 是拟议参数，支持性以输出复核。

**包边界。** P/__init__.py 只定义公开导出与延迟解析。P 不导入 Tool、SessionLedger、UI、模型或审批。建议结果含 records、issues、counts、files、provenance，单条含 source_id、record_id、status、reason、output_refs。原始记录必须有可追踪去向，按源记录核对总数，派生记录另计。统一异常边界，缺可选依赖在用到该功能时报告。现有 D/products.py 中属于共享登记和路径的部分留在框架，通用原子写入可抽到双方依赖的中立模块，避免循环导入。

## 验收和回执

T05、T07、T12–14。单独选择不触发全流程，缺失指定内容不能通过验证，冲突坐标与不完整产品给出明确原因。

建议按项目现有直接执行的测试脚本风格提供 `.venv/bin/python tests/test_preparation_receptor.py` 入口。先确认解释器和本项目测试约定，使用隔离 HOME 与临时登记表，严禁真实付费调用或向外部传输数据。分别记录改前、改后、异常与取消路径的证据。若本单不涉及某路径，写明原因。缺依赖或其他单阻塞时不得虚报通过。

在 `.probe/prepare/pr-01c/receipt.md` 写入基线与已有改动、改动文件和符号、删前删后引用、测试函数、命令、退出码、实测结果、证据路径、未测项、交接条件。使用 PASS、FAIL、BLOCKED、NOT RUN。若需改提示词，附实际组装消息中的出现位置与次数，脱敏处理。原文块只落到指定位置，开发指令与测试案例不进入产品。

**停止点**　只完成 PR-01C。向对话框回复本单结论、真正交付的文件、仍存风险与可解锁的后续任务。不得自行推进下一单，不提交、不推送、不安装、不发布。

## 共享约定

共享约定为新设计，落地后以已验收的公开签名为准。记录含 source_id、record_id、status、reason、output_refs；批量结果含 records、issues、counts、files、provenance。原始记录与派生结果分开计数，无法观察时标为 unknown。正式提交使用 path、kind、summary、parents、purpose、metadata，只有可信验证器可以赋予 prepared。复用记入 used_refs，新发布记入 produced_refs，普通用户文件通过 deliverables 核验。调用身份、路径根和授权来自运行时，不能让模型填写。

本单只读核对的仓库为 `/data2/work/zzq/project/VSAgent/`。A 指 vsagent/core/agent，D 指 A/domain，P 指拟建 vsagent/core/preparation。原提案基线 793651d，复核 HEAD a6904f1，工作树已有未提交修改。以接单时实际符号和差异为准，先记录 HEAD、分支、相关文件摘要和已有差异。不得按行号盲写。下文涉及其他单文件时仅作接口依据。

使用包含当前有效改动的独立开发副本。并行执行者不得在同一工作树直接合并或相互覆盖。无法取得同一快照时，在原目录按各单写入范围分开工作，共享文件串行交接。只在本单新增测试文件、独立临时目录及回执目录写证据。不得复制真实用户数据、密钥或正式登记表。不要回退别人的修改，不恢复已删除的 pocketcmp.py 或 survey.py。不要触碰受保护的 write-probe.txt。

不兼容旧会话。删除确认只服务旧会话的解析、别名、回退、迁移开关、重复实现及其专用测试，不留兼容壳。删除前核实调用、序列化、恢复、UI、作业协议和打包引用，记录删除依据。保留合法历史科研产物的读取、当前格式恢复、用户数据、现役作业协议与权限审计。不得删除断言掩盖回归。无权直接写入的旧逻辑列入对应责任单。
