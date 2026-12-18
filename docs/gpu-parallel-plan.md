# GPU 与并行计算修改计划

范围只含 Affinity 与 Docking，不含 MD、GROMACS 或轨迹处理。不新增 GPU Agent，不新建一套计算基础设施。

## 1. 现状与基线

- 机器：NVIDIA RTX PRO 5000 Blackwell，约 48 GB 显存，驱动 580.105.08，CUDA 13.0，64 个逻辑核。机器上已有其他进程占用约 1.5 GB 显存。
- DTA 环境：主环境 `.venv`，`torch 2.2.1+cu121`（CUDA 12.1）、`DGL 2.1.0`，当前机器 CUDA 可用。
- `score_affinity` 支持 `device=auto/cpu/cuda`，`models/DTA/virtual_screen.py` 在 `auto` 下解析到 CUDA。
- `fit_affinity` 同样支持 `device=auto/cpu/cuda`，走 GPU 时领取独占租约；torch 不可用时 `auto` 回退 CPU。
- 构象生成使用 RDKit 的 ETKDGv3 加 MMFF/UFF，见 `vsagent/core/agent/domain/finetune.py:159` 和 `vsagent/core/agent/domain/ligand.py:318`。这条路径只有 CPU 实现，Meeko 也是 CPU。
- `vsagent/core/agent/compute/manager.py:61` 当前一个任务只起一个 worker，`worker.py` 按 items 串行处理。
- Docking 的 Vina 路径已有 `jobs` 与 `cpu` 参数，`jobs * cpu` 受 `VSA_DOCK_CPU_BUDGET` 约束；GNINA 后端尚未接入。
- artifact#12 是 CPU 上训练出的真实模型，Scaffold 划分，验证 RMSE `0.4437`、Spearman `0.3386`；1,711 个化合物中 1,665 个构象成功，46 个超时。

## 2. 目标

1. 让 Affinity 训练与推理能用 GPU，并记录实际设备与环境版本。
2. 让 Docking 增加 GNINA 后端，Vina 继续保留。
3. 把构象生成、配体准备和 Vina 对接的 CPU 并行补齐，降低串行长尾。
4. GPU 任务之间保持独占，避免显存竞争和结果互相干扰。
5. A/B/C 实验共用同一批冻结构象，隔离设备差异与划分差异。
6. 所有离线判据在没有 GPU 的机器上也能通过。

## 3. 非目标

- 不把 RDKit ETKDG 或 MMFF 搬到 GPU。两者没有 CUDA 后端，生成式构象模型会改变 DTA 的输入分布，不在本次范围。
- 不做多 GPU 训练或 DDP；当前只有一张卡。
- 不做 Affinity 与 GNINA 的 GPU 并发；两者共用一张卡的独占租约。
- 不做 MD、GROMACS、轨迹分析。
- 不新增角色；GPU 与并行都放在现有工具内部。

## 4. 总体设计

### 4.1 CPU 并行

`compute/manager.py` 的 `run()` 增加 `jobs` 参数，默认 1，旧调用行为不变。

- 把 items 分成 N 个 shard，每个 shard 一个 worker，各自持有 `job.json`、`progress.json`、`records.jsonl`、`worker.log`。
- 分片按 `heavy_atoms` 降序做 LPT，降低长尾；记录保留 `global_index`，父进程按全局顺序合并。
- 每个 shard 继续使用现有单分子超时、断点续跑和进程组终止。某个 shard 超时只重启该 shard，其他 shard 继续。
- 父进程汇总根 `progress.json`、`result.json` 和 `manifest.json`；`manifest.json` 只由父进程写，避免多个 worker 竞争同一文件。
- 改变 `jobs` 不重算已完成项；重新运行时扫描已有 shard 记录，只补未完成项。
- 单个 shard 连续无进展时，只把该 shard 剩余项记为失败，其他 shard 继续；整体结果写明失败来源。
- 每个 worker 设置 `OMP_NUM_THREADS=1`、`MKL_NUM_THREADS=1`、`OPENBLAS_NUM_THREADS=1`，避免 N 个进程再各自开满线程。
- 新增 `VSA_COMPUTE_CPU_BUDGET`，默认 8；`jobs` 超过预算直接失败。
- CPU 并行任务可以和 GPU 训练、GNINA 推理同时运行；CPU 与 GPU 预算分开计算。

