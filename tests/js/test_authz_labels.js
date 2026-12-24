/*
 * authz 配置页文案工具（authzLabels.js）——中文标签/分组/档位/有效期。
 * 只断言纯函数；页面渲染由 build 与后续 UI 用例覆盖。
 */
const assert = require('assert');
const path = require('path');
const { pathToFileURL } = require('url');

(async () => {
  const mod = await import(
    pathToFileURL(
      path.resolve(__dirname, '../../src/api/frontend/app/src/lib/authzLabels.js'),
    ).href
  );
  let passed = 0;
  function check(name, fn) {
    fn();
    passed++;
    console.log('  ✓ ' + name);
  }

  check('优先使用后端 name_zh', () => {
    assert.strictEqual(
      mod.capabilityLabel({ code: 'repo.code.push', name_zh: '推送代码' }),
      '推送代码',
    );
    assert.strictEqual(
      mod.capabilityLabel({ code: 'repo.issue.close', name_zh: '关闭 Issue' }),
      '关闭 Issue',
    );
  });

  check('缺 name_zh 时用「域·资源·动作」兜底', () => {
    assert.strictEqual(mod.capabilityLabel({ code: 'repo.code.push' }), '仓库·代码·推送');
    assert.strictEqual(mod.capabilityLabel('self.credential.read'), '个人·凭据·查看');
    assert.strictEqual(mod.capabilityLabel('unknown'), 'unknown');
  });

  check('包名/原因码优先中文', () => {
    assert.strictEqual(mod.bundleLabel({ code: 'repo-writer', name_zh: '开发者（可推送代码）' }), '开发者（可推送代码）');
    assert.strictEqual(mod.bundleLabel({ code: 'custom-role' }), 'custom-role');
    assert.strictEqual(mod.reasonLabel({ reason: 'TIER_INSUFFICIENT', reason_zh: '权限档位不足' }), '权限档位不足');
    assert.strictEqual(mod.reasonLabel({ reason: 'ALLOW' }), 'ALLOW');
  });

  check('作用域中文化', () => {
    assert.strictEqual(mod.scopeLabel('platform'), '平台');
    assert.strictEqual(mod.scopeLabel('self'), '个人');
    assert.strictEqual(mod.scopeLabel('global'), '共享');
    assert.strictEqual(mod.scopeLabel('org:acme'), '组织 acme');
    assert.strictEqual(mod.scopeLabel('org:acme/repo:A'), '组织 acme / 仓库 A');
  });

  check('档位由 mutating 派生并可按档过滤', () => {
    assert.strictEqual(mod.tierOf({ mutating: 0 }), 'read');
    assert.strictEqual(mod.tierOf({ mutating: 1 }), 'write');
    const items = [
      { code: 'repo.code.read', mutating: 0 },
      { code: 'repo.code.push', mutating: 1 },
    ];
    assert.deepStrictEqual(mod.filterByTier(items, 'read').map((x) => x.code), ['repo.code.read']);
    assert.deepStrictEqual(mod.filterByTier(items, 'write').map((x) => x.code), ['repo.code.push']);
    assert.strictEqual(mod.tierLabel('read'), '只读');
  });

  check('按资源分组（标题中文、顺序稳定）', () => {
    const groups = mod.groupCapabilities([
      { code: 'repo.issue.read' },
      { code: 'repo.code.read' },
      { code: 'repo.code.push' },
    ]);
    assert.deepStrictEqual(groups.map((g) => g.title).sort(), ['Issue', '代码'].sort());
    const codeGroup = groups.find((g) => g.key === 'code');
    assert.strictEqual(codeGroup.items.length, 2);
  });

  check('有效期文案', () => {
    assert.strictEqual(mod.validUntilText(null), '长期有效');
    assert.strictEqual(mod.validUntilText(1000, 2000), '已过期');
    assert.strictEqual(mod.validUntilText(2000 + 86400 * 30, 2000), '剩余 30 天');
    assert.strictEqual(mod.validUntilText(2000 + 3600 * 3, 2000), '剩余 3 小时');
  });

  console.log(`  ${passed} checks passed`);
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});