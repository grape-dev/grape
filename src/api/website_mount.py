import os
from fastapi.staticfiles import StaticFiles


def install_website_routes(app) -> None:
    ws_dir = os.environ.get("WEBSITE_DIR")
    if not ws_dir or not os.path.isdir(ws_dir):
        return
    mounted = {getattr(r, "name", None) for r in app.routes}
    if "website_static" in mounted:
        return
    app.mount("/website", StaticFiles(directory=ws_dir, html=True), name="website_static")
    route = app.routes.pop()
    app.routes.insert(0, route)
