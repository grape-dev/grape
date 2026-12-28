const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/SandboxView.vue'), 'utf8');
function locale(lang) {
  return JSON.parse(fs.readFileSync(
    path.join(ROOT, 'src/api/frontend/shell/locales', lang, 'sandbox.json'), 'utf8'));
}

assert.ok(VIEW.includes('probeStateLabel(tpl.probe_status)'),
  'probe status column must use probeStateLabel');
assert.ok(VIEW.includes('effectiveStateLabel(tpl.effective_status)'),
  'effective status must use effectiveStateLabel');
assert.ok(!/\{\{\s*tpl\.probe_status\s*\|\|/.test(VIEW),
  'must not render raw probe_status enum');
assert.ok(!/\{\{\s*tpl\.effective_status\s*\|\|/.test(VIEW),
  'must not render raw effective_status enum');
assert.ok(VIEW.includes("probeStateLabel(s)") && VIEW.includes("effectiveStateLabel(s)"),
  'status label helpers must exist');
assert.ok(VIEW.includes(':title="tpl.probe_error || \'\'"'),
  'probe_error must remain available as title');

const probeKeys = ['pending', 'queued', 'running', 'ok', 'failed', 'unknown'];
const effKeys = ['published', 'draft', 'disabled', 'unknown'];
for (const lang of ['zh', 'en']) {
  const sbx = locale(lang).sbx || {};
  for (const k of probeKeys) {
    assert.ok(sbx.probe_state && sbx.probe_state[k],
      lang + ' sandbox.json missing sbx.probe_state.' + k);
  }
  for (const k of effKeys) {
    assert.ok(sbx.effective_state && sbx.effective_state[k],
      lang + ' sandbox.json missing sbx.effective_state.' + k);
  }
}
console.log('OK: sandbox status labels i18n checks passed');
