# 性能优化计划

本计划把打包启动优化与界面交互优化作为两条独立工作线，按 P0 → P3 顺序实施并逐项验收。

## 目标与边界

- 启动优化和界面优化分别度量，避免混合变量。
- 保留 `source`、`onedir`、`onefile` 三种运行形态，默认发布使用 onedir。
- 状态层是唯一数据真相；UI 刷新请求可以合并，科研事件、工具状态、证据与持久化事件不能丢失。
- 组件复用限定在同一会话内，跨会话组件树复用暂缓。
- 性能改动不改变工具行为、事件格式、状态文件格式与科研结果语义。
- 先建立基线和压力测试，再按收益和风险顺序实施。

## 当前基线

以下为优化前实测数据，仅用于定位瓶颈：

| 指标 | 当前数据 |
|---|---:|
| 源码首屏启动 P50 / P95 | 701ms / 976ms（30 次） |
| onefile 首屏启动 P50 | 6501ms（5 次） |
| onefile worker 启动 P50 | 7025ms（5 次） |
| 历史会话冷加载 | 约 300ms |
| 大会话 `ses_0001` | 16 条消息、328 个 Part、386 个窗口内组件 |
| 消息重建 P50 / P95 / 最大值 | 536ms / 574ms / 832ms（30 次） |
| 主题刷新 P50 / P95 | 69ms / 165ms |
| 滚动到空闲 P50 / P95 | 45ms / 62ms |
| 合成压力会话首屏加载 | 500～10000 Part 约 2.0～2.1s |
| 合成压力会话重建 P50 | 500～10000 Part 约 1.4～1.5s |
| 大会话 TOML 序列化 | 约 37ms / 497k 字符 |

基线文件：`.probe/benchmarks/ui-baseline.json`、`.probe/benchmarks/startup-*-baseline.json`、`.probe/benchmarks/ui-stress-*.json`。

## P0：基础性能治理

### P0-1 建立性能基线

- [x] P0-1.1 修复并扩展 `tools/bench_ui.py`
  - 补充 `from collections import Counter`。
  - 在 P50、P95 之外增加最大值指标。
  - 验证脚本可直接运行并输出 JSON。
- [x] P0-1.2 新增启动基准脚本 `tools/bench_startup.py`
  - 分别测量源码、onedir、onefile、`--compute-worker`。
  - 使用独立临时 HOME 与状态副本，不读写真实用户状态。
  - 固定首屏判定标准，每组至少重复 30 次。
- [x] P0-1.3 新增合成压力会话生成工具
  - 生成 500、2,000、5,000、10,000 个 Part 的会话。
  - 数据写入 `.probe/`，不写入真实会话。
  - 覆盖文本、推理块、工具卡、Markdown 与产物引用。
- [x] P0-1.4 固化优化前基线
  - 运行真实会话与压力会话基准。
  - 记录启动、重建、主题刷新、滚动、组件数、内存与保存耗时。
  - 保存基线 JSON 供后续同口径比较。

### P0-2 默认改为 onedir 打包

- [x] P0-2.1 修改 `vsagent.spec`
  - 默认生成 onedir 目录产物 `dist/VSAgent/VSAgent`。
  - 保留 onefile 构建方式，不删除便携构建能力。
  - 更新构建命令和说明。
- [x] P0-2.2 检查打包后的路径与资源
  - `project_root()`、`.env`、`web/`、`dist/AGENTS.md`、`dist/rules/`。
  - `fit_train.py`、`models/DTA`、网页服务资源路径。
  - 规则文件与 `.env` 的复制位置。
- [x] P0-2.3 建立 source、onedir、onefile 三种形态验证
  - 首屏启动时间。
  - TUI 基本交互、网页端启动、状态文件读写。
  - 规则文件加载与 `--compute-worker` 入口。

### P0-3 分批验证并排除重型依赖

- [x] P0-3.1 定位重型依赖进入打包分析的入口
  - 检查 `build/vsagent/Analysis-00.toc` 与 `warn-vsagent.txt`。
  - 记录 `torch`、`transformers`、`dgl`、`torchdata` 的引入来源。
- [x] P0-3.2 完成 A/B/C/D 四组打包对照
  - A：onefile + 全部依赖。
  - B：onedir + 全部依赖。
  - C：onefile + 精简依赖。
  - D：onedir + 精简依赖。
  - 记录体积、首屏启动、worker 启动和功能检查结果。
