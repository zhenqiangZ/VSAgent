import os
from pathlib import Path
import shutil

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    get_package_paths,
)

root = Path(SPECPATH)
_build_mode = os.environ.get("VSA_BUILD_MODE", "onedir").strip().lower()
if _build_mode not in ("onedir", "onefile"):
    raise SystemExit(f"VSA_BUILD_MODE 只能是 onedir 或 onefile：{_build_mode!r}")
# 默认排除只在外部 DTA 解释器里使用的重型训练依赖；设置空串可恢复全量构建。
if "VSA_PYINSTALLER_EXCLUDES" in os.environ:
    _extra_excludes = tuple(
        item.strip()
        for item in os.environ["VSA_PYINSTALLER_EXCLUDES"].split(",")
        if item.strip()
    )
else:
    _extra_excludes = ("torch", "dgl", "torchdata", "transformers")

# 静态资产要跟着包走。`web/` 是网页端（index.html / pages / assets），
# 加进 `datas` 之后冻结产物里才有它——`service.web_root()` 按 `sys._MEIPASS` 找。
# 漏了它的话服务照常起来，只是页面 404，而 `open_viewer` 仍给得出地址，
# 现象看着像「前端没写」，实际是没打进去。所以打包后要查
# `build/vsagent/Analysis-00.toc`（不是 `strings`，PKG 段是压缩的）。
datas = [
    (str(root / "vsagent" / "styles" / "app.tcss"), "vsagent/styles"),
    (str(root / "web"), "web"),
]

# 每个角色装哪些工具由 `roles/agents.toml` 定。漏了它不会报错：`_read()` 把缺失
# 当成空配置，`core.orchestrator` / `core.worker` 退化成空名单，请求里就不带任何
# 工具定义，模型于是把工具调用写进正文（形如 `<｜｜DSML｜｜ invoke>`），界面上
# 看着像「模型直接出错」。`agents.py` 现在会在两档为空时抛 `ConfigError`，但那份
# 校验只有在文件进了包之后才看得见正确的配置，所以这一条必须跟着打包。
datas.append(
    (
        str(root / "vsagent" / "core" / "agent" / "roles" / "agents.toml"),
        "vsagent/core/agent/roles",
    )
)

# `fit_affinity` 把 `fit_train.py` 当脚本交给 DTA 环境的解释器跑，路径是
# `Path(__file__).with_name("fit_train.py")`。冻结后 `__file__` 指向解包目录，
# 而脚本本身不会被 import、因此不在 PYZ 里，于是子进程报
# `can't open file '/tmp/_MEI.../vsagent/core/agent/domain/fit_train.py'`。
# 它一行都不 import torch/rdkit，整份放进 datas 即可。
datas.append(
    (
        str(root / "vsagent" / "core" / "agent" / "domain" / "fit_train.py"),
        "vsagent/core/agent/domain",
    )
)

# 部署运行时清单：只记录已核验环境的身份、库与批准程序。冻结后优先读取
# 可执行文件旁边那一份；包内的副本只作兜底，工作目录里的同名文件不生效。
_runtime_manifest = root / "runtime" / "python" / "runtime-manifest.json"
if _runtime_manifest.is_file():
    datas.append((str(_runtime_manifest), "runtime/python"))

# 规则文件也要进包：`AGENTS.md` 是许可与四个确认点，`rules/` 下是全局不变式、
# 角色规则、阶段规则与参考材料四档。规则的唯一一份在 `dist/`（与打包产物同一个目录，
# 仓根不保留副本），这里从 `dist/` 取，冻结后由 `datas` 放进 `_MEIPASS` 兜底。
# 漏了不会报错：`read_rule` 读不到返回空串，程序照常运行，只是模型少读几档规则。
# `tests/verify_exe.py` 会逐个条目与这份规则比对字节，打包后跑一次就能发现。
_RULES_EXCLUDED = "rules/references/write-probe.txt"
"""受保护的测试副本：不是正式参考资料，不随包分发。

它被 `CHAT_REFERENCE_PROTECTED` 挡着删不掉，但打包清单可以只排除这一个相对路径；
九份正式主题照常进包。两路（包内 `datas` 与程序旁复制）都用这一个常量。
"""

datas += [
    (str(root / "dist" / "AGENTS.md"), "."),
    (str(root / "dist" / "rules"), "rules"),
]

# 第三方包**自己带的**数据文件不会自动进包：`_pyinstaller_hooks_contrib` 里没有 meeko 钩子，
# 而 meeko 是按 `Path(__file__).parents[0] / "data" / "params"` 与 `files("meeko") / "data"`
# 找那些 json / toml 的。冻结后这两个路径都指到 `_MEIPASS/meeko/...` 底下，不把文件带进去
# 就是个空目录。现象是 `prepare_receptor` 抛
# `ValueError: names passed to 'load_atom_params' need to suffixed with .json ... name was ad4_types`
# —— `preparation.py` 在类体里拿 `params_dir.glob("*.json")` 建 `packaged_params`，
# 扫不到文件就成空字典，于是默认值 `load_atom_params="ad4_types"` 谁都认不出来。
# 这还不是最后一处：`polymer.py` 之后还要读 `template_charges.json` 等三个，所以整个
# `data/` 都得带。`subdir="data"` 收 12 个文件（4 个顶层 json + params 下 8 个 + metal_vdw.toml）。
datas += collect_data_files("meeko", subdir="data")

