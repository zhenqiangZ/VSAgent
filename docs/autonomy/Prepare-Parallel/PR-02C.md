# PR-02C　独立 CLI 与冻结入口

阶段 2 · 调用迁移与消费者　｜　原提案 L504–558、763–858　｜　可并行 PR-02A、PR-02B

## 对话框提示词 · 可直接复制

```text
PR-02C｜你是 VSAgent 的Python 分发与命令行负责人。目标是确保脚本、外部解释器和冻结应用都有可靠入口。请在 /data2/work/zzq/project/VSAgent/ 对应的开发副本完整阅读随附的 PR-02C.md，先核对当前工作树和前置交付。延迟 UI 与科学后端导入。独立入口提供 help、receptor、ligand、convert 与已支持的批处理。复用 02A 服务，先用签名替身验证命令解析，再用真实服务联调。只做本单，遵守文件归属。移除本单已被替代的旧会话代码，保护现役数据及他人改动。证据写入 .probe/prepare/pr-02c/receipt.md。未测项如实列明，完成后暂停等验收，不提交、不推送、不发布。
```

## 交接条件和写入边界

PR-01 类型和结果契约稳定。02A 与 02C 先确认批量入口签名，联调前不对外承诺可用。

**本单负责**　P/__init__.py、P/cli.py、vsagent/__main__.py、vsagent.spec、必要的包元数据。

**专用测试**　`tests/test_preparation_cli.py`。若文件已有内容先读后补，不覆盖。下文所列其他测试仅作回归入口。

## 现有项目分析

vsagent/__main__.py:6–9 在 main 前导入 Textual、App 和 jobs，33 起已有 --compute-worker。spec 同时涉及包内资源和旁置规则。

## 给执行者的详细指令

你是Python 分发与命令行负责人。确保脚本、外部解释器和冻结应用都有可靠入口。首先用最小合成案例说明现状与期望的差距。逐步确认实际入口、调用方、异常出口和交付位置。若代码已变化，先用证据说明哪些问题已解决，避免重复搭建。测试依据是行为和边界，不能把函数存在、名称匹配或命令退出成功单独当作达标。

1. 延迟 UI 与科学后端导入。独立入口提供 help、receptor、ligand、convert 与已支持的批处理。复用 02A 服务，先用签名替身验证命令解析，再用真实服务联调。
2. 定义成功、部分完成、缺依赖、参数错误退出语义和可解析摘要。保留 --compute-worker；--prepare 必须在 UI 初始化前分流。
3. 验证独立导入、无源码树的 CLI 及可选依赖缺失。检查 spec 数据收集与保护文件排除。交 06B 在最终合并版本做真实构建。
4. **清理与保留**　移除仅为旧导入链存在的启动依赖，不复制第二套科学处理或假定系统 Python 自动可用。
5. **交接**　给 03B、04B、06B 交接口清单、环境探测结果和退出码表。

## 实施细节与接口依据

**CLI。** python -m vsagent.core.preparation.cli 与冻结入口 VSAgent --prepare 共用参数解析和业务接口。先实现 help、receptor、ligand、convert 与已有批任务接入。约定标准输出结构化摘要，诊断走标准错误，成功、部分、参数错误和依赖缺失可区分。vsagent/__main__.py:6–9 在 main 前已导入 Textual、App 和 jobs，须延迟 UI 导入并保留 --compute-worker。独立 Python 从安装包导入，冻结环境提供 CLI。二者都不得通过默认开放源码树解决依赖。先保留六个薄包装器做对照，禁止提前删除。

预期支持：

```bash
python -m vsagent.core.preparation.cli --help
```

```bash
python -m vsagent.core.preparation.cli receptor --help
```

```bash
python -m vsagent.core.preparation.cli ligand --help
```

```bash
python -m vsagent.core.preparation.cli convert --help
```

CLI 不需要覆盖所有科学计算方法，只需要提供常用方法和已有批量计算能力。

遇到 CLI 不能处理的需求时，Agent 可以直接编写脚本。

## 验收和回执

T04、T20 前置。帮助不启动 UI；缺后端可诊断；至少一份合成文件真实往返；原 worker 分流未破坏。

建议按项目现有直接执行的测试脚本风格提供 `.venv/bin/python tests/test_preparation_cli.py` 入口。先确认解释器和本项目测试约定，使用隔离 HOME 与临时登记表，严禁真实付费调用或向外部传输数据。分别记录改前、改后、异常与取消路径的证据。若本单不涉及某路径，写明原因。缺依赖或其他单阻塞时不得虚报通过。

在 `.probe/prepare/pr-02c/receipt.md` 写入基线与已有改动、改动文件和符号、删前删后引用、测试函数、命令、退出码、实测结果、证据路径、未测项、交接条件。使用 PASS、FAIL、BLOCKED、NOT RUN。若需改提示词，附实际组装消息中的出现位置与次数，脱敏处理。原文块只落到指定位置，开发指令与测试案例不进入产品。

**停止点**　只完成 PR-02C。向对话框回复本单结论、真正交付的文件、仍存风险与可解锁的后续任务。不得自行推进下一单，不提交、不推送、不安装、不发布。

## 共享约定

共享约定为新设计，落地后以已验收的公开签名为准。记录含 source_id、record_id、status、reason、output_refs；批量结果含 records、issues、counts、files、provenance。原始记录与派生结果分开计数，无法观察时标为 unknown。正式提交使用 path、kind、summary、parents、purpose、metadata，只有可信验证器可以赋予 prepared。复用记入 used_refs，新发布记入 produced_refs，普通用户文件通过 deliverables 核验。调用身份、路径根和授权来自运行时，不能让模型填写。

本单只读核对的仓库为 `/data2/work/zzq/project/VSAgent/`。A 指 vsagent/core/agent，D 指 A/domain，P 指拟建 vsagent/core/preparation。原提案基线 793651d，复核 HEAD a6904f1，工作树已有未提交修改。以接单时实际符号和差异为准，先记录 HEAD、分支、相关文件摘要和已有差异。不得按行号盲写。下文涉及其他单文件时仅作接口依据。

使用包含当前有效改动的独立开发副本。并行执行者不得在同一工作树直接合并或相互覆盖。无法取得同一快照时，在原目录按各单写入范围分开工作，共享文件串行交接。只在本单新增测试文件、独立临时目录及回执目录写证据。不得复制真实用户数据、密钥或正式登记表。不要回退别人的修改，不恢复已删除的 pocketcmp.py 或 survey.py。不要触碰受保护的 write-probe.txt。

不兼容旧会话。删除确认只服务旧会话的解析、别名、回退、迁移开关、重复实现及其专用测试，不留兼容壳。删除前核实调用、序列化、恢复、UI、作业协议和打包引用，记录删除依据。保留合法历史科研产物的读取、当前格式恢复、用户数据、现役作业协议与权限审计。不得删除断言掩盖回归。无权直接写入的旧逻辑列入对应责任单。
