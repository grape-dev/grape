const fs = require('fs');
const path = require('path');
const src = fs.readFileSync(path.join(__dirname, '../../src/api/frontend/app/src/views/DashboardView.vue'), 'utf8');
const zh = fs.readFileSync(path.join(__dirname, '../../src/api/frontend/shell/locales/zh/dashboard.json'), 'utf8');
const en = fs.readFileSync(path.join(__dirname, '../../src/api/frontend/shell/locales/en/dashboard.json'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../../src/api/frontend/shell/index.html'), 'utf8');

let failures = [];
let count = 0;
function assertContains(name, hay, needle) {
  count++;
  if (hay.indexOf(needle) === -1) failures.push(`missing: ${name} -> ${needle}`);
}
function assertNotContains(name, hay, needle) {
  count++;
  if (hay.indexOf(needle) !== -1) failures.push(`forbidden: ${name} -> ${needle}`);
}
function section(start, end) {
  const i = src.indexOf(start);
  const j = src.indexOf(end, i + start.length);
  return i >= 0 && j >= 0 ? src.slice(i, j) : '';
}

assertContains('modal enlarged', src, 'width: min(640px, calc(100vw - 32px));');
assertContains('modal height capped', src, 'height: min(90vh, 760px);');
assertContains('selector panel scrolls', src, '.dbv-selpanel {\n  flex: 1;\n  min-height: 0;\n  overflow-y: auto;');
assertContains('radios fixed', src, '.dbv-engmodes {\n  display: flex;');
assertContains('buttons fixed', src, '.dbv-engfoot');

assertContains('tag hint lives in tag panel', src, "t('selector_tag_hint')");
assertContains('engine hint in engine panel', src, "t('selector_engine_hint')");
const radios = section('class="dbv-engmodes"', '══ 标签模式面板');
assertNotContains('radio block has no tag hint', radios, '按标签匹配：声明引擎标签');
assertNotContains('radio block has no engine hint', radios, '指定引擎实例：逐台点名具体实例');

assertContains('hit first sort', src, 'if (a.hit !== b.hit) return a.hit ? -1 : 1');
const prevRows = section('v-for="sec in previewSections"', '══ 实例模式面板');
assertContains('preview reuses tag badge', prevRows, 'ENG_TAG_COLORS[tg]');
assertContains('preview reuses scene badge', prevRows, 'engSceneDisplayName(st)');
assertContains('preview reuses scope badge', prevRows, 'SCOPE_LABELS_ALL[p.engine.scope]');
assertNotContains('preview card no checkbox', prevRows, 'type="checkbox"');
assertContains('preview layered reason label', src, "selector: 'selector_reason_selector'");
assertContains('preview stale reason', src, "stale: 'selector_reason_stale'");

const tagPanel = section('══ 标签模式面板', '══ 实例模式面板');
assertContains('tag search box exists', tagPanel, 'v-model="engineModal.q"');
assertContains('tag search bound placeholder', tagPanel, ':placeholder="t(\'dv2.engine_search_ph\')"');
const searchIdx = tagPanel.indexOf('v-model="engineModal.q"');
const prevTitleIdx = tagPanel.indexOf('dbv-selprevtitle');
if (searchIdx === -1 || prevTitleIdx === -1 || searchIdx > prevTitleIdx) failures.push('missing: tag search above hit-preview title');
count++;
assertContains('engine mode keeps search below filters', src, 'v-if="engineModal.mode === \'engine\'"\n          v-model="engineModal.q"');
assertNotContains('no unbound literal placeholder', src, ' placeholder="t(\'dv2.engine_search_ph\')"');
assertContains('search filters preview', src, 'return [p.engine.name, p.engine.alias].join');
assertContains('preview computed consumes q', src, "const q = (engineModal.q || '').toLowerCase().trim()");

['selector_mode_tag', 'selector_mode_engine', 'selector_hit_preview', 'selector_hit',
 'selector_group_engine', 'selector_group_scope', 'selector_group_scene',
 'selector_reason_selector', 'selector_reason_role', 'selector_reason_offline'].forEach(function(k) {
  if (k.indexOf('_reason_') >= 0) assertContains('reason key mapped ' + k, src, "'" + k + "'");
  else assertContains('i18n key used ' + k, src, "t('" + k + "')");
  assertContains('zh key ' + k, zh, '"' + k + '"');
  assertContains('en key ' + k, en, '"' + k + '"');
});

assertContains('backend preview endpoint', src, "'/scenes/engine-selector-preview'");
assertContains('backend hit map consumed', src, 'engineModal.serverPreview[String(e.id)]');
assertContains('debounced preview request', src, 'setTimeout(requestServerPreview, 250)');
assertContains('local fallback retained', src, 'engSelectorPreview(vis, selTags, engineModal.agentType)');

const dashVerMatch = html.match(/dashboard-view\.js\?v=(\d+)/);
count++;
if (!(dashVerMatch && Number(dashVerMatch[1]) >= 76)) {
  failures.push(`dashboard cache version should be >= 76, got: ${dashVerMatch && dashVerMatch[1]}`);
}

assertContains('miss grouped by scope order', src, "['user', 'repo', 'global', 'local']");
assertContains('miss row has no checkbox', prevRows, 'dbv-prevrow');
assertContains('miss appends reason', prevRows, '✗ {{ reasonLabel(p.reason) }}');
assertContains('miss row help icon', prevRows, 'missReasonDetail(p)');
assertNotContains('preview rows no bare cards', src, '_renderPreviewCard');

assertContains('scene group uses display name', src, 'return engSceneDisplayName(v)');

assertContains('scene order follows market order', src, 'sceneTagsCache.value.forEach(function (x, i) {');
assertContains('scene order map by name', src, 'order[x.name] = i');
assertContains('scene market sort applied', src, 'scenes.sort(function (a, b) {');
assertNotContains('scene chips not alphabetically sorted', src, "scenes.sort()");

assertContains('offline-hit group title', src, "t('selector_preview_offline_group')");
assertContains('offline-hit filter by reason', src, "p.reason === 'offline' || p.reason === 'stale'");
assertContains('offline mode card tint', src, '.dbv-prevrow.off {\n  background: #fffbeb;\n  border: 1px solid #fde68a;');
assertContains('offline recover hint', src, '恢复后可承接');
assertContains('header totals include offline', src, "t('selector_hit_count', { count: total })");
assertNotContains('offline-only header key removed', src, 'selector_offline_hit_count');

assertContains('collapse state for 3 groups', src, 'collapse: { hit: false, offline: false, miss: false }');
assertContains('collapse toggle in template', src, 'engineModal.collapse[sec.key] = !engineModal.collapse[sec.key]');
assertContains('collapsed hint label', src, '（已折叠）');

assertContains('group boxed with border', src, '.dbv-secwrap {\n  border: 1px solid #e8e8ed;\n  border-radius: 12px;');
assertContains('group counts right aligned', src, '.dbv-seccount {\n  margin-left: auto;');
assertContains('group count unit', src, '{{ sec.list.length }} 台');
assertContains('hit box green tint', src, '.dbv-secwrap.hit {\n  border-color: #bbf7d0;\n  background: #f0fdf4;');
assertContains('offline box amber tint', src, '.dbv-secwrap.offline {\n  border-color: #fde68a;\n  background: #fffbeb;');
assertContains('miss box gray tint', src, '.dbv-secwrap.miss {\n  border-color: #e8e8ed;\n  background: #fafafa;');
assertContains('section box consumes state class', src, ':class="sec.key"');
assertContains('dark hit box tint', src, ":global([data-theme-mode='dark'] .dbv-secwrap.hit) {\n  border-color: rgba(48, 209, 88, 0.32);\n  background: rgba(48, 209, 88, 0.1);");
assertContains('dark prev row surface', src, ":global([data-theme-mode='dark'] .dbv-prevrow) {\n  background: rgba(255, 255, 255, 0.04);");
assertContains('collapsed keeps body hidden', src, 'v-if="!engineModal.collapse[sec.key]"');

assertContains('dark clear-tags pill', src, ":global([data-theme-mode='dark'] .dbv-selclear) {\n  border-color: #3a3a3c;\n  background: rgba(255, 255, 255, 0.06);\n  color: #d1d1d6;");
assertContains('dark clear-tags hover', src, ":global([data-theme-mode='dark'] .dbv-selclear:hover) {\n  color: #ff453a;");

assertContains('hit badge uses i18n value as-is', src, "t('selector_hit')");
assertNotContains('no double check prefix', src, "'✓ ' + t('selector_hit')");

assertContains('engine type display map', src, "const ENG_TYPE_LABELS = { hwcloud: 'aishell' }");
assertContains('engine chips use display label', src, 'ENG_TYPE_LABELS[v] || v');
assertContains('frontend default roles cleared (#902)', src, 'const ENG_DEFAULT_ROLES = {}');
assertContains('zh offline group key', zh, '"selector_preview_offline_group"');
assertContains('en offline group key', en, '"selector_preview_offline_group"');

assertContains('clear tags handler', src, 'function clearSelTags()');
assertContains('clear tags button', src, "t('selector_clear_tags')");
assertContains('clear button shows count', src, '· {{ engineModal.selTags.length }}');
assertContains('collapse round icon', src, 'width: 24px;\n  height: 24px;\n  border-radius: 50%;');
assertContains('collapse icon filled glyphs', src, "? '▶' : '▼'");
assertContains('collapse icon tooltip', src, "engineModal.collapse[sec.key] ? t('dv2.expand_group') : t('dv2.collapse_group')");
assertContains('zh clear tags key', zh, '"selector_clear_tags"');
assertContains('en clear tags key', en, '"selector_clear_tags"');

assertContains('reason tip wrap', src, 'max-width: 320px;');
assertContains('reason tip word break', src, 'word-break: break-word;');
assertContains('reason tip show', src, 'function showReasonTip(ev, text)');
assertContains('reason tip hide', src, 'function hideReasonTip()');
assertContains('help icon wired', src, '@mouseenter="showReasonTip($event, missReasonDetail(p))"');
assertContains('modal close cleans tip', src, 'function closeEngineModal()');

assertContains('header keeps note in parens', src, "t('selector_hit_note')");
assertContains('header shows online count', src, "' · ' + hitCount + ' 在线'");
assertContains('zh hit note key', zh, '"selector_hit_note"');
assertContains('en hit note key', en, '"selector_hit_note"');
if (failures.length) {
  console.error('FAIL tests/js/test_issue_1208_v3_selector_ui.js');
  failures.forEach(f => console.error('  ' + f));
  process.exit(1);
}
console.log(`PASS tests/js/test_issue_1208_v3_selector_ui.js (${count} assertions)`);
