# VSAgent 第八部分：系统集成、端到端验证与工程验收

> 方案稿（修订），2026-12-08。前七部分提出的产物与工具已经进入代码；本文回答这些能力能否协同、能否追溯，以及哪些判断必须交给真实模型验证。本文尚未实施。

## 1 定位

### 1.1 已经具备的能力

| 能力 | 现状 | 位置 |
| --- | --- | --- |
| 假设实质性修订 | 已有 `revision_of`，原假设保留原状态 | `core/models.py`、`state/hypothesis.py` |
| 机制提案与导入 | `MechanismReport` 提出假设，Principal 用 `adopt_hypothesis` 导入 | `domain/mechanism_report.py`、`state/adopt.py` |
| 候选评价 | 已有 `CandidateEvaluationReport` 与候选产物 | `domain/candidates.py`、`domain/analysis.py` |
| 计算质量与比较 | 已有状态、协议签名、来源与对照产物 | `domain/computation_quality.py`、`domain/compare_computations.py` |
| 研究方向记录 | 已有创建型 `record_research_decision`，不改假设状态 | `domain/research_decision.py`、`coretools.py` |
| 跨角色派发 | 已有 `dispatch_campaign`、子会话、任务规格与状态机 | `execution/spawn.py`、`execution/host.py` |
| 规则与角色分工 | 已有 Principal 加八个专业角色，规则在 `dist/rules/` | `roles/agents.toml`、`roles/catalog.py` |

### 1.2 尚未验证的能力

| 能力 | 当前状态 |
| --- | --- |
| 多角色产物传递 | 有单元判据，缺少完整的跨角色场景 |
| 假设提案到导入的闭环 | 有工具判据，缺少父子会话协作场景 |
| 研究方向调整与任务修改的衔接 | 有决策工具判据，缺少真实任务中的连续行为 |
| 模型科研判断质量 | 尚未建立独立评测 |
| 文档与实现一致 | 部分文档仍停留在旧读数与旧职责 |

### 1.3 本文不做的事

- 不新增 Agent、Stage、科研对象或核心工具。
- 不新增统一 `ArtifactMeta` 类；继续使用登记表 `Entry.meta`、产物目录的 `params.json` 与各产物自己的 JSON。
- 不把 `created_at` 写进内容指纹；时间留在登记表条目。
- 不新增 `ScoringReport`；继续使用 `candidates` 产物、`rank_candidates`、`pareto_front` 与 `CandidateEvaluationReport`。
- 不重新设计 `ResearchDecision` 的数据结构。
- 不把 Stage 写成强制流水线；阶段仍用于提示装配与产物组织，路由按实际工作选择角色。

## 2 三层验证

| 层次 | 位置 | 能证明 | 不能证明 | 运行时机 |
| --- | --- | --- | --- | --- |
| 离线检查 | `tools/check_all.py`、`tests/test_agent.py` | 接口、规则、状态约束、产物登记 | 多角色编排、模型判断 | 每次改动 |
| FakeModelServer | `tests/test_agent.py`、`tests/test_smoke.py` | 脚本化模型行为下的派发、状态流转、产物传递 | 模型是否理解科研上下文 | 每次改动或提交前 |
| 真实模型评测 | 独立评测脚本，不进入 `check_all.py` | 判断质量、证据使用、重复计算控制、效率 | 确定性回归 | 版本发布与论文实验 |

### 2.1 FakeModelServer 的边界

FakeModelServer 返回预先写好的工具调用与文本。它能证明系统允许某个动作、记录某个状态、把某个 handle 传给下游；它不能证明主控真的理解了假设差异，也不能证明主控在多个行动之间做出了合理选择。

因此，FakeModelServer 判据只写系统行为：

- 允许或拒绝某个调用；
- 产物是否登记、是否复用；
- handle 是否存在于登记表；
- 状态是否按规则变化；
- 决策记录是否形成可追溯的链条。

“判断是否合理”“是否识别冲突”“是否选择了最有价值的行动”放在真实模型评测，不写进脚本化判据。

### 2.2 Artifact handle 与任务上下文的分界

- 跨角色、需要持久化或追溯的科研结果：使用 artifact handle。
- 当前任务内的轻量参数、用户约束与临时信息：直接通过任务上下文传递。
- 不需要长期引用的解释与摘要：直接文本返回。