### 4.2 GPU 独占

- 新增 GPU 发现与租约模块，按 GPU 独占，不在主进程 import torch。
- claim 目录放在 `~/.vsagent/compute/gpu-<id>.claim`，用原子 `mkdir` 抢占。
- owner 文件记录 `pid`、`job_id`、`started_at`；进程不存在时清理陈旧 claim。
- acquire 前检查空闲显存，留 4 GB 余量；机器上已有非 VSAgent 进程，不能只看 VSAgent 自己的账本。
- 子进程通过 `CUDA_VISIBLE_DEVICES` 绑定租到的卡。
- 超时、取消、进程崩溃时都在 `finally` 中释放租约；进程被强杀后依赖陈旧 claim 清理。
- GPU OOM 识别为终止失败，不做无限重启。

### 4.3 指纹与元数据

内容指纹只包含会改变科学结果的参数：

- Affinity：受体、配体集、模式、epochs、lr、seed、batch、split、precision、device。
- Docking：受体、配体集、盒子、scoring、backend、cnn_scoring、GNINA 版本、CNN 权重指纹。
- 执行参数不进入内容指纹：`jobs`、`conformer_jobs`、`cpu`、`gpu_id`、耗时、`created_at`。

产物元数据增加 `compute` 块，记录实际设备、GPU 名称、精度、batch、torch/CUDA/DGL 版本、seed、checkpoint 哈希。Docking manifest 增加 `engine`、`execution`、`scoring` 三块。

## 5. 阶段 0：GPU 环境与基线

工期 1–2 天，先做 go/no-go。

1. 保留 `models/DTA/.venv` 作为 CPU 基线，新建 `models/DTA/.venv-cuda`，通过 `VSA_DTA_PYTHON` 选择。
2. 新增 `tools/check_gpu.py`，检查 GPU 名称、总显存、空闲显存、驱动、`torch.__version__`、`torch.version.cuda`、`torch.cuda.is_available()`、`torch.cuda.get_device_capability()`、DGL 版本与 CUDA 后端，并跑一个小矩阵乘法和单配体 DTA 推理。
3. Blackwell 的 `sm_120` 不能假定 `torch 2.2.1+cu121` 可用。若当前 torch/DGL 不支持，升级到有 `sm_120` 内核的组合，并跑 `models/DTA` 的推理与训练冒烟。
4. 冻结 artifact#12 的构象基线：整理 1,665 个成功 SDF、`split.json` 和 46 条失败记录，形成共享缓存；A/B/C 不再重新生成。
5. 测顺序与并行基线：同一批 1,665 个构象分别用 `jobs=1` 和 `jobs=8` 跑，记录耗时、峰值内存、超时分布。
6. 出口：`tools/check_gpu.py` 通过，DTA 的 GPU 推理能给出数值结果，并行构象的产物与顺序版本一致。通不过就停在环境兼容，不进入下一阶段。

## 6. 阶段 1：计算资源层

工期 3–4 天。

### 6.1 CPU 并行池

- `compute/manager.py`：`run(..., jobs=1)`、shard 调度、父进程监控、结果合并。
- `compute/protocol.py`：根 `progress.json` 增加 `shards`，记录增加 `global_index`。
- `compute/limits.py`：`VSA_COMPUTE_CPU_BUDGET` 与预算校验。
- 复用现有 `terminate_tree`、`_append_timeout`、`all_terminal`。
- shard 目录放在任务工作目录下，例如 `shards/000/`、`shards/001/`；根目录保留汇总结果。

### 6.2 GPU 租约

