
from fastapi import HTTPException
from fastapi.responses import JSONResponse

UNPROCESSABLE_ENTITY = 422

OK = 200
CREATED = 201
NO_CONTENT = 204
BAD_REQUEST = 400
UNAUTHORIZED = 401
FORBIDDEN = 403
NOT_FOUND = 404
CONFLICT = 409
GONE = 410
TOO_MANY_REQUESTS = 429
INTERNAL_SERVER_ERROR = 500
BAD_GATEWAY = 502
SERVICE_UNAVAILABLE = 503
NOT_IMPLEMENTED = 501

ERROR_NOT_IMPLEMENTED = "NOT_IMPLEMENTED"


def api_error(status: int, message: str, internal: str = "",
              error_code: str = "") -> HTTPException:
    detail = {"code": status, "message": message}
    if error_code:
        detail["error_code"] = error_code
    if internal:
        detail["internal"] = internal
    return HTTPException(status_code=status, detail=detail)


def business_ok_false(code: int, message: str) -> dict:
    return {"ok": False, "code": code, "message": message}


def extract_allowed_values(pattern: str) -> list:
    if not pattern:
        return []
    body = pattern.strip()
    if body.startswith("^"):
        body = body[1:]
    if body.endswith("$"):
        body = body[:-1]
    body = body.strip()
    if body.startswith("(") and body.endswith(")"):
        body = body[1:-1]
    values = [v for v in body.split("|")]
    cleaned = [v for v in values if v]
    return cleaned[:64]


def validation_error_response(exc) -> JSONResponse:
    parts = []
    for err in exc.errors():
        loc = [str(p) for p in err.get("loc", [])]
        field = ".".join(p for p in loc if p not in ("query", "body", "path"))
        if not field and loc:
            field = loc[-1]
        msg = str(err.get("msg", "invalid value"))
        ctx = err.get("ctx") or {}
        pattern = ctx.get("pattern") or ""
        allowed = extract_allowed_values(pattern)
        source = loc[0] if loc else "query"
        if allowed:
            parts.append(
                f"{source} param '{field}' invalid: allowed values are "
                f"[{', '.join(allowed)}]")
        else:
            parts.append(f"{source} param '{field}' invalid: {msg}")
    message = "; ".join(parts) if parts else "request validation failed"
    return JSONResponse(status_code=UNPROCESSABLE_ENTITY,
                        content={"code": UNPROCESSABLE_ENTITY, "message": message})
