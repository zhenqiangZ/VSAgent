from __future__ import annotations

from rich.text import Text as RichText
from textual.widgets import Static


def text_signature(content: object) -> object | None:
    """给字符串与 Rich Text 算一份可比较的签名。

    Rich Text 的 `==` 只看纯文本、不看样式，颜色变了会被误判成没变，
    所以把每一段的起止位置与样式一起收进签名。
    """
    if isinstance(content, str):
        return ("text", content)
    if isinstance(content, RichText):
        return (
            "rich",
            content.plain,
            content.style,
            content.justify,
            content.no_wrap,
            content.overflow,
            content.end,
            tuple((span.start, span.end, span.style) for span in content.spans),
        )
    return None


def remember_static(widget: Static, content: object) -> None:
    """记下组件已经画出的内容，不触发写入。

    自己实现 `render()` 的组件在构造时只算一次签名，真正的绘制由 Textual
    在挂载后调用 `render()` 完成；构造时组件可能还不在应用上下文里，不能
    在这里调 `update`。
    """
    widget._vsa_text_signature = text_signature(content)  # type: ignore[attr-defined]


def update_static(
    widget: Static,
    content: object,
    *,
    layout: bool = True,
) -> bool:
    """内容与上次相同时跳过写入；固定单行的组件传 `layout=False`。

    `Static.update` 默认每次都会请求一次布局。标题、状态栏与单行列表行的高度
    由样式固定，只改文字不会改变尺寸，跳过布局能省掉一遍整屏重排。
    """
    signature = text_signature(content)
    if signature is not None and getattr(widget, "_vsa_text_signature", None) == signature:
        return False
    widget._vsa_text_signature = signature  # type: ignore[attr-defined]
    widget.update(content, layout=layout)  # type: ignore[arg-type]
    return True
