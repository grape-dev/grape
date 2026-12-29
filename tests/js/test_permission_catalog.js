const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

const SERVICE = path.resolve(__dirname, '../../src/domains/authz/service.py');
const LOCALES = path.resolve(__dirname, '../../src/api/frontend/shell/locales');

function seedCapabilities() {
  const src = fs.readFileSync(SERVICE, 'utf8');
  const start = src.indexOf('SEED_CAPABILITIES');
  const end = src.indexOf('\n]', start);
  const body = src.slice(start, end);
  return new Set((body.match(/\("((?:org|repo)\.[a-z_.]+)"/g) || []).map((m) => m.slice(2, -1)));
}

function localeKeys(lang) {
  return Object.keys(JSON.parse(fs.readFileSync(path.join(LOCALES, lang, 'permissions.json'), 'utf8')));
}

(async () => {
  const mod = await import(
    pathToFileURL(
      path.resolve(__dirname, '../../src/api/frontend/app/src/views/permissions/permissionCatalog.js'),
    ).href
  );
  let passed = 0;
  function check(name, fn) {
    fn();
    passed++;
    console.log('  ✓ ' + name);
  }

  check('目录覆盖后端全部 61 个 org/repo 种子权限点且无重复', () => {
    const expected = seedCapabilities();
    const codes = mod.PERMISSION_CATALOGS.flatMap((catalog) => [...catalog.read, ...catalog.write]);
    const actual = new Set(codes);
    assert.deepStrictEqual([...expected].filter((code) => !actual.has(code)).sort(), []);
    assert.deepStrictEqual([...actual].filter((code) => !expected.has(code)).sort(), []);
    assert.strictEqual(codes.length, actual.size);
  });

  check('目录与权限点的中英文案 key 在语言包中均存在', () => {
    const zh = new Set(localeKeys('zh'));
    const en = new Set(localeKeys('en'));
    const keys = new Set();
    mod.PERMISSION_CATALOGS.forEach((catalog) => {
      keys.add(catalog.labelKey);
      keys.add(catalog.descKey);
      [...catalog.read, ...catalog.write].forEach((code) => {
        keys.add('cap_label_' + code.replace(/\./g, '_'));
      });
    });
    assert.deepStrictEqual([...keys].filter((key) => !zh.has(key)), []);
    assert.deepStrictEqual([...keys].filter((key) => !en.has(key)), []);
  });

  check('高风险目录的 org/repo 权限点按实际域分类，不按目录 domain 混发', () => {
    const danger = mod.PERMISSION_CATALOGS.find((catalog) => catalog.id === 'danger');
    const org = [...danger.read, ...danger.write].filter((code) => mod.capabilityDomainOf(code) === 'org');
    const repo = [...danger.read, ...danger.write].filter((code) => mod.capabilityDomainOf(code) === 'repo');
    assert.deepStrictEqual(org, ['org.member.remove', 'org.member.delete', 'org.settings.delete', 'org.repo.delete', 'org.repo.transfer']);
    assert.strictEqual(repo.length, 9);
    assert.strictEqual(org.length + repo.length, danger.read.length + danger.write.length);
  });

  check('目录状态由权限点反推，部分选择为自定义', () => {
    const code = mod.PERMISSION_CATALOGS.find((catalog) => catalog.id === 'codeReview');
    assert.strictEqual(mod.catalogState(code.read, code), 'ro');
    assert.strictEqual(mod.catalogState([...code.read, ...code.write], code), 'rw');
    assert.strictEqual(mod.catalogState(['repo.code.read', 'repo.issue.update'], code), 'custom');
    assert.strictEqual(mod.catalogState([], code), 'none');
  });

  check('目录快捷预设按可授予能力裁剪，不写入不可授予点', () => {
    const code = mod.PERMISSION_CATALOGS.find((catalog) => catalog.id === 'codeReview');
    const allowed = ['repo.code.read', 'repo.code.push'];
    const next = mod.applyCatalogLevel(['repo.issue.update'], code, 'rw', allowed);
    assert.deepStrictEqual(next.sort(), ['repo.code.push', 'repo.code.read']);
    assert.deepStrictEqual(mod.applyCatalogLevel(next, code, 'ro', allowed), ['repo.code.read']);
    assert.deepStrictEqual(mod.applyCatalogLevel(next, code, 'none', allowed), []);
  });

  check('目录摘要只返回已经选择权限点的目录', () => {
    const summaries = mod.catalogSummaries(['org.member.read', 'org.role.read', 'repo.code.read', 'repo.code.push']);
    assert.deepStrictEqual(summaries.map((item) => `${item.catalog.id}:${item.state}`), ['member:ro', 'codeReview:custom']);
  });

  console.log(`\n  ${passed} passed`);
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});