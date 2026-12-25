import json
import subprocess
from pathlib import Path

APP = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "shell" / "js" / "app.js"

_RUNNER = r'''
const fnSrc = JSON.parse(require('fs').readFileSync(__FN_FILE__, 'utf8'));
const providers = JSON.parse(require('fs').readFileSync(__PROV_FILE__, 'utf8'));
let inner = '';
const els = {};
function mkEl(id) {
  return els[id] || (els[id] = { style: {}, classList: { add() {} }, set innerHTML(v) { inner = v; },
                                 getAttribute: () => '', insertAdjacentHTML() {},
                                 querySelectorAll: () => [], querySelector: () => null });
}
const doc = { getElementById: (id) => mkEl(id),
              querySelectorAll: () => [], querySelector: () => null };
const ss = { store: {}, getItem: (k) => (k in ss.store ? ss.store[k] : JSON.stringify({ bindings: [] })),
             removeItem: (k) => { delete ss.store[k]; }, setItem: (k, v) => { ss.store[k] = v; } };
const ls = { getItem: () => JSON.stringify({ bindings: [] }) };
let onboardProps = null;
const win = { renderOnboarding: (p) => { onboardProps = p; } };
const fn = new Function('providers','document','localStorage','sessionStorage','platformIcon','I18N','_esc','_updateTbOrgName','_updateLobbyOrgName','window',
  'return (' + fnSrc + ')(providers, true, "probe", "P");');
fn(providers, doc, ls, ss,
  () => '<svg/>',
  { getLang: () => 'zh', t: (k) => k },
  (x) => String(x),
  () => {}, () => {}, win);
console.log(JSON.stringify({
  sidebarHidden: els['sidebar'] && els['sidebar'].style.display === 'none',
  tbHidden: els['tb'] && els['tb'].style.display === 'none',
  mvFullscreen: els['mainView'] && els['mainView'].style.position === 'fixed'
                && els['mainView'].style.inset === '0',
  // 2026-11-14 引导页 Vue 化：卡面由 onboarding-view.js 渲染 → 壳侧断言改为
  // 「是否把整份平台目录交给了组件」（卡片数与渲染模板由 Vue 源守卫）
  mountedProviders: onboardProps ? (onboardProps.providers || []).length : -1,
}));
'''


def _extract_shell_fn(src: str) -> str:
    i = src.find("function _renderOnboardingShell")
    assert i >= 0
    j = src.find("\n  function ", i)
    assert j > i
    return src[i:j]


def _run_shell() -> dict:
    import tempfile
    src = APP.read_text(encoding="utf-8")
    fn_src = _extract_shell_fn(src)
    providers = [
        {"provider": "gitcode", "name": "GitCode", "pat_create_url": "u", "oauth_configured": False},
        {"provider": "gitee", "name": "Gitee", "pat_create_url": "u", "oauth_configured": True},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as ff:
        ff.write(json.dumps(fn_src))
        fn_file = ff.name
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as pf:
        pf.write(json.dumps(providers))
        prov_file = pf.name
    runner = (_RUNNER
              .replace("__FN_FILE__", json.dumps(fn_file))
              .replace("__PROV_FILE__", json.dumps(prov_file)))
    r = subprocess.run(["node", "-e", runner], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"node 沙箱执行失败: {r.stderr[-800:]}"
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_guide_shell_hides_workspace_chrome():
    out = _run_shell()
    assert out["sidebarHidden"], (
        "引导壳未隐藏 sidebar——loadRepos/_rerenderReposView 入口会把引导页嵌在工作区壳内"
    )
    assert out["tbHidden"], "引导壳未隐藏顶栏 tb——同上"
    assert out["mvFullscreen"], "引导壳未把 mainView 置全屏（fixed inset:0）"
    assert out["mountedProviders"] == 2, (
        "引导壳未把平台目录交给 Vue 组件（renderOnboarding 未调用/传参丢失）"
    )
