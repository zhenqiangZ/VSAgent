<div align="center">

<img src="assets/banner.svg" alt="VSAgent — 从分子排序走向科学发现" width="100%">

**假设驱动的智能体虚拟筛选框架**

[English](README.md) · [系统架构](#系统架构) · [快速开始](#快速开始) · [项目文档](#项目文档)

</div>

> **项目状态：** VSAgent 是持续开发中的科研软件。实际可用能力取决于模型接口、可选依赖、外部科学计算程序和输入数据。计算预测不等同于实验验证。

## 项目概述

传统虚拟筛选通常采用相对固定的流程：准备靶点、选择配体库、运行对接或打分、排列候选分子，再挑选部分分子开展实验。这种流程可以自动化计算，但仍有一个关键科研问题需要研究者自己回答：

**在当前证据条件下，下一步最值得尝试的筛选策略是什么？为什么值得尝试？**

VSAgent 旨在将虚拟筛选组织为一个自适应的科学研究过程。系统协调专业 Agent 和领域工具，维护可追溯的计算产物，评价证据，并支持形成可检验的科学假设。**配体库、计算方法和执行顺序的选择**本身也被视为需要根据当前信息进行判断的研究问题，而不是预先固定的流程。

项目不仅希望给出分子排名，也希望让筛选决策的依据能够被检查：使用了什么信息、哪些计算支持某个结论、仍有哪些不确定性，以及下一步应该验证什么。

## 为什么需要 VSAgent？

| 固定筛选流程 | VSAgent 的设计方向 |
|---|---|
| 执行预先定义的计算顺序 | 根据研究问题和现有证据选择、调整任务顺序 |
| 主要关注分数和排名 | 同时关注输入质量、执行有效性、产物来源和不确定性 |
| 缺少对计算协议可比性的显式说明 | 在比较计算结果时考虑方法可比性及共享假设 |
| 机制解释和实验设计通常与筛选流程分离 | 将相互作用分析连接到可检验的结合模式和 SAR 假设 |
| 不同步骤的文件和结论不易追踪 | 维护科研产物及上下游输入之间的来源关系 |

以上是项目的设计原则，并不代表 VSAgent 已经在所有场景中优于传统虚拟筛选系统。相对性能仍需要通过受控基准测试和实验验证。

## 科学工作流

<p align="center">
  <img src="assets/scientific-workflow.svg" alt="VSAgent 假设驱动科学工作流" width="96%">
</p>

1. **定义问题：** 指定靶点、研究目标、已有信息和实际约束。
2. **研究靶点：** 分析与问题相关的结构、结合口袋和配体信息。
3. **选择筛选策略：** 根据当前信息状态选择配体库、计算方法和任务顺序。
4. **执行并评价：** 在工具和依赖可用时，协调分子准备、筛选、亲和力相关及候选分析任务。
5. **整合证据：** 评价输入、执行、结果和结论四层质量，保留来源并识别不确定性。
6. **形成可检验假设：** 将潜在结合特征或 SAR 关系与支持证据、区分性实验及否证条件联系起来。
7. **调整下一步：** 使用新的计算结果，以及研究者提供的实验测量结果，更新后续研究计划。

VSAgent 负责协调计算工作。湿实验由外部实验流程完成；实验测量数据需要由研究者提供后，才能纳入后续分析。

## 当前能力

- **多 Agent 任务协作：** 主控 Agent 协调项目文档定义的专业角色、任务交接和结果审核。参见[十个角色的设计](docs/ten-agent-design.md)。
- **科研工作流：** 项目围绕结构发现、口袋分析、配体分析、筛选、评价、亲和力训练和亲和力打分组织任务。
- **结构与分子计算：** 支持的任务包括结构和口袋研究、分子准备、分子对接、位姿及候选分析；具体能力取决于安装的工具链。
- **自主输入制备：** `prepare` 角色可按任务使用工作区命令与项目 Python 接口处理结构、配体和数据，验证结果并通过 `register_product` 登记正式产物，不依赖固定的制备流程。
- **亲和力建模：** 亲和力训练与打分在主环境里运行，读取 `models/DTA` 中的 VCrossFormer 文件，其适用性依赖靶点和口袋。
- **相互作用与跨计算分析：** 可以结合上下文分析分子相互作用模式和不同计算结果，而不是将不同量纲的分数直接视为可互换指标。
- **本地科研检索：** 可以使用用户提供的文件和本地语料；语义检索在下载嵌入模型后可直接使用。当前化合物库来源包括用户文件和 ChEMBL 邻域检索。
- **可追溯产物：** 运行结果、元数据和项目状态存放在结构化目录中，便于检查中间结果。

当前工具清单、参数和限制以自动生成的[工具参考文档](docs/tools.md)为准。该文档由项目生成，不应手动修改。

## 系统架构

<p align="center">
  <img src="assets/agent-architecture.svg" alt="VSAgent Agent 与科研状态架构" width="96%">
</p>

系统将三个层面分开：

1. **任务编排：** 理解研究请求、制定计划、派发专业任务并审核结果。
2. **科研执行：** 通过已注册工具运行结构、配体、筛选、评价和亲和力相关工作流。
3. **科研状态：** 保存产物、元数据、日志、证据和来源关系，使结果能够核查和复用。

十个 Agent 角色的具体职责、交付物和边界见 [docs/ten-agent-design.md](docs/ten-agent-design.md)。系统当前设计见 [docs/design.md](docs/design.md)。

### 证据与质量原则

VSAgent 的科研逻辑区分四层质量：

- **输入质量：** 靶点、结构、配体和其他输入是否适合当前任务？
- **执行质量：** 计算是否按照预期协议正确执行？
- **结果质量：** 生成的位姿、分数或预测在技术上是否可信？
- **结论质量：** 现有证据是否真正支持所提出的解释？

还需要区分不确定性来自模型、输入还是生物学本身。不同方法得出相似结果，不自动意味着独立证据：它们可能共享结构、假设或训练数据。量纲不兼容的分数不应直接平均或当作投票。

## 快速开始

### 环境要求

- Python 3.12 与 [uv](https://docs.astral.sh/uv/)
- Node.js 与 npm，用于构建前端资源
- AutoDock Vina 与 AutoGrid4 外部程序，放在 `PATH` 或 `.venv/bin`
- VCrossFormer 模型代码与权重，放在 `models/DTA`
- 一个兼容 OpenAI API 的模型接口。地址、密钥和模型名称在应用中填写。

### 安装环境

全部 Python 能力（化学计算、语义检索、亲和力与 Linux 打包）都作为核心依赖列在 `requirements.txt`：

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python --index-strategy unsafe-best-match -r requirements.txt
```

下载一次嵌入模型：

```bash
.venv/bin/python -m vsagent.core.embed download
.venv/bin/python -m vsagent.core.embed index
```

构建网页前端资源并安装浏览器判据依赖：

```bash
cd viz
npm install
npm run build
mkdir -p ../web/vendor && cp build/viewer/*.js ../web/vendor/
npx playwright install chromium
cd ..
```

把 `vina` 与 `autogrid4` 装到 `PATH` 或 `.venv/bin`（例如 Ubuntu 的 `autodock-vina` 与 `autogrid` 包）。亲和力工具使用主环境读取 `models/DTA`，不再需要单独的 `models/DTA/.venv`；缺少模型文件时工具返回安装提示。

### 配置模型

启动 VSAgent 后输入：

```text
/model
```

填写 API 地址、密钥和模型名称。连接信息保存在 `~/.vsagent/connection.toml`，文件权限受到限制。没有该文件时应用仍可启动，但发送任务前需要先配置模型连接。使用 `/model <name>` 可以更换模型名称，不改变接口地址和密钥。

### 启动 VSAgent

```bash
python -m vsagent
# 或
python __main__.py
```

终端工作区支持任务输入、斜杠命令、文件选择，以及会话、产物、子 Agent 和用量面板。

网页端是同一份项目数据的只读视图，也支持投递和整理语料：

```bash
python -m vsagent.core.web
```

默认端口为 `8860`，可以通过 `VSA_WEB_PORT` 修改。

## 输出与项目数据

| 路径 | 内容 |
|---|---|
| `~/.vsagent/` | 会话状态、模型连接、登记表、trace 和口袋网格缓存 |
| `runs/` | 每次运行的产物与 `meta.json` |
| `corpus/` | 用于检索的本地文献和网页材料 |
| `logs/` | 项目级文件读取日志；会话 trace 位于 `~/.vsagent/logs/` |
| `.probe/` | 临时脚本和测试产物，已加入 Git 忽略 |

## 测试与开发

测试以脚本形式运行，项目没有将 pytest 作为主要测试入口。

```bash
.venv/bin/python tests/test_agent.py
.venv/bin/python tests/test_agent.py --list
.venv/bin/python tests/test_agent.py --only loop
.venv/bin/python tests/test_principal_entry.py
.venv/bin/python tests/test_principal_recovery.py
.venv/bin/python tests/test_eval_autonomy.py
.venv/bin/python tools/eval_autonomy.py --help
.venv/bin/python tools/eval_autonomy.py --output .probe/autonomy_eval/current.json
.venv/bin/python tools/check_all.py --list
.venv/bin/python tests/test_smoke.py  # 已知状态栏分支断言失败，不代表通过
```

其他独立检查：

```bash
.venv/bin/python tools/check_prefix.py
.venv/bin/python tools/check_web_api.py
.venv/bin/python tools/check_retrieval.py
.venv/bin/python tools/check_demo_data.py
```

Linux 打包（PyInstaller 已包含在 `requirements.txt`；不配置 Windows）：

```bash
.venv/bin/pyinstaller --clean vsagent.spec   # 默认 onedir -> dist/VSAgent/VSAgent
VSA_BUILD_MODE=onefile .venv/bin/pyinstaller --clean vsagent.spec   # 便携 onefile
```

默认打包排除只在外部训练环境使用的重型依赖（`torch`、`dgl`、`torchdata`、`transformers`）；设置 `VSA_PYINSTALLER_EXCLUDES=` 可按全量依赖构建。

核心代码修改后，`tests/test_smoke.py` 会覆盖 Agent 检查，可作为较完整的冒烟测试。

## 项目文档

| 文档 | 内容 |
|---|---|
| [docs/design.md](docs/design.md) | 当前系统设计：分层、内核、上下文、工具、语料、界面、网页、状态和多 Agent 架构 |
| [docs/tools.md](docs/tools.md) | 自动生成的工具参考，包括参数和限制 |
| [docs/ten-agent-design.md](docs/ten-agent-design.md) | 十个 Agent 角色的职责、交付物和边界 |
| [docs/history.md](docs/history.md) | 设计决策、约束与依据 |
| [docs/review.md](docs/review.md) | 实际观察、测量结果和失败模式 |
| [docs/reference.md](docs/reference.md) | 评测依据、外部服务、本地路径和环境变量 |
| [dist/AGENTS.md](dist/AGENTS.md) | Agent 使用的项目规则与任务确认标准 |
| [dist/rules/](dist/rules/) | 全局不变式、角色交付要求、阶段完成标准和方法参考 |
| [docs/archive/](docs/archive/) | 历史计划和过程记录 |

## 科学适用范围与局限

解释结果时需要注意以下边界：

- **对接分数依赖具体协议。** 只有在受体、搜索盒子、力场和参数匹配的条件下才适合比较；对接分数不是结合自由能。
- **亲和力模型依赖口袋。** 针对一个靶点口袋训练的模型，不能未经重训和评价就假设能够迁移到其他受体或口袋。
- **预测结构具有额外不确定性。** 没有实验结构时可以使用 AlphaFold 结构，但对口袋的解释应降低置信等级。
- **化合物库来源有限。** 当前内置来源为用户文件和 ChEMBL 邻域检索；尚未集成 ZINC 或 Enamine。
- **软件测试不等于 hit 发现评测。** 当前评测主要验证实现正确性和部分工作流行为，尚未建立系统的任务级成功率基准和脚本化基线比较。
- **实验验证仍在系统外部完成。** 计算命中和机制解释在实验验证前都应视为假设。

当前实测行为与已知失败模式见 [docs/review.md](docs/review.md)。

## 后续研究方向

项目的研究方向是评估：基于证据的策略选择和假设引导的后续研究，是否能够提高 hit 发现效率。重要的后续评测包括：

- 与固定筛选流程和脚本化基线进行受控任务级比较；
- 对规划、证据质量评价、跨方法比较和假设生成开展消融实验；
- 通过前瞻性实验检验假设引导的候选选择是否有价值；
- 在不同靶点、结构和配体库条件下评价稳健性。

这些是后续研究目标，不是已经完成的性能结论。

## 引用与许可证

如果在研究中使用 VSAgent，请引用仓库以及实际使用的 commit 或 release。关联论文及书目信息公开后，可在此补充正式论文引用。

再分发或集成软件前，请检查仓库当前的许可证文件和相关条款。本 README 不代表项目采用某一种特定许可证。

---

<div align="center">

**VSAgent — Hypothesis. Evidence. Discovery.**

</div>