- [x] P0-3.3 分阶段排除依赖
  - 优先验证并排除 `torch`、`dgl`、`torchdata`。
  - 检查 `transformers` 是否仅训练脚本使用。
  - `fastembed`、`onnxruntime`、`sklearn` 逐个验证，不直接排除。
  - `numpy`、`scipy`、`rdkit` 暂时保留。
  - 使用真实导入名，例如 `sklearn`。
- [x] P0-3.4 检查外部子进程环境隔离
  - 检查打包程序启动外部 DTA 解释器时的 `LD_LIBRARY_PATH`、`_MEIPASS`、`PYTHONPATH`。
  - 验证外部 `.venv/bin/python` 导入 `torch`、`dgl` 正常。

### P0 打包实验结果

| 实验组 | 形态 | 依赖 | 体积 | 首屏 P50 |
|---|---|---|---:|---:|
| A | onefile | 全量 | 397MB | 6753.7ms |
| B | onedir | 全量 | 1.2GB | 940.6ms |
| C | onefile | 精简 | 166MB | 3141.6ms |
| D | onedir | 精简 | 445MB | 875.7ms |

精简依赖默认排除 `torch`、`dgl`、`torchdata`、`transformers`，保留 `fastembed`、`onnxruntime`、`numpy`、`scipy`、`rdkit`。设置 `VSA_PYINSTALLER_EXCLUDES=` 可恢复全量构建；默认构建方式为 onedir，设置 `VSA_BUILD_MODE=onefile` 可构建便携版本。

### P0-4 消除不必要的全量 rebuild

- [x] P0-4.1 盘点 rebuild 调用点
- [x] P0-4.2 定义局部刷新接口
  - `refresh_session_header()`
  - `refresh_model_indicator()`
  - `refresh_session_list()`
  - `refresh_message_delta()`
  - `refresh_research_delta()`
  - `rebuild_session()`
- [x] P0-4.3 替换命令和事件中的全量重建调用
- [x] P0-4.4 增加 rebuild 次数回归断言
  - 模型切换、推理强度切换、重命名、主题切换、展开工具卡不重建。
  - 切换会话允许重建。

## P1：界面渲染与事件调度

- [x] 建立统一 `UIRefreshCoordinator`
  - 事件归并、脏标记、会话隔离、最大等待时间。
  - 权限请求、错误、任务完成、用户输入立即刷新。
  - 流式正文先保持 50ms 并测量；高频工具进度 80～100ms 合并；科研主题更新 100～200ms 合并。
  - 隐藏侧栏只记脏标记；会话切换取消旧会话刷新。
  - 只合并 UI 渲染请求，科研事件完整进入状态层与持久化。
  - 实现位于 `vsagent/screens/ui_refresh.py`，界面接线在 `ChatScreen`，回归组 `ui-refresh`。
- [x] 同会话 keyed 增量更新
  - 按消息 ID、Part ID 增量增删替换。
  - 只在当前会话内复用组件树，切换会话清理并保留轻量视图状态。
  - 清理延迟任务、定时器与事件订阅。
  - 实现位于 `MessagesPane.refresh_delta` 与编号索引表，回归组 `keyed-update`。
- [x] 折叠内容延迟构建
  - 折叠时只建摘要，展开时再构建详细参数、结果、Markdown 与产物详情。
  - 使用 `batch_update()` 与局部刷新减少重复布局。
  - 折叠块与工具卡明细在首次展开时创建，回归组 `lazy-fold`。
- [x] 批量提交组件更新与滚动锚点保护
  - 定义 `ScrollAnchor(message_id, part_id, offset, follow_bottom)`。
  - 历史加载、展开工具卡与流式追加时保持阅读位置。
  - 锚点实现位于 `MessagesPane`，回归组 `scroll-anchor`。

## P2：长会话与状态持久化

- [x] profiling 后的 Markdown 增量渲染
  - 先测量单次更新耗时与消息长度关系。
  - 缓存已完成块，仅重新解析未完成块，流式结束时完整校正。
  - 基准工具 `tools/bench_markdown.py`：已完成块前缀 1k、5k、20k 字符时，流式单次解析长度稳定在约 40～47 字符、解析耗时约 0.2ms；单个未完成文本段随长度增长；流式结束完整解析一次。回归组 `markdown-incremental`。
- [x] 动态历史消息挂载窗口
  - 在滚动锚点保护与延迟构建完成后调整。
  - 页大小与挂载预算按终端高度缩放，终端尺寸变化后重新平衡窗口，回归组 `history-window`。
- [x] 主题与产物增量索引
  - 减少 `refresh_topics()` 与产物行的全量遍历。
  - 封存主题与步索引按事件增量追加，侧栏产物清单按会话事件与未封存步骤缓存，回归组 `topic-index`。
