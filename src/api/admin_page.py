import json
import logging
import os

from fastapi.responses import HTMLResponse

log = logging.getLogger(__name__)


def serve_admin_page(static_dir: str) -> HTMLResponse | None:
    """Render admin.html with the same-source signup mode first-frame injection."""
    admin_html = os.path.join(static_dir, "admin.html")
    if not os.path.isfile(admin_html):
        return None
    with open(admin_html, "r", encoding="utf-8") as f:
        html = f.read()
    try:
        from src.domains.mgmt.auth.signup_policy import get_signup_mode
        signup_mode = get_signup_mode()
    except Exception as e:
        log.warning(f"signup mode injection failed: {type(e).__name__}: {e}")
        signup_mode = "unknown"
    try:
        from src.api.brand_links import brand_links_script
        brand_script = brand_links_script()
    except Exception as e:
        log.warning(f"brand links injection skipped: {e}")
        brand_script = ""
    inject = (f"<script>window.__SIGNUP_MODE__={json.dumps(signup_mode)};"
              f"{brand_script}</script>")
    html = html.replace("</head>", inject + "</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})