const fs = require('fs');
const path = require('path');
const src = fs.readFileSync(path.join(__dirname, '../../src/api/frontend/app/src/views/AutopilotView.vue'), 'utf8');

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

assertContains('edit-load uids-first', 't.engine_runtime_uids && t.engine_runtime_uids.length');
assertContains('uids fed as string keys', 'engineKeys.forEach((k) => selectedEngines.add(String(k)))');
assertContains('detail count uid-first', 't.engine_runtime_uids && t.engine_runtime_uids.length');

assertContains('submit engine_runtime_uids', 'body.engine_runtime_uids = uidSel');
assertContains('upgrade clears ids', 'body.engine_runtime_ids = []');
assertContains('legacy fallback ids', 'body.engine_runtime_ids = idSel');
assertContains('fallback clears uids', 'body.engine_runtime_uids = []');

assertContains('selection key uid-first', "String((e && e.engine_uid) || (e && e.id) || '')");
assertContains('detached dual-track match', "String(e.id) === k || String(e.engine_uid || '') === k");

if (failures.length) {
  console.error('FAIL tests/js/test_issue_1011_autopilot_uid.js');
  failures.forEach(f => console.error('  ' + f));
  process.exit(1);
}
console.log(`PASS tests/js/test_issue_1011_autopilot_uid.js (${count} assertions)`);