- [x] 自动保存版本管理
  - 引入 `state_revision`、`persisted_revision`、`dirty_sessions`、`save_in_progress`。
  - 无状态变化跳过保存；只保存脏会话。
  - 保存完成后只标记本次快照版本。
  - 保留任务结束、正常退出、重要产物提交时的强制保存。
  - 部分自动保存按脏会话与全局变化判断是否写盘，回归组 `save-version`。
- [x] 10,000 Part 压力测试与内存增长验证
  - 基准工具 `tools/bench_stress.py`：10,000 Part / 2,500 条消息下，虚拟化后初始挂载 10 条消息、186 个组件，窗口最大约 20 条消息，重建约 0.6s，向上补批与切回会话后窗口回到尾部。
  - 内存：加载后 RSS 约 105MB，滚动预热后约 123MB，连续切换会话周期约 131～137MB，预热后增长约 6MB；最大事件循环延迟约 0.44s。

## P3：按 profiling 结果决定

- [x] 消息列表虚拟化
  - 长会话按小页虚拟化挂载，窗口控制在约两页消息；短会话保持原页大小。回归组 `message-virtualization`。
- [x] 后台快照保存
  - 实时快照在事件循环线程生成，写入磁盘移到工作线程，避免写盘阻塞界面。
  - 同一会话连续提交按目标文件合并为最后一份，结束时刷新并保留 `running=false`，退出时取消未完成任务。
  - 回归组 `background-snapshot`。
- [x] 更深层的 Textual 渲染优化
  - 新增 `vsagent/widgets/render_cache.py`，按文本内容与 Rich Text 样式签名跳过未变化的写入。
  - 步行、左栏主题行、主题头工具开关、状态栏、输入区状态行、侧栏分节标题与工具卡省略行等固定单行组件改用 `layout=False`，避免只改文字时触发整屏布局。
  - 主题头说明行颜色、历史提示显隐与侧栏开关只在取值变化时写入；回归组 `render-update`。
  - 压力会话上主题刷新到空闲 P50 约 42ms（此前单次基准约 130ms），其中刷新等待布局由约 118ms 降到约 30ms。
- [x] 跨会话组件缓存
  - `MessagesPane` 保留最近 `MAX_CACHED_SESSIONS = 3` 个离开会话的组件树、主题/步/工具展开状态、挂载窗口与滚动位置；切走时停掉旧会话定时器，切回时复用原组件并同步离开期间的消息变化，超出上限按最久未用淘汰。
  - 保留的组件用 `-session-cached` 隐藏并排除在 `MessagesPane.walk_children` 查询之外；删除会话时清理对应缓存，回归组 `session-cache`。
  - 10,000 Part 压力会话切换周期约 0.52～0.56s（首次切换约 1.50s），切换周期 RSS 140～141MB，预热后增长约 1.1MB，最大事件循环延迟约 0.40s。
- [x] 独立进程保存
  - `SessionManager.save_to_toml_async()` 用 fork 子进程继承此刻的会话内存，由子进程捕获快照、序列化 TOML 并原子写盘，父进程只等待结果并确认版本；同步保存与子进程写入仍由同一把写锁排序，取消时等子进程写完再传播。
  - 10,000 Part 压力状态完整异步保存约 0.96s，期间事件循环最大延迟约 0.7ms（同步保存约 0.90s 且全程占用主进程）；回归组 `process-save`、`save-version`。

## 验收标准

| 指标 | 当前基线 | 目标 |
|---|---:|---:|
| 打包启动 | worker 6.68s，需重新建立首屏基线 | 首屏不超过 1.5s |
| 消息重建 P50 | 423ms | 不超过 150ms |
| 消息重建 P95 | 825ms | 不超过 250ms |
| 主题刷新 | 55ms | 不超过 20ms |
| 滚动响应 | 40ms | 不超过 30ms |
| 模型切换 rebuild 次数 | 0 | 0 |
| 主题切换 rebuild 次数 | 0 | 0 |
| 无变化自动保存写盘次数 | 周期执行 | 0 |
| 流式输出合并等待 | 50ms | 不超过 100ms |
| 科研事件丢失 | 未测量 | 0 |
| 跨会话状态污染 | 未测量 | 0 |
| 10,000 Part 压力会话 | 重建 0.6s，挂载 10～20 条消息，切换周期 RSS 131～137MB，最大循环延迟 0.44s | 可滚动、可切换、无明显事件循环阻塞 |

每组性能测试在相同硬件、终端尺寸、会话数据、Python 和 Textual 版本下重复至少 30 次，记录 P50、P95 和最大值。
