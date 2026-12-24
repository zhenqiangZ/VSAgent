"""统一入口：CLI 分流只依赖标准库；UI 与作业登记仅在真正需要时加载。"""

import sys


def main() -> None:
    """标准 Python 可 `-m vsagent --prepare ...`；冻结入口由其 spec 别名转发。"""
    args = sys.argv[1:]
    if args[:1] == ["--prepare"]:
        from vsagent.core.preparation.cli import main as prepare_main

        raise SystemExit(prepare_main(args[1:]))
    if args[:1] == ["--compute-worker"]:
        from vsagent.core.agent.compute.worker import main as worker_main

        raise SystemExit(worker_main(args[1:]))
    _run_ui()


def tolerate_invalid_input() -> None:
    """UI 使用前的终端解码容错，延迟到该路径；保留原有行为。"""
    from codecs import getincrementaldecoder
    from functools import partial
    from textual.drivers import web_driver

    def decoder(encoding: str):
        return partial(getincrementaldecoder(encoding), errors="replace")

    modules = [web_driver]
    if sys.platform != "win32":
        from textual.drivers import linux_driver, linux_inline_driver
        modules += [linux_driver, linux_inline_driver]
    for module in modules:
        module.getincrementaldecoder = decoder

def _run_ui() -> None:
    from vsagent.app import VSAgentApp
    from vsagent.core.agent.domain.jobs import reconcile_all

    tolerate_invalid_input()
    reconcile_all()
    VSAgentApp().run()


if __name__ == "__main__":
    main()
