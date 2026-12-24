# Python 运行时部署清单

`runtime-manifest.json` 是受维护的部署资源，记录平台、Python 主次版本、环境根、
基础前缀、锁文件摘要、声明库、批准程序与系统共享库。源码运行时从仓库包位置加载；
冻结运行时从可执行文件旁边的同一相对位置加载（包内副本只作兜底）。
任务工作区、附件或模型给出的路径不能充当部署清单。

验证发生在与服务脚本相同的 `bwrap` 最小挂载和用户下：解释器、`sys.prefix`、
标准库、site-packages、声明的库导入、批准程序、目录/网络/进程命名空间与只读输入。
探测失败按 `runtime_missing`、`library_unavailable`、`input_unreadable`、
`sandbox_unavailable` 等错误返回；不扫描系统寻找替代解释器，也不安装软件。
资源限制未实施时明确记为 `resources=false`、CPU/内存/进程数/磁盘配额为 `unknown`。