跨角色的科研结论必须可追溯，轻量上下文不能成为绕过登记表的理由。

## 3 P0：系统集成验证

### 3.1 测试 A：跨角色产物传递

目标：验证下游角色能拿到上游产物，不重复生成同类数据，缺失引用会被拒绝。

准备：

1. 在临时目录建立登记表与工作区。
2. 播种一份靶点产物、一份口袋产物、一份准备好的受体与配体集。
3. 按角色逐个调用工具，不要求固定的 Stage 顺序。

断言：

- 下游工具能从登记表解析上游 handle。
- 已有产物被复用时，返回 `reused` 或等价标记，不重新写盘。
- 引用不存在的 handle 时返回失败，并写明缺失项。
- 新产物登记后，`parents` 或 meta 能指向来源。
- 最终候选评价保留来源证据与产物引用。
- 每个角色只使用自己名单里的工具。

不写：

- 不要求 Principal 必须依次经过 Research、Pocket、Prepare、Docking、Analysis。
- 不以自然语言输出判断角色是否“理解”了上游内容。

判据位置：`tests/test_agent.py`，组名 `flow-artifacts`，并在文件末尾 `GROUPS` 登记。

### 3.2 测试 B：假设提案与导入

目标：验证机制子会话只能提案，Principal 才能导入；导入不覆盖原假设，也不改变假设状态。

准备：

1. 根会话建立一条机制假设。
2. 机制子会话生成 `MechanismReport`，其中包含一条 `revision_of` 指向原假设的新提案。
3. 根会话读取报告并调用 `adopt_hypothesis`。

断言：

- 机制子会话的工具名单里没有 `adopt_hypothesis`。
- 报告提案的 `revision_of` 目标必须存在且类型正确。
- 导入后新增一条假设，`revision_of` 指向原假设。
- 原假设的 claim、状态与证据保持不变。
- 新假设能在父会话的后续工具调用中被引用。
- 计算证据与决策记录不会自动改变假设状态。
- 非法目标、重复提案与未变化提案被拒绝。

判据位置：`tests/test_agent.py`，组名 `flow-hypothesis`。

### 3.3 测试 C：研究方向调整

目标：验证方向变化能被记录、能修改任务规格、能保留历史链，且不会重复执行已有计算。

准备：

1. 根会话有任务规格与一组已完成产物。
2. 构造一个与当前方向不一致的新结果。
3. 主控比较至少两个后续行动，记录一条 `ResearchDecision`。
4. 按决策修改任务规格，再发起下一步。

断言：

- 决策至少有两个选项，只有一个被选中，选中项与 `iteration` 一致。
- `terminate` 必须给 `stop_reason`；`blocked` 与 `low_value` 必须给 `revisit_if`；`blocked` 不能写 `bottleneck=none`。
- 同一会话家族、同一问题的决策形成 `previous` 链。
- `supersedes` 指向旧决策，且不与 `previous` 相同。
- 决策记录不改写假设状态。
- 新任务规格能引用已有证据与产物。
- 已完成且没有新增价值的计算不被重复执行。
- 缺少决策记录时，任务修改仍然可以发生；两者职责分开。

不写：

- 不在 FakeModelServer 判据里断言“主控识别了冲突”或“选择了最优行动”。
- 这些判断放在真实模型评测，由评分规则或专家复核。

判据位置：`tests/test_agent.py`，组名 `flow-research-decision`。

### 3.4 测试运行与隔离

- 全部使用临时目录或 `.probe/`，不往仓库根写运行产物。
- 全部离线，设置 `VSA_ROUTE=off`、`VSA_VALIDATE=off`、`VSA_SAR=off`。
- 每个场景设置超时，失败时保留可读的步骤与 handle 链。
- 端到端组可以单独运行，避免拖慢日常单元判据。
- 新增测试函数后必须在 `GROUPS` 登记，否则全量与 `--only` 都跑不到。

## 4 P1：文档与实现同步

