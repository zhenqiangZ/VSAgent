# AGENTS.md

This file provides guidance to the AI agent when working with code in this repository.

本文件是编码指引，主控与子 agent 都不读它，`dist/AGENTS.md` 同样只给人读。运行时规则只在 `dist/rules/`：三份全局不变式在 `global/`，角色规则按角色名取 `agents/<角色>.md`（主控以 `principal.md` 为准），阶段规则按子目标取 `stages/<阶段>.md`，由 `vsagent/core/agent/roles/prompt.py:stable_prefix()` 装配、`vsagent.spec` 打包；两份 AGENTS.md 不要互相复制或移动。用户说「AGENTS.md」指根目录这份，重读再继续。

## 强制规则

细则见 `CODEBUDDY.md`；下面是最容易违反、违反后返工代价最大的部分。

- 回答、文档、注释用中文，identifier 保留英文原名；用两个及以上汉字的完整词（崩溃、终止、判定、推断、抛出、挂起），不用单字版本。不用「不是…而是…」「要…而不是…」对比句式，不写总结与总起，不用「落地」「钉死」「对齐」这类黑话；禁用字：栈、落、死、拆、契约、偏。
- 注释解释「为什么这么写」，不重复代码做了什么。
- Python 文件不写文件头 docstring，不写 shebang。
- import 不包 try-except，需要的库直接 import；可选依赖在函数体里延迟导入（见「架构红线」）。
- 出错就地崩溃，不捕获、不做降级；不写 mock、假数据，或只为让测试通过的绕过。
- 修改代码只用文件编辑工具，不用 sed / perl / heredoc / Python 脚本改代码；不在 Bash 里内联超长命令或脚本，脚本先写成文件。
- 临时产物写 `.probe/`（已 gitignore），不读写 `/tmp`。
- 功能实现后立刻跑相关判据并迭代到通过，停在「请用户测试」不算完成。
- 以疑问句结尾的消息是问题，只回答；不追加方案，不反问。
- 不用 Git 回滚代码；要恢复到上一个状态，用编辑工具手动改。
- 不手写 parser 解析成熟文件格式；不为省依赖自己实现已有库。
- 不用 ASCII Art 画图；需要图时用 mermaid。
- 先把代码读完再动手，不擅自进入 plan mode。
- 提交信息用「范围：一句话」的中文格式，正文写清动机与影响，不加署名行；例：「口袋：移除预测来源，只留配体、复合物与先验」。
- 提交前跑 `python tools/check_repo.py --staged`（凭据扫描只看暂存区）；只按文件名暂存，不用 `git add -A`，未跟踪的临时脚本与 `.env` 不要提交。

## 运行与判据

Python 3.12，依赖在仓库根 `.venv/`。不要引入 pyproject / setup.py / pytest / ruff / mypy / Makefile；测试是直接跑的脚本。本机判据用 `.venv/bin/python`（下文命令里的 `python` 都指它）；系统 `python` 没有 textual，直接跑会 ModuleNotFoundError。

