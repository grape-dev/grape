"""前端静态资源目录解析（Issue #4338）。

legacy shell 的 js 由构建脚本 `src/api/frontend/app/scripts/build-shell-legacy.mjs`
转译到 `src/api/frontend/shell-dist/js/`（构建产物，已 gitignore）。挂载规则：

- 产物哨兵文件 `shell-dist/js/api.js` 存在 → `/static/js` 挂到 `shell-dist/js`
  （转译后、基线内可解析）；
- 哨兵文件缺失（未构建 / 半套产物的 checkout）→ 回退源码 `shell/js`，页面仍可用，
  只是没有兼容转译（不 fail-closed：前端静态资源缺失不该让服务起不来）。
  用哨兵而非 `isdir`：空目录 / 只建了一半的产物目录不算已构建，否则会把不完整
  产物挂上去导致 404/半套资源。

其它 `/static` 资源（html / img / locales / css / vendor）始终来自 `shell/`，
不复制、不转译，避免构建产物与源码两份真相。
"""
import os

# Vue 构建产物相对 api/ 的目录。缺失时 /static-vue 不挂载，CSS/JS 会落到 SPA
# 兜底返回 text/html，浏览器拿不到样式与脚本，页面只剩无样式文本（Issue #6752）。
VUE_DIST_RELPATH = ("frontend", "static-dist")

BUILD_COMMAND = "cd src/api/frontend/app && npm ci && npm run build"


def vue_dist_dir(api_dir):
    """Vue 构建产物目录（`npm run build` 的输出）。"""
    return os.path.join(api_dir, *VUE_DIST_RELPATH)


def missing_vue_dist_warning(dist_dir):
    """static-dist 缺失时的可操作告警正文，供启动日志直接输出。"""
    return (
        f"Vue frontend build output missing: {dist_dir} does not exist, "
        "/static-vue is not mounted -- CSS/JS requests fall back to the SPA "
        "HTML (text/html) and the page renders unstyled. "
        f"Build it with Node.js >= 18: {BUILD_COMMAND}"
    )


def warn_missing_vue_dist(app, dist_dir, log):
    """static-dist 缺失时输出告警，同一 app 只发一次。

    main.py 与 grape_server.py 先 attach_frontend 再 install_spa_routes，
    两处装配同一 app；产物缺失时两处都会走到告警，单进程启动会打印两遍。
    用 app.state 作门，把重复告警收敛为一次。
    """
    if getattr(app.state, "missing_vue_dist_warned", False):
        return
    app.state.missing_vue_dist_warned = True
    log.warning(missing_vue_dist_warning(dist_dir))


def resolve_frontend_static_dirs(api_dir):
    """返回 (static_dir, static_js_dir)。

    static_dir 是 `/static` 的根（优先 frontend/shell，回退 legacy frontend/static）。
    static_js_dir 是 `/static/js` 的根（优先 shell-dist/js 构建产物，回退源码 shell/js）；
    两者都不存在时返回 `(static_dir, None)`，由调用方跳过挂载。
    """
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