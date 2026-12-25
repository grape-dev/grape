import re
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
JS_ROOT = REPO_ROOT / "src" / "api" / "frontend" / "shell" / "js"

FIELD_RE = re.compile(r"(?:^|[^.\w])([A-Za-z_$][\w.$]*\.)?(title|summary|display_name|description|message)\b")
ESC_RE = re.compile(r"escHtml|_escapeHtml|_esc\s*\(|_evEsc494|_escChatAttr")

BASELINE = {
    ('pages/dashboard.js', '${isCustomScene ? `<button class="ap-btn ap-btn-d" style="margin-top:4px" onclick="_confirmDeleteScene(\'${scene.id}\', decodeURIComponent(\'${encodeURIComponent(scene.display_name||scene.name||\'\')}\'),null)">${I18N.t(\'common.delete\')||\'删除\'}</button>` : \'\'}'): 1,
    ('pages/observability.js', 'return `<div style="margin-bottom:8px;margin-top:16px"><h2 style="font-size:13px;font-weight:600">${title}</h2>${subtitle ? `<span style="font-size:10px;color:var(--t3);margin-left:8px">${subtitle}</span>` : \'\'}</div>`;'): 1,
    ('pages/runtimes.js', '<div style="display:flex;align-items:center;gap:8px"><span style="color:var(--t3);display:inline-block;min-width:70px">健康分</span> ${_healthScoreBadge(rt) || \'—\'}${_healthCanReset(rt) ? `<button class="bt bt-o" title="${I18N.t(\'runtimes.action.reset_health\')}" style="font-size:11px;padding:3px 10px;border-radius:4px;margin-left:4px" onclick="event.stopPropagation();resetEngineHealth(${rt.id})">${I18N.t(\'runtimes.action.reset_health\')}</button>` : \'\'}</div>'): 1,
    ('pages/settings.js', '`<div class="cd"><p style="color:var(--r);font-size:12px">${I18N.t(\'app.account.load_failed\', {msg: e.message})}</p></div>`;'): 1,
    ('pages/settings.js', 'let html = `<div class="cd"><div class="cd-h"><h2>${I18N.t(\'settings.host.title\')}</h2></div>`;'): 1,
    ('pages/skills.js', '${scenesStr ? `<div class="ro" style="color:var(--a)" title="${scenesTitle.replace(/"/g,\'&quot;\')}">${I18N.t(\'skills.info_scenes\')||\'所属场景\'}：${scenesStr}</div>` : \'\'}'): 1,
    ('pages/skills.js', 'btns += `<button class="bt bt-o bt-s" onclick="event.stopPropagation();showSkillUpdate(\'${s.id}\',\'${(s.display_name || s.name || \'\').replace(/\'/g, "\\\\\'\")}\')">${I18N.t(\'skills.action.update_skill\', null, \'上传更新\')}</button>`;'): 1,
}

_BASELINE_COUNTS = Counter(BASELINE)


def _iter_js_files():
    assert JS_ROOT.is_dir(), f"扫描目录不存在: {JS_ROOT}（迁移后路径失效 → 守卫会静默失效）"
    for p in sorted(JS_ROOT.rglob("*.js")):
        if "vendor" in p.parts or "node_modules" in p.parts:
            continue
        yield p


def _collect():
    hits = []
    for p in _iter_js_files():
        rel = p.relative_to(JS_ROOT).as_posix()
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("//") or s.startswith("*") or s.startswith("/*"):
                continue
            if "innerHTML" not in line and "+=" not in line and "return `" not in line and "`" not in line:
                continue
            for m in re.finditer(r"\$\{([^}]*)\}", line):
                expr = m.group(1)
                if FIELD_RE.search(expr) and not ESC_RE.search(expr):
                    hits.append((rel, i, s))
                    break
    return hits


def test_xss_escape_guard():
    files = list(_iter_js_files())
    assert files, f"扫描到 0 个 JS 文件（{JS_ROOT}），守卫不得空转通过"
    hits = _collect()
    counts = Counter((rel, s) for rel, _, s in hits)
    new = []
    for key, n in counts.items():
        base = _BASELINE_COUNTS.get(key, 0)
        if n > base:
            new.append((key, base, n))
    assert not new, (
        "发现未经 escHtml 系 helper 转义的用户可控字段插值（新增/超基线）：\n"
        + "\n".join(f"  {k[0]}: {k[1][:120]!r} (基线 {b} → 现 {n})" for k, b, n in new)
        + "\n请用 window.escHtml / 页面本地代理 helper 包裹后再拼 innerHTML；"
          "若确认为非 HTML 语境的安全用法，请在 BASELINE 登记并注明理由。"
    )