- 全量判据：`python tools/check_all.py`，按固定顺序跑完默认的 11 条判据，遇错即停。`--list` 列判据，`--only <子串>` 过滤。`check_retrieval.py`、`check_demo_data.py`、`tests/test_bench_ui.py` 与网页界面那条（`check_web_ui.js`，要 playwright）不在默认列表里，改了对应区域要单独跑；其中 `test_bench_ui.py` 在 CI 内核 job 里会跑。
- 内核判据：`python tests/test_agent.py`；`--list` 看组名，`--only permission`、`--only hooks-in-loop` 只跑匹配组。`python tests/test_smoke.py` 是界面加内核的超集，改内核后跑它一个就够。
- 计算判据：`python tests/test_compute.py` 验事件循环不被阻塞、单条超时、失败隔离与取消后续跑；改 `core/agent/compute/` 后单独跑它，`test_smoke.py` 不含这一组。
- 导入顺序：同一进程先加载 PLIP（openbabel）再导入 RDKit 会段错误；`--only pose` 里先跑真实 PLIP 再跑 pose-resolver 会触发，相关组要分开运行。
- 新增判据：函数写进 `tests/test_agent.py` 后，还要到文件末尾的 `GROUPS` 元组登记一行；漏登记时全量与 `--only` 都跑不到它，看起来照样通过。
- 依赖都在 `requirements.txt` 一份里（含化学、语义、亲和力与 Linux 打包）；部分断言需要 gemmi，缺依赖会当场抛错；用「缺依赖就跳过」掩盖过去等于让出覆盖。
- 测试全程离线：`test_agent.py` 默认设 `VSA_ROUTE=off`、`VSA_VALIDATE=off`、`VSA_SAR=off`，模型走 `FakeModelServer`；只有 `python debug_tools.py` 打真实网络。
- 启动：`python -m vsagent`。网页：`python -m vsagent.core.web`（默认端口 8860）。
- 前端：`cd viz && npm install && npm run build`，再把 `viz/build/viewer/*.js` 复制到 `web/vendor/`；`playwright` 与 `pngjs` 在 `viz/package.json` 的 devDependencies，浏览器用 `cd viz && npx playwright install chromium` 安装。`NODE_PATH=viz/node_modules node tools/check_web_ui.js`。
- 打包按 Linux 配置：默认 `pyinstaller --clean vsagent.spec` 生成 onedir `dist/VSAgent/VSAgent`，`VSA_BUILD_MODE=onefile` 生成便携版本；默认排除训练重型依赖，`VSA_PYINSTALLER_EXCLUDES=` 可恢复全量构建。不配置 Windows；`tests/verify_exe.py` 依赖 pywinpty，不在当前环境范围内。CI 只有 Ubuntu 两个 job，不要加没在本机跑过的 job。

## 配置

- 没有必填环境变量，应用可直接启动。`.env` 在仓库根、已 gitignore、没有示例文件；`vsagent/env.py:load_env()` 用 `override=False`，真实环境变量优先。打包产物留在仓库里时（`dist/VSAgent`）读仓库根这一份，被挪出仓库后读 exe 旁边那一份，`vsagent.spec` 打包时会把仓库根 `.env` 复制过去。
- 模型接口不读 `.env`：应用内 `/model` 写入 `~/.vsagent/connection.toml`（权限 0600）。
- 核心依赖：`uv pip install --python .venv/bin/python --index-strategy unsafe-best-match -r requirements.txt` 一次安装化学、语义、亲和力与 Linux 打包依赖；语义模型还要显式下载 `python -m vsagent.core.embed download`（约 255MB，不自动下载）；`vina` 与 `autogrid4` 放在 PATH 或 `.venv/bin`；亲和力模型代码与权重放在 `models/DTA`，与主环境共用 `.venv`，不再单独建环境。
- 外部程序用 `VSA_VINA_BIN`、`VSA_GNINA_BIN`、`VSA_AUTOGRID_BIN`、`VSA_DTA_*` 指定；缺失时对应工具返回安装指引。网页端口用 `VSA_WEB_PORT`。对接总 CPU 预算用 `VSA_DOCK_CPU_BUDGET`（默认逻辑核数），`jobs × cpu` 不得超过它；配体准备与构象生成的并行预算用 `VSA_COMPUTE_CPU_BUDGET`（默认 8），两者同时运行时相加。GPU 租约根用 `VSA_COMPUTE_HOME`（默认 `~/.vsagent/compute`），GPU 发现命令用 `VSA_NVIDIA_SMI`。

## 架构红线

