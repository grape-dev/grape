import os

VUE_DIST_RELPATH = ("frontend", "static-dist")

BUILD_COMMAND = "cd src/api/frontend/app && npm ci && npm run build"


def vue_dist_dir(api_dir):
    return os.path.join(api_dir, *VUE_DIST_RELPATH)


def missing_vue_dist_warning(dist_dir):
    return (
        f"Vue frontend build output missing: {dist_dir} does not exist, "
        "/static-vue is not mounted -- CSS/JS requests fall back to the SPA "
        "HTML (text/html) and the page renders unstyled. "
        f"Build it with Node.js >= 18: {BUILD_COMMAND}"
    )


def warn_missing_vue_dist(app, dist_dir, log):
    if getattr(app.state, "missing_vue_dist_warned", False):
        return
    app.state.missing_vue_dist_warned = True
    log.warning(missing_vue_dist_warning(dist_dir))


def resolve_frontend_static_dirs(api_dir):
    legacy_dir = os.path.join(api_dir, "frontend", "shell")
    static_dir = legacy_dir if os.path.isdir(legacy_dir) else os.path.join(api_dir, "static")

    built_js_dir = os.path.join(api_dir, "frontend", "shell-dist", "js")
    source_js_dir = os.path.join(static_dir, "js")
    if os.path.isfile(os.path.join(built_js_dir, "api.js")):
        static_js_dir = built_js_dir
    elif os.path.isdir(source_js_dir):
        static_js_dir = source_js_dir
    else:
        static_js_dir = None
    return static_dir, static_js_dir
