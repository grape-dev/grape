import json

from fastapi.responses import JSONResponse


def dumps_safe(content) -> bytes:
    try:
        return json.dumps(content, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(content, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")


def render_safe(content) -> bytes:
    return dumps_safe(content)


class SafeJSONResponse(JSONResponse):

    def render(self, content) -> bytes:
        return render_safe(content)