- `core/` 不 import textual；`core/agent/` 不认识界面，只通过 `EventBus` 发事件，界面翻译在 `ChatScreen`。
- 领域层重依赖（rdkit / meeko / gemmi / fastembed / torch）不在顶层 import；`domain/chemistry.py` 是守门人，`tests/test_agent.py` 用 AST 断言这一条。DTA 用主环境解释器通过子进程调用，主仓不 import torch。
- CPU 密集的配体准备与构象生成走 `core/agent/compute/`：具体计算在 worker 进程里，父进程只读进度与登记产物；`jobs>1` 时按重原子数分片、各分片跑独立 worker，父进程汇总记录并把分片产物复制回根目录。预览性质统计（最多 32 条）在主进程，直接文件清洗、筛库与叠合走 `asyncio.to_thread`。同步循环里不要直接 `await`；单条超时靠看门狗终止进程组，`asyncio.wait_for` 拦不住。打包后 worker 走隐藏入口 `--compute-worker`。
- 所有会话共享同一个事件循环：领域工具里的同步网络、文件读写、解析、计算与子进程调用都要经 `asyncio.to_thread` 或 compute worker，不能在协程里直接执行。
- GPU 只给亲和力训练与打分、GNINA 对接：先 `compute/lease.py` 拿原子租约，再通过 `CUDA_VISIBLE_DEVICES` 限定卡号，结束在 `finally` 释放；没有租约不要直接起 GPU 进程，也不要自行改 `nvidia-smi` 探测。
- `domain/http.py` 是领域工具的唯一网络出口，测试整体替换它；新增领域请求走这里。
- `core/paths.py:project_root()`：源码运行是仓库根，打包后是启动目录，不能按 `__file__` 算；`corpus/`、`runs/`、`logs/` 都以它为根。
- 状态真相是 `~/.vsagent/state.toml`，写入走原子替换；网页端每个请求重新读磁盘，没有 websocket。
- Web 路由的唯一真相是 `core/web/routes.py` 的 `SPEC`，包内服务与 `tools/serve_web.py` 都从它取，不另写一份。
- 能力层已删除：路由直接指向八个专业角色名（主控之外），工具名单在 `vsagent/core/agent/roles/agents.toml`，角色说明在 `vsagent/core/agent/roles/catalog.py`；不再引入能力名或能力路由。

## 工具与产物约定

- 新增领域工具：模块里加 `domain_tools()` → 需要时补 `domain/__init__.py` 的 `__all__` → 在 `roles/agents.toml` 加进实际使用它的角色名单 → 在 `debug_tools.py` 的 `CALLS` 按依赖顺序补一行 → 逐条对 `domain/__init__.py` 的九条纪律。`tools/check_agents.py` 会抓出没进任何名单的领域工具。主控档与 `worker` 档各有工具预算（`tools/check_toolset.py`，8600 / 5300 token），领域工具不要塞进 `orchestrator`。
- 工具说明按固定四段写：首段问句以「？」结尾，随后 `输入：`、`输出：`、`边界：` 各一段；整段不超过 900 字，单参数说明不超过 160 字，不写内部类名或模块名。`tools/check_tool_descriptions.py` 按这个格式逐条检查。
- `domain/all_tools.py:domain_tools()` 的拼接顺序会影响模型的选择，改动前先想清楚。
- 依赖注入是声明式的（`primary_argument`、`context_argument`、`task_argument`、`evidence_argument` 等类属性）；不要在手写 `run()` 里断言并自行抛出，内核统一返回「内核装配问题」。
- 失败返回 `ToolResult(failed=True, output=...)`，不抛异常；`RetryableToolError` 只标瞬时故障，工具层只重试 1 次，domain 层不许用 `except Exception` 把它包成永久失败。
- 返回值要有预算：长清单按条数截断，并在末尾写明还剩多少、怎么取到；截断实现只保留一份。
- 登记工具只收 handle，不收路径（少数以工具 schema 为准）；纯查询不声明 `context_argument`；RMSD、Tanimoto、接触距离这类数用代码算。
- `docs/tools.md` 是生成物，不要手改；改完工具或角色配置跑 `python tools/gen_tools_doc.py`，`check_tools_doc.py` 逐字节比对。新增领域模块要在 `gen_tools_doc.py` 的 `MODULE_TITLES` 补标题，否则生成时直接 KeyError。
- `dist/AGENTS.md` 与 `dist/rules/` 已纳入版本控制并由 `vsagent.spec` 打包；改规则后跑 `python tests/test_agent.py --only rules` 核对编码与分档。
