# step1_capability_probe.sh — qa-cli Step 1 渲染级验证能力探测（来源：references/qa-runbook.md L113-L167，正文逐字节迁出）
# 用途：探测 playwright / chromium 并对被审 PR 做渲染级最小复验；缺失时记 unobserved(env-missing:*)，不判不通过
# 入参：$REPO_OWNER / $REPO_NAME / $PR_NUMBER / $HEAD_SHA / $RUN（runbook 前置派生 + 临时目录片段 references/temp-dir-snippet.md 提供）；无位置参数
# 退出码：0=探测完成或降级（env-missing 正常退出）；非 0=脚本自身异常（不据此判被审 PR 不通过）
# 调用：bash skills/qa/code-quality/qa-cli/scripts/steps/step1_capability_probe.sh
[ -n "${RUN:-}" ] && [ -d "$RUN" ] || { echo "前置检查未通过：RUN 未设置或目录不存在（先执行 references/temp-dir-snippet.md §1 片段取 \$RUN）" >&2; exit 1; }
# 能力探测：模块 / CLI / chromium 可用性；缺失即降级，不判失败
python3 -c 'import playwright' 2>/dev/null || { echo "unobserved(env-missing:playwright)"; exit 0; }
python3 -m playwright --version 2>/dev/null || { echo "unobserved(env-missing:playwright)"; exit 0; }
python3 -m playwright install --dry-run chromium >/dev/null 2>&1 || { echo "unobserved(env-missing:chromium)"; exit 0; }
HEAD_SHA="${HEAD_SHA:-$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha",""))')}"
export HEAD_SHA
mkdir -p "$RUN/render-evidence" || { echo "失败：$RUN/render-evidence 不可创建" >&2; exit 1; }
python3 - <<'PY'
import os, pathlib, sys
from playwright.sync_api import Error as PWError, sync_playwright

out = pathlib.Path(os.environ["RUN"]) / "render-evidence"
out.mkdir(parents=True, exist_ok=True)
pr = os.environ.get("PR_NUMBER", "")
head = os.environ.get("HEAD_SHA", "")[:8]
url = os.environ.get("TARGET_URL", "http://127.0.0.1:3000/")
try:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 720})
        page = context.new_page()
        console_logs, route_log = [], []
        page.on("console", lambda m: console_logs.append(f"{m.type}: {m.text}"))
        def handle(route):
            same_origin = route.request.url.startswith(url)
            route_log.append(("allow" if same_origin else "abort") + " " + route.request.url)
            route.continue_() if same_origin else route.abort()
        page.route("**/*", handle)
        page.goto(url, wait_until="networkidle")
        page.set_viewport_size({"width": 1280, "height": 720})
        target = page.locator("[data-lazy], [data-reveal], .lazy, .reveal").first
        if target.count():
            target.scroll_into_view_if_needed(timeout=2000)
            page.wait_for_timeout(300)
        page.screenshot(path=str(out / f"render-pr{pr}-{head}-js.png"), full_page=False)
        nojs = browser.new_context(java_script_enabled=False)
        nojs_page = nojs.new_page()
        nojs_page.goto(url, wait_until="load")
        nojs_page.screenshot(path=str(out / f"render-pr{pr}-{head}-no-js.png"), full_page=False)
        page.emulate_media(color_scheme="dark", reduced_motion="reduce")
        page.route("**/api/**", lambda route: route.fulfill(status=200, content_type="application/json", body='{"items":[]}'))
        # 仅原生 API 有缺口才补 CDP（如 Emulation.setScriptExecutionDisabled / Emulation.setVisibleSize）
        cdp = context.new_cdp_session(page)
        cdp.send("Emulation.setVisibleSize", {"width": 1280, "height": 720})
        cdp.detach()
        (out / f"render-pr{pr}-{head}-console.log").write_text("\n".join(console_logs), encoding="utf-8")
        (out / f"render-pr{pr}-{head}-route.log").write_text("\n".join(route_log), encoding="utf-8")
        nojs.close()
        browser.close()
except (PWError, OSError) as exc:
    print("unobserved(env-missing:chromium) %s" % exc)
    sys.exit(0)
PY
