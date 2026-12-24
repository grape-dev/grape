
import re

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

_VALID_RUNTIME_ID_RE = re.compile(r"^[1-9][0-9]*$")

INVALID_RUNTIME_ID = "invalid runtime_id"


def is_valid_runtime_id_param(raw) -> bool:
    if raw is None:
        return False
    return bool(_VALID_RUNTIME_ID_RE.match(str(raw).strip()))


def invalid_runtime_id_response(raw) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "code": 400,
            "error": INVALID_RUNTIME_ID,
            "runtime_id": "" if raw is None else str(raw),
            "message": f"invalid runtime_id {raw!r}: must be a positive integer "
                       f"(runtime_id=0 usually means the worker failed to backfill its "
                       f"registered id; check worker registration, not credentials)",
        },
    )


class RuntimeIdGuardRoute(APIRoute):

    def get_route_handler(self):
        original = super().get_route_handler()

        async def guard_handler(request: Request):
            raw = request.path_params.get("runtime_id")
            if raw is not None and not is_valid_runtime_id_param(raw):
                return invalid_runtime_id_response(raw)
            return await original(request)

        return guard_handler
