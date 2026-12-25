# 合成角色 × 模式快照（中文规则样例）

> 仅合成夹具；不包含真实用户内容，不是产品提示词模板。

## principal_session（主会话）
当前为主会话。工作目录：/tmp/rt5-synthetic/principal_session/work。
本次获准输入：artifact#1（file，只读）；artifact#2（report_dir，入口 report.md，只读）。
交付目录：/tmp/rt5-synthetic/principal_session/outputs。
可用运行环境：合成受控 Python 3.12.11（已验证）；资源限制未验证。
只使用本次确认可用的对象和位置；原件保持只读。

## task_subrole（任务子角色）
你正在独立的任务工作空间中执行当前委派。
当前工作目录：/tmp/rt5-synthetic/task_subrole/work。
本次获准输入：artifact#1（file，只读）；artifact#2（report_dir，入口 report.md，只读）。
交付目录：/tmp/rt5-synthetic/task_subrole/outputs。
可用运行环境：合成受控 Python 3.12.11（已验证）；目录、网络、进程隔离已验证。
目录报告优先从声明入口读取；临时程序与中间结果放在工作目录。

## maintenance（维护模式）
当前为维护模式，工作范围以本次授权为准。
当前工作目录：/tmp/rt5-synthetic/maintenance/work。
本次获准输入：artifact#1（file，只读）。
交付目录：/tmp/rt5-synthetic/maintenance/outputs。
未验证的能力不声明为已启用。

## no_tools（无工具角色）
当前角色未启用工具，仅根据对话中已提供的内容回答。
本次获准输入：artifact#1（file，只读，仅作为对话上下文引用）。
不得声称可访问未提供的位置或执行命令。
