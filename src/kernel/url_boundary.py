"""裸 URL 与说明文本的边界处理（评论写出侧，Issue #6835）。

GFM/GitCode 的 bare-URL autolink 以空白终止：`.../pull/1（head=a，base=b）`
会把全角括号及其内容一起收进 href，点击后 404。评论写出前在 URL 与紧随的
CJK/全角/中文标点之间补一个空格，链接仍指向纯 URL，说明原样留在正文——
与前端 renderMarkdown 的同名边界规则一致，平台侧渲染（GitCode）因此同样断开。

ASCII 半角括号不处理：URL 本身可含括号，显式 `[文字](URL)` 的收尾括号正是
链接终点，把半角括号当边界会改写合法链接。
"""
import re

# 边界字符集：CJK 部首/汉字、兼容汉字、全角/半角形式、CJK 标点、间隔号、
# 破折号/弯引号/省略号、角分符号/项目符号、竖排与小写形式、CJK 扩展 B 及以后。
_BOUNDARY_CHARS = (
    "\u2E80-\u9FFF"
    "\uF900-\uFAFF"
    "\uFF00-\uFFEF"
    "\u3000-\u303F"
    "\u00B7"
    "\u2010-\u2027"
    "\u2030-\u205E"
    "\uFE10-\uFE1F"
    "\uFE30-\uFE6F"
    "\U00020000-\U0002FFFF"
)

_BARE_URL_CJK_BOUNDARY = re.compile(
    r"(^|[^A-Za-z0-9:/@.\-_~#?&=%+])"
    r"(https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'*+,;=%]+)"
    r"(?=[" + _BOUNDARY_CHARS + r"])"
)


def separate_bare_url_description(text: str) -> str:
    """在裸 URL 与紧随的 CJK/全角/中文标点之间插入空格（幂等，空值原样返回）。"""
    if not text:
        return text or ""
    return _BARE_URL_CJK_BOUNDARY.sub(r"\1\2 ", str(text))