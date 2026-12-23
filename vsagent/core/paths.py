"""项目数据目录的定位：`corpus/` 与 `runs/` 挂在这个根下面。

**打包后跟着启动目录走**（与 `logs/` 一样，见 `app.py` 的 `configure_file_log`），
源码运行时是仓库根。两者都不按 `__file__` 算——冻结之后它指向 PyInstaller 解包
出来的临时目录（onefile 退出即删），语料与运行产物写进去，每一步都返回成功，
重启之后连目录带索引一起消失：表现是「网页上语料库空了，但功能都正常」。

注意这与 `env.env_file()` / `permission.project_config_directory()` 不是同一类：
那两份是**这份安装**的配置（打包后跟可执行文件走），这里放的是**用户的数据**，
用户在哪个项目目录里干活，数据就落在哪个项目目录里。

`CONFIG_DIRECTORY` 是**用户目录**下那一份（`~/.vsagent`）的名字，状态文件、
连接配置、登记表快照、模型缓存都挂在它下面；项目侧也用它当配置目录名
（`<项目>/.vsagent/tools.toml` 那一份）。
"""

from __future__ import annotations

import sys
from pathlib import Path

__all__ = [
    "CONFIG_DIRECTORY",
    "SURVEY_DIRECTORY",
    "TASK_WORK_DIRECTORIES",
    "WORKSPACE_DIRECTORY",
    "config_home",
    "project_root",
    "workspaces_root",
]

# 用户目录下的配置/状态目录名。
CONFIG_DIRECTORY = ".vsagent"

SURVEY_DIRECTORY = "surveys"

WORKSPACE_DIRECTORY = "workspaces"
"""`~/.vsagent/workspaces`：科研任务的输入、工作、交付与临时目录。"""

TASK_WORK_DIRECTORIES: tuple[str, ...] = ("inputs", "work", "outputs", "tmp")
"""`~/.vsagent/surveys`：结构全景产物。

写它的是 `domain/survey.py`，读它的是网页端的 `/api/survey/<id>`。两侧各写一份
字面量的话，改名之后工具照样写、页面照样 404，而两边都不会报错。
"""


def project_root() -> Path:
    """项目根：源码运行时是仓库根，打包后是启动目录。"""
    if getattr(sys, "frozen", False):
        return Path.cwd()
    return Path(__file__).resolve().parents[2]


def config_home(home: Path | None = None) -> Path:
    """用户目录下那一份数据目录：`~/.vsagent`。"""
    return (home or Path.home()) / CONFIG_DIRECTORY


def workspaces_root(home: Path | None = None) -> Path:
    """任务工作空间的根：`~/.vsagent/workspaces`。"""
    return config_home(home) / WORKSPACE_DIRECTORY
