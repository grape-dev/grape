const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const TPL = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/components/AdminGlobalWorkers/TemplatePanel.vue'), 'utf8');
const OBS = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/ObservabilityView.vue'), 'utf8');

function locale(lang, mod) {
  return JSON.parse(fs.readFileSync(
    path.join(ROOT, 'src/api/frontend/shell/locales', lang, mod + '.json'), 'utf8'));
}

assert.ok(TPL.includes('sourceStatusLabel(t.source_status)'), 'template source status must map to i18n label');
assert.ok(!/tr\('source_status',\s*\{\s*status:\s*t\.source_status\s*\}\s*\)/.test(TPL),
  'template must not render raw source_status');
assert.ok(TPL.includes('boundEngines(t)'), 'template engine list must use bound engine summary');
assert.ok(TPL.includes("tr('no_engines')"), 'template must show no-engines label');
assert.ok(TPL.includes("tr('engine_count'"), 'template must show bound engine count');
assert.ok(!TPL.includes('engine_name: e,'), 'template fallback must not use raw engine key as display name');
assert.ok(TPL.includes("b.engine_name || engineName(b.engine)"), 'template must fall back to engineName helper');

assert.ok(OBS.includes('sbxStateLabel(s.state)'), 'observability sandbox state must use label helper');
assert.ok(!/\{\{\s*s\.state\s*\n?\s*\}\}/.test(OBS), 'observability must not render raw sandbox state');
assert.ok(OBS.includes('sbxStateLabel(st)'), 'observability state filter must use labels');

for (const lang of ['zh', 'en']) {
  const admin = locale(lang, 'admin').global_workers;
  for (const k of ['source_status_ready', 'source_status_missing', 'source_status_failed',
    'source_status_unknown', 'no_engines', 'engine_count', 'engine_state_effective',
    'engine_state_offline', 'engine_state_unbound']) {
    assert.ok(admin[k], lang + ' admin.json missing admin.global_workers.' + k);
  }
  const sbx = locale(lang, 'observability').sbx;
  for (const k of ['running', 'killed', 'kill_failed', 'stale', 'creating', 'setup_failed',
    'lost', 'orphaned', 'unknown']) {
    assert.ok(sbx['sbx_state_' + k], lang + ' observability.json missing sbx.sbx_state_' + k);
  }
  const rtv = locale(lang, 'runtimes');
  assert.ok(rtv.archive_policy && rtv.archive_policy.on && rtv.archive_policy.off,
    lang + ' runtimes.json missing archive_policy');
  assert.ok(rtv.label.merged_sources, lang + ' runtimes.json missing label.merged_sources');
}
console.log('OK: issue 8062 status and template i18n checks passed');
