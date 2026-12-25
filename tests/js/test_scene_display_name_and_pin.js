/*
 * Scene presentation in the project dashboard / pipeline page (source-level assertions).
 *
 *   1. Pipeline page must prefer the scene display name returned by the API and use the
 *      built-in id label map only as a fallback, otherwise a repo scene that reuses a
 *      built-in id renders the built-in label even when the repo renamed it.
 *   2. Dashboard scene list must render the repo-shared pin flag and offer a toggle that
 *      calls the existing pin endpoint, updating row state only after the request succeeds.
 *   3. Both locale packs must carry the copy used by the toggle.
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const PIPELINE = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/Pipeline.vue'),
  'utf8',
);
const DASHBOARD = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'),
  'utf8',
);
const ZH = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/dashboard.json'), 'utf8'),
);
const EN = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/dashboard.json'), 'utf8'),
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ok ' + name);
}

check('pipeline label prefers backend scene_name', function () {
  assert.ok(
    /p\.scene_name \|\| labels\[p\.scene_id\]/.test(PIPELINE),
    'sceneLabel must prefer scene_name over the built-in id map',
  );
  assert.ok(
    !/labels\[p\.scene_id\] \|\| p\.scene_name/.test(PIPELINE),
    'built-in id map must not take precedence over scene_name',
  );
});

check('dashboard renders pinned state from is_pinned', function () {
  assert.ok(/:class="\{ on: s\.is_pinned \}"/.test(DASHBOARD), 'pin state must be bound to s.is_pinned');
  assert.ok(/:aria-pressed="s\.is_pinned \? 'true' : 'false'"/.test(DASHBOARD), 'pin toggle must expose pinned state');
  assert.ok(/t\('scene_pinned'\)/.test(DASHBOARD), 'pinned toast must use the scene_pinned key');
});

check('dashboard exposes a pin toggle wired to the row', function () {
  assert.ok(
    /@click\.stop="toggleScenePin\(s\)"/.test(DASHBOARD),
    'toggle must be row-scoped and stop the click from opening the scene',
  );
  assert.ok(/function toggleScenePin\(s\)/.test(DASHBOARD), 'toggle handler must exist');
  assert.ok(
    /dashOwner\.value && dashName\.value/.test(DASHBOARD),
    'toggle must require a repo context',
  );
});

check('toggle calls the pin endpoint and updates after success', function () {
  const post = DASHBOARD.indexOf("'/scenes/' + encodeURIComponent(s.id) + '/pin?repo='");
  assert.ok(post > 0, 'toggle must call the scene pin endpoint with the current repo');
  assert.ok(/\{ pinned: next \}/.test(DASHBOARD), 'toggle must send the next pinned state');
  const mutate = DASHBOARD.indexOf('s.is_pinned = next ? 1 : 0');
  assert.ok(mutate > post, 'row state must only change inside the success handler');
  assert.ok(
    /\(b\.is_pinned \|\| 0\) - \(a\.is_pinned \|\| 0\)/.test(DASHBOARD),
    'list must be re-sorted with pinned first',
  );
});

check('locale packs carry the toggle copy', function () {
  ['scene_pin', 'scene_unpin', 'scene_pinned', 'scene_unpinned', 'scene_pin_failed'].forEach(
    function (key) {
      assert.ok(key in ZH, 'zh pack missing ' + key);
      assert.ok(key in EN, 'en pack missing ' + key);
    },
  );
});

console.log('  ' + passed + '/' + passed + ' assertions passed');