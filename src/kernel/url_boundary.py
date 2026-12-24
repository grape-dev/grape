import re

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
    if not text:
        return text or ""
    return _BARE_URL_CJK_BOUNDARY.sub(r"\1\2 ", str(text))