- `compute/device.py`：`GpuInfo`、`detect_gpus()`，调用 `nvidia-smi`，不在主进程 import torch。
- `compute/lease.py`：`GpuLease`，独占 claim、陈旧清理、异步 acquire、release。
- `compute/manager.py` 增加 `run_command(...)`：需要 GPU 时先拿租约，设置 `CUDA_VISIBLE_DEVICES`，启动子进程；超时或取消时终止进程组并释放租约。
- `run_command()` 返回退出码、输出尾部、是否超时；GPU OOM 作为终止失败返回。

### 6.3 验收

- 两个并发 GPU 任务只有一个拿到租约。
- 取消第一个后第二个能继续。
- 进程被强杀后陈旧 claim 能被清理。
- 没有 GPU 时 `device=cuda` 返回明确错误。
- `jobs=8` 与 `jobs=1` 的产物集合和坐标哈希一致。
- 强杀一个 shard，其他 shard 继续；重新运行只补未完成项。
- 取消整批后没有孤儿进程，根进度与 shard 记录一致。
- `jobs` 超过预算时明确失败。

## 7. 阶段 2：Affinity GPU 与并行构象

工期 4–5 天。

### 7.1 `fit_affinity` 参数

```text
device: auto | cpu | cuda = auto
gpu_id: int | None = None
conformer_jobs: int = 8
batch_size: int = 32
split: scaffold | random = scaffold
```

`precision` 先保持 FP32，等模型稳定性测试通过后再开放 FP16/BF16。

行为：

- `device=auto`：有可用 GPU 和租约时用 GPU，否则用 CPU，并在结果中写明实际设备。
- `device=cuda`：没有 GPU、DTA 环境不支持 CUDA 或租约拿不到时直接失败，不静默降级。
- `conformer_jobs` 只影响构象生成并发，不进入训练产物指纹；超过 `VSA_COMPUTE_CPU_BUDGET` 时失败。

### 7.2 共享构象缓存

- 构象缓存从训练工作目录移到共享缓存，key 由配体集指纹、构象 seed 和 policy 决定。
- 缓存 key 不包含 `device`、`conformer_jobs`、epochs、lr。
- A/B/C 复用同一批 1,665 个 SDF；失败 46 条继续记录，不混入训练。
- `fit_affinity` 通过 `compute_manager.run("conformers", ..., jobs=conformer_jobs)` 生成；训练脚本只读缓存路径。

### 7.3 训练

- `spec` 写入实际 `device`、`batch`、`split`；训练子进程通过 `compute.manager.run_command()` 启动，训练期间持有 GPU 租约。
- `fit_train.py` 确保 `build_embeddings()`、模型和 checkpoint 加载使用同一设备。
- `split=random` 新增 `random_split()`，按 seed 打乱化合物；`split.json` 记录划分方式。
- checkpoint 支持 CPU 与 CUDA 互相加载，测试 `map_location`。
- artifact 的 `meta.compute` 记录设备、GPU 名称、精度、batch、torch/CUDA/DGL 版本、seed、checkpoint SHA256。

### 7.4 推理

`score_affinity` 已经支持 `device`，本阶段补：

- `gpu_id` 通过 `CUDA_VISIBLE_DEVICES` 传入。
- 推理子进程走同一租约和 `run_command()`。
- manifest 记录实际解析到的设备、GPU 名称、torch/DGL 版本。
- 批量推理暂不做。当前 `virtual_screen.py` 逐条推理，批量化要改模型输入，先测单条 GPU 推理收益。

### 7.5 A/B/C 实验

| 组 | 设备与环境 | 划分 | 目的 |
|---|---|---|---|
| A0 | 现有 CPU 环境，torch 2.2.1+cpu | Scaffold | 历史基线 artifact#12 |
| A1 | CPU，使用和 B 相同的 torch/DGL 版本 | Scaffold，冻结 1,665 条 | 隔离设备差异 |
| B | GPU，和 A1 同环境 | Scaffold，同一批构象与 split | 比较 CPU/GPU |
| C | GPU，和 B 同环境 | Random | 满足原任务书的随机划分 |

A0 与 A1 观察库版本变化；A1 与 B 才是设备对照。B 与 A1 的 RMSE、Spearman、排序相关性要在事先规定的容差内；超出容差时先查 torch/DGL 版本和数值精度。

