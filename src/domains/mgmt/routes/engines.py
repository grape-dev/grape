from fastapi import APIRouter, Depends

from src.api.deps import require_org_member
from src.domains.runtime.engine.descriptor import get_registry

router = APIRouter(prefix="/api/engines", tags=["engines"])


@router.get("/meta", operation_id="engines_meta",
            summary="Get engine metadata",
            description="Read-only engine metadata derived from engine descriptors "
                        "(canonical/aliases/protocol/display/probe). New engines ship "
                        "one descriptor JSON and appear here automatically.")
def engines_meta(user: dict = Depends(require_org_member)):
    reg = get_registry()
    engines = []
    for canonical, d in reg.all().items():
        engines.append({
            "canonical": canonical,
            "aliases": d.get("aliases", []),
            "protocol": d.get("protocol", ""),
            "page_type": reg.page_type(canonical),
            "display": {
                "name": d.get("display", {}).get("name", canonical),
                "dot_color": d.get("display", {}).get("dot_color", ""),
                "icon": d.get("display", {}).get("icon", ""),
            },
            "discover": {"cli": d.get("discover", {}).get("cli", "")},
            "probe": {"mode": d.get("probe", {}).get("mode", "none")},
            "capabilities": d.get("capabilities", {}),
        })
    return {"engines": engines, "invalid": [
        {"canonical": name, "reason": reason}
        for name, reason in sorted(reg.invalid.items())]}