| 文档 | 修改重点 |
| --- | --- |
| `docs/ten-agent-design.md` | 更新角色职责、科研产物协作方式、ResearchDecision 的归属；读数以 `check_toolset.py` 与 `check_agents.py` 为准 |
| `docs/intent-flow.md` | 更新意图解析、TaskSpec、角色路由、任务修改与研究方向记录的关系 |
| `docs/tools.md` | 由 `python tools/gen_tools_doc.py` 重新生成，不手改 |
| `dist/rules/` | 已写入研究迭代、停止原因与假设修订规则；只核对，不重复扩写 |

文档中的每项能力标清状态：

- 已实现：代码与判据都存在。
- 仅有规则：规则已写，系统行为尚未被端到端判据覆盖。
- 待验证：实现存在，缺少场景测试。
- 规划中：尚未实现。

文档同步可以与 P0 并行；它不阻塞测试，但会影响后续读者对系统能力的判断。

## 5 P2：真实模型评测与系统可靠性

### 5.1 真实模型评测

建立独立评测集，不进入 `check_all.py`，不默认联网。每个任务至少记录：

- 最终产物与证据链；
- 是否使用了已有产物；
- 是否重复执行了无新增价值的计算；
- 是否产生必要的 `ResearchDecision`；
- 方向调整是否与瓶颈一致；
- 是否保留原假设、原证据与历史记录；
- 工具调用次数与耗时。

评分可以采用结果判据加专家复核。任务数量不必多，关键是可复现、可比较、能说明判断质量。

### 5.2 系统可靠性

- 多轮任务修改后的历史连续性。
- 同一会话家族中的假设与决策追溯。
- 重复产物复用与内容指纹稳定。
- 子会话失败、取消与重启后的恢复。
- 大型科研产物的 handle 传递。
- 任务提前结束与资源消耗控制。
- 工具名单变化后的稳定前缀与预算检查。

这些项目先验证现有系统，不急于新增功能。

## 6 验收矩阵

| 验收维度 | 离线检查 | FakeModelServer | 真实模型评测 |
| --- | --- | --- | --- |
| 工具注册与接口 | 必测 | 不适用 | 不适用 |
| 规则与角色职责 | 必测 | 选测 | 不适用 |
| 产物登记与引用 | 必测 | 必测 | 选测 |
| 跨角色协作 | 不适用 | 必测 | 选测 |
| 假设提案与导入 | 选测 | 必测 | 选测 |
| 研究方向记录与任务修改 | 选测 | 必测 | 必测 |
| 科学判断质量 | 不适用 | 不适用 | 必测 |
| 工具调用效率 | 不适用 | 不适用 | 必测 |

## 7 实施顺序

1. 先写测试 A，验证产物登记、handle 解析与复用。
2. 再写测试 B，验证提案、导入与假设状态边界。
3. 最后写测试 C，验证决策记录、任务修改与历史链。
4. 三个场景通过后，运行全量 `check_all.py`。
5. 同步 `ten-agent-design.md` 与 `intent-flow.md`，核对 `tools.md`。
6. 建立真实模型评测集，单独运行。
7. 补系统可靠性判据。

每一步的完成判据：

- 对应 `--only` 组通过；
- 新测试已进 `GROUPS`；
- 无网络请求；
- 临时产物不留在仓库根；
- 失败信息能指出步骤、handle 或字段。

## 8 风险与边界

- **脚本脆弱**：FakeModelServer 只断言状态与引用，不断言自然语言措辞。
- **测试变慢**：端到端场景独立成组，设置超时与临时目录。
- **文档夸大**：文档按“已实现、仅有规则、待验证、规划中”标注，不把计划写成现状。
- **判断质量被误证**：真实模型评测独立于脚本化判据，不用 FakeModelServer 代替。
- **重新固定流水线**：测试验证依赖关系与产物可见性，不验证固定角色顺序。
- **过度产物化**：只对跨角色、需追溯的科研结果使用 handle；轻量参数留在任务上下文。

## 9 完成判据

```bash
python tests/test_agent.py --only flow-artifacts
python tests/test_agent.py --only flow-hypothesis
python tests/test_agent.py --only flow-research-decision
python tests/test_smoke.py
python tools/check_all.py
python tools/check_agents.py --verbose
python tools/check_toolset.py
python tools/check_tools_doc.py
```

以上通过，且文档状态标注与实际代码一致，才视为第八部分完成。