# PLIP 与 openbabel 的数据、动态库。冻结版里 `from plip.structure.preparation import
# PDBComplex` 会抛 `ValueError: not enough values to unpack (expected 2, got 1)`，
# 源码环境同一次导入正常。那一行来自 `pybel._formatstodict`：它把每个格式拆成
# 「名字 -- 说明」，拆不出两个值时当场抛出。格式表由插件提供，而插件
# （`openbabel/lib/openbabel/<版本>/*.so`）既不在 `collect_data_files` 的结果里
# （它跳过 .so），也不在 `collect_dynamic_libs` 的结果里（只扫 `lib/` 第一层）。
# 少了它们，openbabel 加载不到任何格式，导入期就崩在这一行。
datas += collect_data_files("plip")
datas += collect_data_files("openbabel")
binaries = collect_dynamic_libs("openbabel")

_, _openbabel_dir = get_package_paths("openbabel")
_plugin_root = Path(_openbabel_dir) / "lib" / "openbabel"
datas += [
    (str(item), str(Path("openbabel/lib/openbabel") / item.parent.name))
    for item in sorted(_plugin_root.glob("*/*.so"))
]

# RDKit 的 `Data/` 目录。PyInstaller 自带与 `_pyinstaller_hooks_contrib` 里都没有 rdkit 钩子，
# 冻结后 `_MEIPASS/rdkit/` 底下只有 `Chem` / `DataStructs` / `ForceField` / `Geometry` /
# `ML` 与 `rdBase.so`，没有 `Data`。`RDConfig.RDDataDir` 由 `rdkit.__file__` 推出来，
# 指到 `_MEIPASS/rdkit/Data`，于是 `pharmacophore._factory()` 抛
# `OSError: File: /tmp/_MEI.../rdkit/Data/BaseFeatures.fdef could not be opened.`
# 药效团构建与筛选都走这一处（`pharmacophore.py` 的 `feature_points`），
# `build_pharmacophore` 要先生成完全部构象、再逐个叠合，到提特征这一步才抛出——
# 前面几分钟的计算全部白做，界面上还停在「执行中」。整个 `Data` 只有 38 个文件、
# 2 MB，一次收齐，省得以后哪个 RDKit 功能又要读里面的 `Crippen.txt` 或 `Pains`。
datas += collect_data_files("rdkit", subdir="Data")

a = Analysis(
    [str(root / "vsagent" / "__main__.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    # worker 由 exe 的隐藏入口 `--compute-worker` 拉起，jobs 又在 worker 里按任务名
    # 动态导入；不显式列出时，冻结产物里可能没有这两个模块，表现是子进程一启动就
    # `ModuleNotFoundError`，父进程重试几次后报计算进程连续没有进展。
    hiddenimports=[
        "vsagent.core.agent.compute.worker",
        "vsagent.core.agent.compute.jobs.prepare",
        "vsagent.core.agent.compute.jobs.conformers",
        # 动态导入的 CLI 业务模块与结构读取后端，不依赖源码树兜底。
        "vsagent.core.preparation.cli",
        "vsagent.core.preparation.io",
        "vsagent.core.preparation.curation",
        "vsagent.core.preparation.ligand",
        "vsagent.core.preparation.reference",
        "vsagent.core.preparation.conversion",
        "vsagent.core.preparation.receptor",
        "vsagent.core.preparation.products",
        "vsagent.core.preparation.validation",
        "vsagent.core.preparation.batch",
        "vsagent.core.preparation.types",
        "vsagent.science.structure",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=list(_extra_excludes),
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

# 清单里去掉那一个受保护的测试副本；其余 `rules/` 条目原样保留。
a.datas = [
    item for item in a.datas if item[0].replace("\\", "/") != _RULES_EXCLUDED
]

if _build_mode == "onedir":
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="VSAgent",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="VSAgent",
    )
    _rules_target = Path(DISTPATH) / "VSAgent"
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="VSAgent",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        runtime_tmpdir=None,
        console=True,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    _rules_target = Path(DISTPATH)

# 规则在 `dist/`，与默认输出目录是同一个地方，所以默认打包不需要复制。
# onedir 的可执行文件在 `DISTPATH/VSAgent/` 里，规则要复制到它旁边；
# 换一个 `--distpath` 时两份都要带过去，否则「旁边优先」这条路径没有被覆盖到。
_rules_source = root / "dist"
_rules_target.mkdir(parents=True, exist_ok=True)


def _skip_excluded(directory: str, names: list[str]) -> set[str]:
    """复制的第二路也要排除同一个测试副本；只认 `references/` 这一层的那一个名字。"""
    here = Path(directory).resolve()
    try:
        relative = here.relative_to((_rules_source / "rules").resolve()).as_posix()
    except ValueError:
        return set()
    if relative == "references" and Path(_RULES_EXCLUDED).name in names:
        return {Path(_RULES_EXCLUDED).name}
    return set()


if _rules_source.resolve() != _rules_target.resolve():
    shutil.copy2(_rules_source / "AGENTS.md", _rules_target / "AGENTS.md")
    shutil.copytree(
        _rules_source / "rules",
        _rules_target / "rules",
        dirs_exist_ok=True,
        ignore=_skip_excluded,
    )

# `.env` 由部署环境提供，不随包复制，避免将凭据打进产物。

# 运行时清单放到可执行文件旁边的固定部署位置，不读取启动工作目录里的同名文件。
_runtime_manifest_target = _rules_target / "runtime" / "python"
_runtime_manifest_target.mkdir(parents=True, exist_ok=True)
if _runtime_manifest.is_file():
    shutil.copy2(_runtime_manifest, _runtime_manifest_target / "runtime-manifest.json")