## 8. 阶段 3：Docking GNINA

工期 3–5 天。保留 Vina CPU 路径，新增 GNINA 后端。

### 8.1 参数

```text
backend: vina | gnina = vina
device: auto | cpu | cuda = auto
gpu_id: int | None = None
cnn_scoring: none | rescore | refinement | all = rescore
```

规则：

- `backend=vina` 时 `device` 只能是 `cpu` 或 `auto`；传 `cuda` 直接拒绝。
- `cnn_scoring` 只对 `gnina` 有效；`vina` 带非默认值直接拒绝。
- Vina 继续使用现有 `jobs` 与 `cpu`；GNINA 初期 `jobs=1`，`cpu` 作为 GNINA 的 CPU 线程数。
- `cache_dict()` 加入 `backend`、`scoring`、`cnn_scoring`、`device`；`jobs` 与 `cpu` 继续排除。
- 指纹加入 GNINA 版本和 CNN 权重指纹；同一次任务不混合 Vina 与 GNINA 分数。

### 8.2 执行与解析

- `DockPlan` 增加 `backend`；`_dock_one()` 分流到 `_dock_vina()` 和 `_dock_gnina()`。
- GNINA 二进制用 `VSA_GNINA_BIN` 指定；缺失时返回依赖缺失和安装指引。
- 解析 pose 文件，读取 `CNNscore`、`CNNaffinity`、`minimizedAffinity` 等实际字段；字段缺失时记 `None`，不伪造。
- GNINA 的 GPU 任务走独占租约；Vina 继续走 CPU 有界队列。
- 取消时未开始的配体不再启动，已启动的 GNINA 进程结束并释放租约；失败按配体隔离。

### 8.3 结果字段

Docking manifest 增加：

```json
{
  "engine": "gnina",
  "execution": {
    "device": "cuda:0",
    "cpu_threads": 8,
    "jobs": 1
  },
  "scoring": {
    "vina_score": null,
    "cnn_score": 0.82,
    "cnn_scoring_mode": "rescore"
  }
}
```

Vina 与 GNINA 各自记录，不合并成一个排名。

### 8.4 CPU 预算协调

- 阶段 1 的 `VSA_COMPUTE_CPU_BUDGET` 与现有 `VSA_DOCK_CPU_BUDGET` 暂时分开。
- 本阶段增加统一预算函数，至少保证构象并行与 Vina 同时运行时，两者的 `jobs` 总和不超总逻辑核数。
- 文档写明分开运行时预算会叠加，避免用户同时开满。

## 9. 阶段 4：集成、文档与验收

工期 1–2 天。

- `docs/tools.md` 由 `python tools/gen_tools_doc.py` 生成，`check_tools_doc.py` 逐字节核对。
- `dist/rules/agents/affinity.md` 补设备、精度、A/B/C、checkpoint 与结果可比性边界。
- `dist/rules/agents/docking.md` 补 GNINA 后端、Vina/GNINA 分数不可混排、执行元数据。
- 根 `AGENTS.md` 配置一节补 `VSA_GNINA_BIN` 与 `VSA_COMPUTE_CPU_BUDGET`。
- `tests/test_agent.py` 新增判据后必须在文件末尾 `GROUPS` 登记。
- `tests/test_compute.py` 补 GPU 租约、并行 shard、取消、OOM、无 GPU 的判据。
- `tools/check_all.py` 不加入需要真实 GPU 的判据，保持全量离线可跑。
- 新增 `tools/bench_gpu.py`，真实 GPU 基准独立运行，不进入全量判据。

## 10. 接口变化

### 10.1 `prepare_ligands`

- 增加 `jobs`，默认从 `VSA_COMPUTE_CPU_BUDGET` 取。
- `jobs` 只影响执行，不进入 `job_fingerprint`，否则换并发数会重算整批。

### 10.2 `fit_affinity`

