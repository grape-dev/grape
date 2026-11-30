/*
 * Scene detail header inline edit — commit on blur, not only on Enter.
 *
 * The name/description fields in the scene detail header are plain inline
 * editors: clicking the text swaps in an <input>, Enter saves it. Mouse users
 * who click outside the field expect the edit to be committed too, so both
 * inputs must also save on blur — and doing so must not double-submit the same
 * edit when the field lost focus because Enter already closed the editor.
 *
 * Source-level guard (no browser needed), same shape as the other
 * tests/js/test_*.js view guards.
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'),
  'utf8'
);
const TPL = VIEW.slice(0, VIEW.indexOf('<script'));

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  \u2713 ' + name);
}

/**
 * The inline editor's opening tag for a given class. The same class is also
 * used by the create-scene form, so pick the input that already binds Enter —
 * that one is the detail-header inline editor this guard is about.
 */
function tagOf(cls) {
  const tags = TPL.split('<input').slice(1).map(function (chunk) {
    return '<input' + chunk.slice(0, chunk.indexOf('/>') + 2);
  });
  const hits = tags.filter(function (tag) {
    return tag.indexOf('class="' + cls + '"') >= 0 && tag.indexOf('@keyup.enter=') >= 0;
  });
  assert.strictEqual(hits.length, 1, 'expected exactly one inline editor input for ' + cls);
  return hits[0];
}

/** Body of a script-level function, from its `function` keyword to the next one. */
function fnBody(name) {
  const at = VIEW.indexOf('function ' + name + '(');
  assert.ok(at >= 0, 'script is missing function ' + name);
  const next = VIEW.indexOf('\nfunction ', at + 1);
  return VIEW.slice(at, next < 0 ? VIEW.length : next);
}

check('name field keeps Enter and also saves on blur', function () {
  const tag = tagOf('dbv-name-input');
  assert.ok(/@keyup\.enter="saveInlineEdit\('name'\)"/.test(tag), 'Enter must still save the name');
  assert.ok(/@blur="onInlineBlur\('name'\)"/.test(tag), 'blur must save the name');
});

check('description field keeps Enter and also saves on blur', function () {
  const tag = tagOf('dbv-desc-input');
  assert.ok(/@keyup\.enter="saveInlineEdit\('desc'\)"/.test(tag), 'Enter must still save the description');
  assert.ok(/@blur="onInlineBlur\('desc'\)"/.test(tag), 'blur must save the description');
});

check('blur handler is a real function and reuses the Enter save path', function () {
  const body = fnBody('onInlineBlur');
  assert.ok(/saveInlineEdit\(field\)/.test(body), 'blur must delegate to saveInlineEdit');
});

check('no double submit after Enter: blur returns early once the editor closed', function () {
  const body = fnBody('onInlineBlur');
  assert.ok(
    /if \(!inlineEdit\.value\) return/.test(body),
    'name blur must skip saving when the inline editor is already closed'
  );
  assert.ok(
    /else if \(!inlineEditDesc\.value\) return/.test(body),
    'description blur must skip saving when the inline editor is already closed'
  );
});

check('blur closes the name editor for an empty name', function () {
  const body = fnBody('onInlineBlur');
  assert.ok(
    /if \(field === 'name' && !val\) \{[\s\S]*inlineEdit\.value = false[\s\S]*return/.test(body),
    'an empty name on blur should be discarded, not submitted'
  );
});

console.log('\nscene inline edit blur: ' + passed + '/' + passed + ' passed');