from __future__ import annotations

from src.kernel.host_identity import engine_host


def probe_and_persist_local_runtimes() -> dict:
    from src.domains.runtime.public import local_engine_recognition_disabled
    if local_engine_recognition_disabled():
        return {"probed": [], "installed": []}

    from src.domains.runtime.public import discover_runtimes
    from src.domains.runtime.public import probe_local_engines
    from src.domains.runtime.public import scan_local_skills_with_detail
    from src.domains.mgmt.user import db as user_db

    probed = probe_local_engines(discover_runtimes())
    installed = [r for r in probed if r.get("installed")]

    for r in installed:
        _name = (r.get("name") or "").strip().lower()
        r["local_skills_detail"] = scan_local_skills_with_detail(_name)
        r["local_skills"] = [s["name"] for s in r["local_skills_detail"]]

    if probed:
        user_db.save_agent_runtimes(probed, host_name=engine_host())
    return {"probed": probed, "installed": installed}