- 增加 `device`、`gpu_id`、`conformer_jobs`、`batch_size`、`split`。
- `conformer_jobs` 不进入构象缓存 key，也不进入训练产物指纹。
- `device` 进入训练产物指纹，保证 A/B 产物分开。

### 10.3 `score_affinity`

- 增加 `gpu_id`；`device` 已存在。
- 推理子进程走 GPU 租约。

### 10.4 `dock`

- 增加 `backend`、`device`、`gpu_id`、`cnn_scoring`。
- Vina 的 `jobs` 与 `cpu` 语义不变；GNINA 初期固定 `jobs=1`。

## 11. 文件清单

| 文件 | 改动 |
|---|---|
| `vsagent/core/agent/compute/manager.py` | `jobs` 分片、父进程汇总、`run_command()`、租约 |
| `vsagent/core/agent/compute/protocol.py` | `shards` 进度、`global_index` |
| `vsagent/core/agent/compute/worker.py` | 适配 shard 工作目录与记录 |
| `vsagent/core/agent/compute/device.py` | 新增 GPU 发现 |
| `vsagent/core/agent/compute/lease.py` | 新增 GPU 租约与陈旧 claim 清理 |
| `vsagent/core/agent/compute/limits.py` | 新增 CPU 预算 |
| `vsagent/core/agent/domain/finetune.py` | `fit_affinity` 设备、并行构象、共享缓存、split、compute 元数据 |
| `vsagent/core/agent/domain/fit_train.py` | GPU 设备、版本输出、checkpoint 设备兼容 |
| `vsagent/core/agent/domain/affinity.py` | `score_affinity` 的 `gpu_id`、租约、实际设备元数据 |
| `vsagent/core/agent/domain/docking.py` | GNINA 后端、参数校验、调度、manifest |
| `vsagent/core/agent/domain/ligand.py` | `prepare_ligands` 的 `jobs` |
| `vsagent/core/agent/validators/output_contract.py` | 校验 compute 元数据 |
| `tests/test_agent.py` | Affinity、Docking、并行参数与产物判据，登记 `GROUPS` |
| `tests/test_compute.py` | GPU 租约、并行 shard、取消、OOM、无 GPU 判据 |
| `tools/check_gpu.py` | 新增环境检查脚本 |
| `tools/bench_gpu.py` | 新增真实 GPU 基准脚本 |
| `docs/tools.md` | 生成物，重新生成 |
| `dist/rules/agents/affinity.md`、`docking.md` | 规则更新 |
| `AGENTS.md` | 配置一节补 `VSA_GNINA_BIN`、`VSA_COMPUTE_CPU_BUDGET` |
| `roles/agents.toml` | 不改；没有新增 Agent 或新工具 |
| `models/DTA/.venv-cuda` | 新增外部环境，不改现有 `.venv` |

## 12. 测试与验收

1. `python tools/check_all.py` 全部通过，离线判据不依赖 GPU。
2. `tools/check_gpu.py` 在目标机器通过，记录 torch、CUDA、DGL、GPU 型号。
3. 同一批输入，`jobs=1` 与 `jobs=8` 的 SDF/PDBQT 文件集合、坐标哈希一致。
4. 46 个超时分子的总耗时从约 46 分钟降到约 `ceil(46 / 8) × 60` 秒，其他 shard 不被阻塞。
5. 强杀一个 shard，其他 shard 完成；重新运行只补被杀 shard 的剩余项。
6. 取消整批后所有 shard 子进程退出，根进度与 shard 记录一致，没有孤儿进程。
7. `jobs` 超过 `VSA_COMPUTE_CPU_BUDGET` 时明确失败；并行时 CPU 不被重复超卖。
8. 两个 GPU 任务竞争时只有一个执行；取消后进程和租约都释放；OOM 明确失败且不污染产物。
9. A0/A1/B/C 四组结果齐全；A1 与 B 在设备对照容差内；C 使用随机划分；三组复用同一批 1,665 个构象。
10. Vina 现有 `jobs`/`cpu` 判据全部回归；GNINA CPU/GPU 都能产出位姿和分数，字段缺失时不编造。
11. artifact 的 `compute` 元数据完整，内容指纹不包含耗时和 `created_at`。
12. `python tests/test_compute.py`、`python tests/test_smoke.py` 通过。

