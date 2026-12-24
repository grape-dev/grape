const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const USE_KEY_ADMIN = path.join(
  ROOT,
  'src/api/frontend/app/src/views/permissions/useKeyAdmin.js',
);
const VIEW = path.join(ROOT, 'src/api/frontend/app/src/views/PermissionsView.vue');

function readLocale(lang) {
  return JSON.parse(
    fs.readFileSync(
      path.join(ROOT, `src/api/frontend/shell/locales/${lang}/permissions.json`),
      'utf8',
    ),
  );
}

function loadUseKeyAdmin() {
  const src = fs
    .readFileSync(USE_KEY_ADMIN, 'utf8')
    .replace(/^import\s+\{[^}]*\}\s+from\s+'vue'\s*$/m, '')
    .replace(/\bexport\s+function\s+useKeyAdmin/, 'function useKeyAdmin');
  const ref = (v) => ({ value: v });
  return new Function('ref', `${src}\nreturn useKeyAdmin`)(ref);
}

(async () => {
  const zh = readLocale('zh');
  const en = readLocale('en');
  for (const [lang, dict] of [['zh', zh], ['en', en]]) {
    for (const key of ['ungranted', 'go_grant', 'editing_key', 'key_detail', 'loading']) {
      assert.strictEqual(typeof dict[key], 'string', `${lang} missing ${key}`);
      assert.ok(dict[key].length > 0, `${lang} empty ${key}`);
    }
    assert.ok(dict.editing_key.includes('{name}'), `${lang} editing_key lacks key name slot`);
  }
  assert.strictEqual(zh.ungranted, '尚未授权');
  console.log('  ✓ zh/en feedback copy');

  const useKeyAdmin = loadUseKeyAdmin();
  const bindings = [
    {
      subject_ref: 'key:1',
      status: 'active',
      bundle_code: 'b1',
      scope_ref: 'org:acme',
      capabilities: [{ code: 'org.member.read' }],
    },
    {
      subject_ref: 'key:1',
      status: 'active',
      bundle_code: 'b2',
      scope_ref: 'org:acme/repo:web',
      capabilities: [{ code: 'repo.code.read' }],
    },
  ];
  const api = {
    get: async (url) => {
      if (url.includes('/authz/key-bindings')) return { items: bindings };
      if (url.includes('/authz/repos')) return { items: [] };
      return { items: [] };
    },
  };
  const call = async (method, url) => api.get(url);
  const tokens = { value: [{ id: '1', name: 'ci-key' }, { id: '2', name: 'plain-key' }] };
  const admin = useKeyAdmin({
    API: api,
    orgId: { value: 'acme' },
    tokens,
    caps: {
      value: [
        { code: 'org.member.read', domain: 'org' },
        { code: 'repo.code.read', domain: 'repo' },
      ],
    },
    call,
    t: (k) => k,
    G: { app: { showToast: () => {} } },
    orgNameOf: (x) => x,
    scopeLabel: (x) => x,
    setTab: () => {},
  });
  await admin.loadKeyScopes(tokens.value);
  assert.deepStrictEqual(admin.keyScopes.value['2'], []);
  assert.deepStrictEqual(admin.keyScopes.value['1'], ['org:acme', 'org:acme/repo:web']);

  await admin.toggleKey('2');
  assert.strictEqual(admin.keyDetailId.value, '2');
  assert.deepStrictEqual(admin.keyDetail.value, []);
  assert.strictEqual(admin.keyDetailLoading.value, false);
  await admin.toggleKey('2');
  assert.strictEqual(admin.keyDetailId.value, '');

  await admin.toggleKey('1');
  assert.strictEqual(admin.keyDetailId.value, '1');
  assert.strictEqual(admin.keyDetailLoading.value, false);
  assert.strictEqual(admin.keyDetail.value.length, 2);

  await admin.showKeyScope('1', 'org:acme/repo:web');
  assert.strictEqual(admin.keyDetailScope.value, 'org:acme/repo:web');
  assert.strictEqual(admin.keyDetail.value.length, 1);

  const edit = admin.editKey('1');
  assert.strictEqual(admin.keyEditorOpen.value, true);
  assert.strictEqual(admin.keyId.value, '1');
  assert.strictEqual(admin.keyDetailId.value, '');
  assert.strictEqual(admin.keyEditorHighlight.value, true);
  assert.strictEqual(admin.keyEditSeq.value, 1);
  await edit;
  assert.strictEqual(admin.keyRows.value.length, 2);

  const editAgain = admin.editKey('1');
  assert.strictEqual(admin.keyEditSeq.value, 2);
  await editAgain;

  await admin.toggleKey('1');
  assert.strictEqual(admin.keyEditorOpen.value, false);
  assert.strictEqual(admin.keyEditorHighlight.value, false);
  assert.strictEqual(admin.keyDetailId.value, '1');
  console.log('  ✓ inline view, scope chip click and edit highlight state');

  const pending = [];
  const slowAdmin = useKeyAdmin({
    API: {
      get: () => new Promise((resolve) => pending.push(resolve)),
    },
    orgId: { value: 'acme' },
    tokens,
    caps: { value: [] },
    call: async (method, url) => {
      if (url.includes('/authz/key-bindings')) {
        return new Promise((resolve) => pending.push(resolve));
      }
      return { items: [] };
    },
    t: (k) => k,
    G: { app: { showToast: () => {} } },
    orgNameOf: (x) => x,
    scopeLabel: (x) => x,
    setTab: () => {},
  });
  const first = slowAdmin.toggleKey('1');
  const second = slowAdmin.toggleKey('2');
  pending[1]({ items: bindings });
  await new Promise((resolve) => setTimeout(resolve, 0));
  pending[0]({ items: bindings });
  await Promise.all([first, second]);
  assert.strictEqual(slowAdmin.keyDetailId.value, '2');
  assert.deepStrictEqual(slowAdmin.keyDetail.value, []);
  assert.strictEqual(slowAdmin.keyDetailLoading.value, false);
  console.log('  ✓ stale detail response does not overwrite current selection');

  const src = fs.readFileSync(VIEW, 'utf8');
  const tokensIdx = src.indexOf('v-for="k in tokens"');
  assert.ok(tokensIdx > 0, 'API key table rows missing');
  const beforeTable = src.slice(Math.max(0, tokensIdx - 400), tokensIdx);
  assert.ok(beforeTable.includes('<div class="tw">'), 'API key table lacks scroll wrapper');
  const tbodyEnd = src.indexOf('</tbody>', tokensIdx);
  const keyTable = src.slice(tokensIdx, tbodyEnd);
  assert.ok(keyTable.includes('v-if="keyDetailId === k.id"'), 'missing inline detail row');
  assert.ok(keyTable.includes("t('ungranted')"), 'missing ungranted prompt');
  assert.ok(keyTable.includes("t('go_grant')"), 'missing go-grant entry');
  assert.ok(keyTable.includes('editKey(k.id)'), 'go-grant must open the editor');
  assert.ok(keyTable.includes(':aria-expanded="keyDetailId === k.id"'), 'view lacks aria-expanded');
  assert.ok(keyTable.includes(':aria-controls="\'key-detail-\' + k.id"'), 'view lacks aria-controls');
  assert.ok(!src.includes('<div v-if="keyDetailId" class="perm-detail">'), 'shared detail area still present');
  const editorIdx = src.indexOf('id="key-editor-panel"');
  assert.ok(editorIdx > 0, 'editor panel missing');
  const editorSlice = src.slice(editorIdx, editorIdx + 600);
  assert.ok(editorSlice.includes('ref="keyEditorEl"'), 'editor missing ref');
  assert.ok(editorSlice.includes("'is-highlight': keyEditorHighlight"), 'editor missing highlight binding');
  assert.ok(editorSlice.includes('tabindex="-1"'), 'editor missing focus target');
  assert.ok(src.includes("t('editing_key', { name: editingKeyName })"), 'editor missing current key name');
  assert.ok(src.includes("String(keyId) === String(k.id)") && src.includes('aria-controls="key-editor-panel"'), 'edit lacks aria state');
  assert.ok(src.includes('keyEditorEl.value') && src.includes('scrollIntoView'), 'edit lacks scroll positioning');
  assert.ok(src.includes('prefers-reduced-motion: reduce'), 'missing reduced-motion fallback');

  function blockAt(source, start) {
    assert.strictEqual(source[start], '{', 'expected block start');
    let depth = 0;
    for (let i = start; i < source.length; i += 1) {
      if (source[i] === '{') depth += 1;
      else if (source[i] === '}') {
        depth -= 1;
        if (depth === 0) return source.slice(start, i + 1);
      }
    }
    throw new Error('unclosed block');
  }
  function fnBody(source, name) {
    const idx = source.indexOf(`function ${name}(`);
    assert.ok(idx > -1, `missing function ${name}`);
    const brace = source.indexOf('{', idx);
    return source.slice(idx, brace + blockAt(source, brace).length);
  }
  function evalExpr(expr, scope) {
    return new Function('k', 'keyScopes', 'keyDetailId', 'keyDetailScope', 'keyDetailLoading', 'keyDetailShown', 'keyEditorOpen', 'keyId', 'canMember', 'editingKeyName', 't', 'scopeLabel', 'capName', `return (${expr})`)(...[
      scope.k, scope.keyScopes, scope.keyDetailId, scope.keyDetailScope, scope.keyDetailLoading,
      scope.keyDetailShown, scope.keyEditorOpen, scope.keyId, scope.canMember, scope.editingKeyName,
      scope.t, scope.scopeLabel, scope.capName,
    ]);
  }

  const editorCompIdx = src.indexOf('const editingKeyName = computed(() =>');
  assert.ok(editorCompIdx > -1, 'editingKeyName computed missing');
  const editingKeyBody = blockAt(src, src.indexOf('{', editorCompIdx));
  const editingKeyNameOf = new Function('tokens', 'keyId', 't', editingKeyBody);
  const tStub = (k) => k;
  assert.strictEqual(
    editingKeyNameOf({ value: [{ id: '1', name: 'ci-key' }] }, { value: '1' }, tStub),
    'ci-key',
  );
  assert.strictEqual(
    editingKeyNameOf({ value: [{ id: '2' }] }, { value: '2' }, tStub),
    'unnamed',
  );
  assert.strictEqual(
    editingKeyNameOf({ value: [{ id: '1' }] }, { value: '99' }, tStub),
    'unnamed',
  );
  assert.strictEqual(editingKeyNameOf({ value: [{ id: '1' }] }, { value: '' }, tStub), '');
  console.log('  ✓ editor shows the current key name from real state');

  const reducedFn = new Function('window', `return (${fnBody(src, 'prefersReducedMotion')})`);
  assert.strictEqual(reducedFn(undefined)(), false);
  assert.strictEqual(reducedFn({})(), false);
  assert.strictEqual(reducedFn({ matchMedia: () => ({ matches: false }) })(), false);
  assert.strictEqual(reducedFn({ matchMedia: () => ({ matches: true }) })(), true);

  const watchIdx = src.indexOf('watch(keyEditSeq, async () =>');
  assert.ok(watchIdx > -1, 'keyEditSeq watcher missing');
  const watchBody = blockAt(src, src.indexOf('{', watchIdx));
  const runWatch = async (el, reduced) => {
    const calls = { scroll: [], focus: [] };
    const target = el ? {
      scrollIntoView(opts) { calls.scroll.push(opts); },
      focus(opts) { calls.focus.push(opts); },
    } : null;
    const nextTick = async () => {};
    const keyEditorEl = { value: target };
    const prefersReducedMotion = () => reduced;
    const watcher = new Function(
      'nextTick', 'keyEditorEl', 'prefersReducedMotion',
      `return (async () => ${watchBody})()`,
    );
    await watcher(nextTick, keyEditorEl, prefersReducedMotion);
    return calls;
  };

  const smoothCalls = await runWatch(true, false);
  assert.deepStrictEqual(smoothCalls.scroll, [{ behavior: 'smooth', block: 'start' }]);
  assert.deepStrictEqual(smoothCalls.focus, [{ preventScroll: true }]);
  const reducedCalls = await runWatch(true, true);
  assert.deepStrictEqual(reducedCalls.scroll, [{ behavior: 'auto', block: 'start' }]);
  assert.deepStrictEqual(reducedCalls.focus, [{ preventScroll: true }]);
  const missingCalls = await runWatch(false, false);
  assert.deepStrictEqual(missingCalls.scroll, []);
  assert.deepStrictEqual(missingCalls.focus, []);
  await runWatch(null, false);
  console.log('  ✓ editor watcher scrolls, focuses and honors reduced motion');

  const viewBtn = keyTable.match(/<button class="bt bt-s bt-o"\s+:aria-expanded="([^"]+)"\s+:aria-controls="([^"]+)"/);
  assert.ok(viewBtn, 'view button aria bindings missing');
  const editBtn = keyTable.match(/<button class="bt bt-s bt-o"\s+:aria-expanded="([^"]+)"\s+aria-controls="([^"]+)"/);
  assert.ok(editBtn, 'edit button aria bindings missing');
  assert.ok(!keyTable.includes('v-if="canMember"'), 'API key actions must not gate on org membership (issue #7841)');
  const editorOpenCond = src.match(/<div v-if="([^"]+)"\s+id="key-editor-panel"/)[1];
  assert.ok(!editorOpenCond.includes('canMember'), 'editor panel must open without org membership (issue #7841)');
  const inlineTpl = keyTable.slice(keyTable.indexOf('<tr v-if="keyDetailId === k.id"'));
  const inlineCond = inlineTpl.match(/<tr v-if="([^"]+)"/)[1];
  const panelTpl = inlineTpl.match(/<div[^>]*class="perm-inline-panel"[^>]*>/)[0];
  const panelIdExpr = panelTpl.match(/:id="([^"]+)"/)[1];
  const panelLabelExpr = panelTpl.match(/:aria-label="([^"]+)"/)[1];
  const ungrantedCond = inlineTpl.match(/<template v-if="([^"]+)"/)[1];
  const loadingExpr = inlineTpl.match(/<span v-else-if="([^"]+)"/)[1];

  const base = {
    k: { id: '1' }, keyScopes: { 1: ['org:acme'] }, keyDetailId: '', keyDetailScope: '',
    keyDetailLoading: false, keyDetailShown: [{ scope_ref: 'org:acme', bundle_code: 'b1', caps: [] }],
    keyEditorOpen: false, keyId: '', canMember: true, editingKeyName: '', t: (k) => k,
    scopeLabel: (x) => x, capName: (x) => x,
  };
  assert.strictEqual(evalExpr(viewBtn[1], base), false);
  assert.strictEqual(evalExpr(viewBtn[2], base), 'key-detail-1');
  assert.strictEqual(evalExpr(editBtn[1], base), false);
  assert.strictEqual(editBtn[2], 'key-editor-panel');
  assert.strictEqual(evalExpr(inlineCond, base), false);
  const openState = { ...base, keyDetailId: '1' };
  assert.strictEqual(evalExpr(viewBtn[1], openState), true);
  assert.strictEqual(evalExpr(inlineCond, openState), true);
  assert.strictEqual(evalExpr(panelIdExpr, openState), 'key-detail-1');
  assert.strictEqual(evalExpr(panelLabelExpr, openState), 'key_detail');
  assert.strictEqual(evalExpr(editBtn[1], { ...base, keyEditorOpen: true, keyId: '1' }), true);
  assert.strictEqual(evalExpr(editBtn[1], { ...base, keyEditorOpen: true, keyId: '2' }), false);
  assert.strictEqual(evalExpr(editorOpenCond, { ...base, keyEditorOpen: true, canMember: false }), true);

  assert.strictEqual(evalExpr(ungrantedCond, { ...base, keyScopes: {} }), true);
  assert.strictEqual(evalExpr(ungrantedCond, openState), false);
  assert.strictEqual(evalExpr(loadingExpr, { ...openState, keyDetailLoading: true }), true);
  assert.ok(inlineTpl.includes("t('go_grant')"), 'go-grant entry missing from inline panel');
  const goGrantBtn = inlineTpl.match(/<button[^>]*@click="editKey\(k\.id\)"[^>]*>\{\{\s*t\('go_grant'\)\s*\}\}/);
  assert.ok(goGrantBtn, 'go-grant button missing from inline panel');
  assert.ok(!goGrantBtn[0].includes('v-if='), 'go-grant entry must not gate on org membership (issue #7841)');
  assert.ok(inlineTpl.includes("t('loading')"), 'loading state missing from inline panel');
  assert.ok(inlineTpl.includes('keyDetailShown'), 'detail rows missing from inline panel');
  console.log('  ✓ inline panel renders per-key ARIA state and detail branches');

  console.log('\ntest_issue_7889_key_actions_feedback: passed');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});