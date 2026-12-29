const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

const ROOT = path.resolve(__dirname, '../..');
const VIEWS = path.join(ROOT, 'src/api/frontend/app/src/views');
const APP_JS = path.join(ROOT, 'src/api/frontend/shell/js/app.js');
const LINT_YML = path.join(ROOT, '.github/workflows/lint.yml');

function readView(rel) {
  return fs.readFileSync(path.join(VIEWS, rel), 'utf8');
}

function extractNamedFn(src, name) {
  let start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, `缺少函数 ${name}`);
  if (src.slice(start - 6, start) === 'async ') start -= 6;
  const braceOpen = src.indexOf('{', start);
  let depth = 0;
  for (let i = braceOpen; i < src.length; i += 1) {
    if (src[i] === '{') depth += 1;
    else if (src[i] === '}') {
      depth -= 1;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error(`函数 ${name} 花括号不配平`);
}

function extractComputedFn(src, name) {
  const start = src.indexOf('const ' + name + ' = computed(function (');
  assert.ok(start >= 0, `缺少 computed ${name}`);
  const fnStart = src.indexOf('function', start);
  const braceOpen = src.indexOf('{', fnStart);
  let depth = 0;
  for (let i = braceOpen; i < src.length; i += 1) {
    if (src[i] === '{') depth += 1;
    else if (src[i] === '}') {
      depth -= 1;
      if (depth === 0) return src.slice(fnStart, i + 1);
    }
  }
  throw new Error(`computed ${name} 花括号不配平`);
}

function makeDocument() {
  const byId = {};
  const attached = [];
  const document = {
    body: { style: { overflow: '' }, appendChild(el) { el.attached = true; attached.push(el); if (el.id) byId[el.id] = el; } },
    createElement() {
      const el = {
        id: '',
        innerHTML: '',
        style: {},
        onclick: null,
        remove() { el.removed = true; if (el.id && byId[el.id] === el) delete byId[el.id]; },
      };
      return el;
    },
    getElementById(id) {
      if (!byId[id]) byId[id] = { id, onclick: null, style: {}, remove() { delete byId[id]; } };
      return byId[id];
    },
  };
  return { document, attached };
}

let passed = 0;
async function check(name, fn) {
  await fn();
  passed += 1;
  console.log('  ✓ ' + name);
}

(async () => {
  const catalog = await import(
    pathToFileURL(path.join(VIEWS, 'permissions/permissionCatalog.js')).href
  );

  const catalogSrc = readView('permissions/permissionCatalog.js');
  const roleAdminSrc = readView('permissions/useRoleAdmin.js');
  const apiKeysSrc = readView('AccountApiKeys.vue');
  const appSrc = fs.readFileSync(APP_JS, 'utf8');

  await check('目录文案只暴露语言包 key，模块不再导出双语数组', () => {
    catalog.PERMISSION_CATALOGS.forEach((item) => {
      assert.ok(/^catalog_.*_label$/.test(item.labelKey), `${item.id} 缺少 labelKey`);
      assert.ok(/^catalog_.*_desc$/.test(item.descKey), `${item.id} 缺少 descKey`);
      assert.ok(!('label' in item), `${item.id} 不应内联 label`);
      assert.ok(!('desc' in item), `${item.id} 不应内联 desc`);
    });
    assert.ok(!('catalogDefaultCodes' in catalog), '未使用导出 catalogDefaultCodes 应已删除');
  });

  await check('useRoleAdmin 经由 showConfirm 置顶选项让 app 的确认弹层压过抽屉', () => {
    const { document, attached } = makeDocument();
    const closeConfirm = new Function('document', extractNamedFn(appSrc, 'closeConfirm') + '\nreturn closeConfirm;')(document);
    const showConfirm = new Function(
      'document', '_tSafe', 'closeConfirm',
      extractNamedFn(appSrc, 'showConfirm') + '\nreturn showConfirm;',
    )(document, () => '', closeConfirm);
    const showConfirmOnTop = new Function(
      'globalThis', extractNamedFn(roleAdminSrc, 'showConfirmOnTop') + '\nreturn showConfirmOnTop;',
    )({ app: { showConfirm } });
    let confirmed = 0;
    showConfirmOnTop('delete role?', () => { confirmed += 1; });
    const overlay = attached.find((el) => el.id === 'grapeConfirmOverlay');
    assert.strictEqual(overlay.style.zIndex, '2200');
    document.getElementById('grapeConfirmOk').onclick();
    assert.strictEqual(confirmed, 1);
  });

  await check('app.showConfirm 未传 top 时不抬 z-index，传 top 时设为 2200', () => {
    const { document, attached } = makeDocument();
    const closeConfirm = new Function('document', extractNamedFn(appSrc, 'closeConfirm') + '\nreturn closeConfirm;')(document);
    const showConfirm = new Function(
      'document', '_tSafe', 'closeConfirm',
      extractNamedFn(appSrc, 'showConfirm') + '\nreturn showConfirm;',
    )(document, () => '', closeConfirm);
    showConfirm('plain', () => {});
    assert.strictEqual(attached[0].style.zIndex, undefined);
    attached[0].remove();
    showConfirm('topped', () => {}, { top: true });
    assert.strictEqual(attached[1].style.zIndex, '2200');
  });

  await check('builder.partial 时 canSubmit 为 false 且 submitBuilder 不发起请求', () => {
    const issueFn = extractComputedFn(apiKeysSrc, 'builderIssue');
    const submitFn = extractComputedFn(apiKeysSrc, 'canSubmit');
    const submitBuilderFn = extractNamedFn(apiKeysSrc, 'submitBuilder');
    const issueOf = (builder) => new Function(
      'builder', 'applicableCatalogs', 'catalogState',
      `return (${issueFn})();`,
    )(builder, { value: catalog.PERMISSION_CATALOGS }, catalog.catalogState);
    const submitOf = (builder, issue) => new Function(
      'builder', 'builderIssue',
      `return (${submitFn})();`,
    )(builder, { value: issue });
    function state(partial) {
      const builder = { partial, name: 'ci-key', loading: false, busy: false, caps: ['repo.code.read'] };
      const issue = issueOf(builder);
      return { builder, issue, canSubmit: submitOf(builder, issue) };
    }

    const partial = state(true);
    assert.strictEqual(partial.issue, true);
    assert.strictEqual(partial.canSubmit, false);

    const complete = state(false);
    assert.strictEqual(complete.issue, false);
    assert.strictEqual(complete.canSubmit, true);

    let posts = 0;
    const submitBuilder = new Function(
      'canSubmit', 'builder', 'G', 'document', 'secret', 't', 'buildGrants', 'builderExpiresAt',
      extractNamedFn(apiKeysSrc, 'submitBuilder') + '\nreturn submitBuilder;',
    )(
      { value: partial.canSubmit },
      partial.builder,
      { API: { post() { posts += 1; } } },
      { body: { style: { overflow: '' } } },
      { plaintext: '', name: '', granted: '' },
      (key) => key,
      () => [],
      { value: '' },
    );
    submitBuilder();
    assert.strictEqual(posts, 0);
  });

  await check('范围加载部分失败时标记 partial 并给出错误提示，不静默吞掉', async () => {
    const builder = { loading: false, error: '', partial: false, orgs: [], repos: [] };
    const reposByOrg = new Map();
    let warns = 0;
    const load = new Function(
      'builder', 'G', 't', 'reposByOrg', 'console',
      extractNamedFn(apiKeysSrc, 'loadBuilderScopes') + '\nreturn loadBuilderScopes;',
    )(
      builder,
      {
        API: {
          async get(url) {
            if (url === '/orgs') return [{ id: 'o1' }];
            throw new Error('repo api failed');
          },
        },
      },
      (key) => key,
      reposByOrg,
      { warn() { warns += 1; } },
    );
    await load();
    assert.strictEqual(builder.partial, true);
    assert.strictEqual(builder.error, 'load_failed');
    assert.strictEqual(warns, 1);
    assert.strictEqual(builder.loading, false);
  });

  await check('组织权限页不再保留个人 Key 残留逻辑', () => {
    const src = readView('OrganizationPermissions.vue');
    assert.ok(src.indexOf('useKeyAdmin') < 0);
    assert.ok(src.indexOf('/authz/api-tokens') < 0);
    assert.ok(src.indexOf('initPersonalKeys') < 0);
    assert.ok(src.indexOf('keyEditSeq') < 0);
  });

  await check('AccountApiKeys 编辑 Key 死流程已移除且等级选项走 CATALOG_LEVELS', () => {
    assert.ok(apiKeysSrc.indexOf('useKeyAdmin') < 0);
    assert.ok(apiKeysSrc.indexOf('ensureEditMeta') < 0);
    assert.ok(apiKeysSrc.indexOf('openEditKeyState') < 0);
    assert.ok(/CATALOG_LEVELS/.test(apiKeysSrc));
    assert.ok(!/"\['rw','ro','none'\]"/.test(apiKeysSrc));
    assert.ok(apiKeysSrc.indexOf('catalogLevel ===') < 0);
  });

  await check('未使用的死视图 PersonalPermissions 已删除', () => {
    assert.ok(!fs.existsSync(path.join(VIEWS, 'PersonalPermissions.vue')));
  });

  await check('权限目录与契约套件已登记进 CI lint', () => {
    const lint = fs.readFileSync(LINT_YML, 'utf8');
    assert.ok(lint.includes('node tests/js/test_permission_catalog.js'));
    assert.ok(lint.includes('node tests/js/test_permission_center_contracts.js'));
  });

  console.log('\n  ' + passed + ' passed');
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});