## 13. 风险与工期

- 最大风险是 Blackwell 的 `sm_120` 与当前 DTA 的 torch 2.2.1/DGL 2.1 不兼容。若必须升级 torch/DGL，DTA 代码可能需要适配，时间再加 2–5 天。
- GNINA 二进制、CNN 权重和输出格式是外部依赖；没有二进制时阶段 3 无法开始。
- 机器上已有其他 GPU 进程，租约只能约束 VSAgent 自己，显存检查要留余量。
- RDKit/Meeko 每个并行进程有独立内存，`jobs=8` 要先测峰值内存；默认 8，不直接按 64 线程开满。
- 静态分片仍可能有长尾；先用 `heavy_atoms` 做 LPT，若长尾明显再改成共享任务队列。
- 并行写 SDF/PDBQT 会增加磁盘 I/O；shard 分目录写，父进程只做合并，减少锁竞争。
- `VSA_COMPUTE_CPU_BUDGET` 与 `VSA_DOCK_CPU_BUDGET` 在阶段 3 前是分开的，文档要写明两者同时运行会叠加；阶段 3 收口。
- GPU 侧不并行：单卡上 Affinity 训练、GNINA、推理仍然串行，避免显存竞争和结果互相干扰。
- 工期：阶段 0 1–2 天，阶段 1 3–4 天，阶段 2 4–5 天，阶段 3 3–5 天，阶段 4 1–2 天；合计约 12–18 个工作日，不含 GNINA 安装和 DTA 兼容返工。

## 14. 执行记录

2026-12-11：

- 已完成：CPU 分片与续跑、GPU 发现与租约、`run_command()`、亲和力的设备/切分/批量参数、共享构象缓存、检查与基准脚本、判据与规则。
- `python tools/check_gpu.py` 读到 RTX PRO 5000 Blackwell（48 GB），DTA 环境是 torch 2.2.1+cpu / DGL 2.1.0，CUDA 不可用；A1/B 设备对照未执行。
- 机器上没有 `gnina`，阶段 3 未开始；Vina 路径保持不变。
- 随机切分训练已完成：artifact#13，1330 训练 / 335 验证，RMSE 0.4927、Spearman 0.2158，batch 64、device cpu。它复用同一批 1711 个化合物与 633 个骨架，但设备是 CPU，只能作为 C 组的切分对照，不能当作 GPU/CPU 设备对照结论。
- 用 artifact#13 对 receptor#3 + ligandset#2 真实打分成功：artifact#14（2 个配体）、artifact#15（3 个配体，最佳 pK 8.09）；模型能加载推理，口袋残基数报为 78，与训练一致。
- `python tools/check_all.py` 11 条判据全部通过（agent 5685、compute 39、smoke 6614）。
- 修复打包版 affinity 训练失败：`fit_train.py` 在 `_MEI` 下按 `__file__` 推算不到 `models/DTA`；训练启动现在把解析出的 DTA 根作为 `VSA_DTA_ROOT` 注入子进程，并保留 GPU 租约环境。

2026-12-17：

- 阶段 3 已完成：`dock` 增加 GNINA 后端与 `backend/device/gpu_id/cnn_scoring`，Vina CPU 路径保持不变；GNINA CPU 用 `--no_gpu`，GPU 走独占租约并以 `CUDA_VISIBLE_DEVICES` 限定卡号，结束、失败或取消均释放。
- GNINA 输出解析读取 `minimizedAffinity`、`CNNscore`、`CNNaffinity`，缺失字段记 `None`；manifest 记录 `engine`、`execution`、`scoring`，分析侧按后端、设备与 CNN 模式区分批次，导出记录来源。
- 新增 `docking-gnina` 判据并完成离线验证；本机已安装 `gnina v1.3`，CPU 冒烟通过，阶段 3 剩余的真实 GPU 端到端冒烟待在实际 GPU 任务中执行。
