const assert = require('assert');
const path = require('path');
const { pathToFileURL } = require('url');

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

  check('目录映射覆盖全部 56 个 org/repo 权限点且互不重复', () => {
    const codes = mod.PERMISSION_CATALOGS.flatMap((catalog) => [...catalog.read, ...catalog.write]);
    assert.strictEqual(codes.length, 56);
    assert.strictEqual(new Set(codes).size, 56);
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

  testDone();

  function testDone() {
    console.log(`\n  ${passed} passed`);
  }
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
