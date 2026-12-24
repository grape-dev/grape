const fs = require('fs');
const path = require('path');
const src = fs.readFileSync(path.join(__dirname, '../../src/api/frontend/app/src/views/DashboardView.vue'), 'utf8');

let failures = [];
let count = 0;
function assertContains(name, needle) {
  count++;
  if (src.indexOf(needle) === -1) failures.push(`missing: ${name} -> ${needle}`);
}
function section(start, end) {
  const i = src.indexOf(start);
  const j = src.indexOf(end, i + start.length);
  return i >= 0 && j >= 0 ? src.slice(i, j) : '';
}

assertContains('mode radio tag', '<input type="radio" value="tag" v-model="engineModal.mode"');
assertContains('mode radio tag label', "t('selector_mode_tag')");
assertContains('mode radio engine', '<input type="radio" value="engine" v-model="engineModal.mode"');
assertContains('mode radio engine label', "t('selector_mode_engine')");
assertContains('new scene default engine mode', "engineModal.mode = Array.isArray(selTagsRaw) ? 'tag' : 'engine'");
assertContains('broadcast selector detected by array shape', "const selTagsRaw = ((node && node.engine_selector) || {}).tags");
assertContains(
  'no length-based mode switch',
  src.indexOf("engineModal.mode = selTags.length ? 'tag' : 'engine'") === -1 ? 'Array.isArray(selTagsRaw)' : 'OLD_EXPR_STILL_THERE',
);
const iEng = src.indexOf('<input type="radio" value="engine" v-model="engineModal.mode"');
const iTag = src.indexOf('<input type="radio" value="tag" v-model="engineModal.mode"');
count++;
if (!(iEng >= 0 && iTag >= 0 && iEng < iTag)) failures.push('order: engine radio must come before tag radio');
assertContains('hint tag line in tag panel', "t('selector_tag_hint')");
assertContains('hint engine line in engine panel', "t('selector_engine_hint')");
assertContains('engine group', "prefix: 'engine',");
assertContains('scope group label i18n', "const SEL_SCOPE_LABELS = { global: t('dv2.sel_scope_global'), user: t('dv2.sel_scope_user'), repo: t('dv2.sel_scope_repo') }");
assertContains('scene group', "prefix: 'scene',");
assertContains('match groups every(AND)', '.every(function (p)');
assertContains('match group some(OR)', '.some(function (t)');
assertContains('preview layered reasons', "reason: 'selector'");
assertContains('preview role reason', "reason: 'role'");
assertContains('preview offline reason', "reason: 'offline'");
assertContains('preview render call', 'engSelectorPreview(vis, selTags, engineModal.agentType)');
const swBody = section('function onModeSwitch()', 'function toggleSelTag');
count++;
if (swBody.indexOf('engineModal.selTags = []') >= 0) failures.push('switch must not clear tag selection');
count++;
if (swBody.indexOf('engCurIds.value = []') >= 0) failures.push('switch must not clear engine selection');
count++;
if (swBody.indexOf('engSelectorSuggest') >= 0) failures.push('switch must not derive tags from bound engines');
count++;
if (swBody.indexOf('engSelectorMatchEngine') >= 0) failures.push('switch must not preselect engines from tags');
const modalCss = section('.dbv-engmodal {', '}');
count++;
if (modalCss.indexOf('460px') >= 0) failures.push('engine mode must not shrink modal to 460px');
assertContains('both modes 640 width', 'width: min(640px, calc(100vw - 32px));');
assertContains('both modes same height', 'height: min(90vh, 760px);');
assertContains('confirm writes selector', 'node.engine_selector = { tags: engineModal.selTags.slice().sort() }');
assertContains('selector mode clears pools', 'node.engine_runtime_ids = []');
assertContains('uid upgrade on confirm', 'node.engine_runtime_uids = selUids.map((u) => u.toLowerCase())');
assertContains('uid branch clears ids', 'if (selEngines.length && selUids.every((u) => u)) {');
assertContains('legacy fallback ids', 'node.engine_runtime_ids = engCurIds.value.slice()');
assertContains('uid echo precheck', 'uidSet.has(String(e.engine_uid).toLowerCase())');
assertContains('edit nodes carry uids/selector', 'engine_runtime_uids: node.engine_runtime_uids || a.engine_runtime_uids || []');
assertContains('nodes payload carries selector', 'engine_selector: n.engine_selector || {}');
assertContains('disable clears all three modes', 'node.engine_selector = {}')
assertContains('selector badge', "t('dv2.sum_tag_hit', { total: total, hit: hit })");
assertContains('selector badge label helper', 'function engSelectorTagLabel(tag)');
assertContains('badge entry', 'function engineBadgeHtml(node)');

if (failures.length) {
  console.error('FAIL tests/js/test_issue_1208_engine_mode_radio.js');
  failures.forEach(f => console.error('  ' + f));
  process.exit(1);
}
console.log(`PASS tests/js/test_issue_1208_engine_mode_radio.js (${count} assertions)`);
