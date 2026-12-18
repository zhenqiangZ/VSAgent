import sys
from codecs import IncrementalDecoder, getincrementaldecoder
from functools import partial
from typing import Callable

from textual.drivers import web_driver

from vsagent.app import VSAgentApp
from vsagent.core.agent.domain.jobs import reconcile_all


def _lenient_utf8_decoder(encoding: str) -> Callable[[], IncrementalDecoder]:
    # Textual 8.x 的终端驱动按严格 UTF-8 解码 stdin（上游 issue #6456）：终端送来的
    # GBK 字节、管道里的二进制或截断的粘贴都会让增量解码抛出 UnicodeDecodeError，
    # 输入线程随之退出，键盘与鼠标全部失灵。换成替换模式后坏字节变成 U+FFFD，
    # 界面还能继续用。
    return partial(getincrementaldecoder(encoding), errors="replace")


def tolerate_invalid_input() -> None:
    """换掉 Textual 终端驱动的解码器工厂，坏字节不再中断输入线程。"""
    modules = [web_driver]
    if sys.platform != "win32":
        from textual.drivers import linux_driver, linux_inline_driver

        modules += [linux_driver, linux_inline_driver]
    for module in modules:
        module.getincrementaldecoder = _lenient_utf8_decoder


def main() -> None:
    """启动 VSAgent。模型接口参数由应用内 `/model` 填写并存在 `connection.toml`。"""
    if len(sys.argv) > 1 and sys.argv[1] == "--compute-worker":
        from vsagent.core.agent.compute.worker import main as worker_main

        raise SystemExit(worker_main(sys.argv[2:]))
    tolerate_invalid_input()
    reconcile_all()
    VSAgentApp().run()


if __name__ == "__main__":
    main()
