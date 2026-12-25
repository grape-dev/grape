/*
 * Issue #6477 — 托管列表星标点击错位（行为级回归）。
 *
 * 根因：点击后立即改 is_favorite，列表按实时关注状态重排，目标行跳到首位，
 * 点击位置换成别的仓库，继续点击表现为从首条起依次打星。
 *
 * 覆盖：
 *   1. 点击一行后，用载入快照排序，列表次序不变，其余行星标不变；
 *   2. 重新载入（重建快照）后，关注项置顶；
 *   3. 同名仓跨平台（gitcode:/github: 同 full_name）各自独立，不串位；
 *   4. ReposView 使用共享快照排序，星标写入键带平台前缀。
 *
 * 运行：node tests/js/test_issue_6477_favorite_click_order.js
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

const ROOT = path.resolve(__dirname, '../..');
const ORDER_MOD = path.join(ROOT, 'src/api/frontend/app/src/lib/repo-order.js');
const VIEW = path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function identity(r) {
  return r.repo_key || ((r.provider ? r.provider + ':' : '') + (r.full_name || ''));
}

function repo(repoKey, extra) {
  return Object.assign(
    { repo_key: repoKey, full_name: repoKey.split(':').pop(), is_hosted: true, created_at: '' },
    extra || {}
  );
}

function ordered(repos, snapshot, mod) {
  return repos.slice().sort((a, b) => mod.compareReposForDisplay(a, b, snapshot, identity));
}

async function main() {
  const mod = await import(pathToFileURL(ORDER_MOD).href);

  check('点击一行星标后列表次序不变，其余行状态不变', function () {
    const list = [repo('gitcode:me/school'), repo('gitcode:me/university'), repo('gitcode:me/lab')];
    const snapshot = mod.captureFavoriteOrder(list, identity);
    const before = ordered(list, snapshot, mod).map((r) => r.repo_key);
    list[1].is_favorite = true;
    list[1].favorite_at = '2026-12-09 10:00:00';
    const after = ordered(list, snapshot, mod);
    assert.deepStrictEqual(after.map((r) => r.repo_key), before, '点击目标行不得导致重排');
    after.forEach((r) => {
      if (r.repo_key !== 'gitcode:me/university') {
        assert.ok(!r.is_favorite, '其余行星标不应变化');
      }
    });
  });

  check('连续点击不同行不会从首条起依次打星', function () {
    const list = [repo('gitcode:me/a'), repo('gitcode:me/b'), repo('gitcode:me/c')];
    const snapshot = mod.captureFavoriteOrder(list, identity);
    const before = ordered(list, snapshot, mod).map((r) => r.repo_key);
    [list[2], list[1]].forEach((r, i) => {
      r.is_favorite = true;
      r.favorite_at = '2026-12-09 10:0' + (i + 1) + ':00';
      const after = ordered(list, snapshot, mod);
      assert.deepStrictEqual(after.map((x) => x.repo_key), before,
        '点击第 ' + (i === 0 ? 3 : 2) + ' 行后次序仍应保持');
      assert.ok(!after[0].is_favorite, '首条不得被联动打星');
    });
  });

  check('重新载入后关注项置顶（关注优先规则不回退）', function () {
    const list = [repo('gitcode:me/a'), repo('gitcode:me/b'), repo('gitcode:me/c')];
    list[1].is_favorite = true;
    list[1].favorite_at = '2026-12-09 10:00:00';
    const reloaded = ordered(list, mod.captureFavoriteOrder(list, identity), mod);
    assert.deepStrictEqual(
      reloaded.map((r) => r.repo_key),
      ['gitcode:me/b', 'gitcode:me/a', 'gitcode:me/c']
    );
  });

  check('同名仓跨平台各自独立，互不串位', function () {
    const list = [repo('gitcode:me/same'), repo('github:me/same')];
    const snapshot = mod.captureFavoriteOrder(list, identity);
    assert.deepStrictEqual(
      ordered(list, snapshot, mod).map((r) => r.repo_key),
      ['gitcode:me/same', 'github:me/same']
    );
    list[1].is_favorite = true;
    list[1].favorite_at = '2026-12-09 10:00:00';
    assert.deepStrictEqual(
      ordered(list, snapshot, mod).map((r) => r.repo_key),
      ['gitcode:me/same', 'github:me/same'],
      '点击 github 同名仓不得移动或点亮 gitcode 的同名仓'
    );
    assert.ok(!list[0].is_favorite);
    const reloaded = ordered(list, mod.captureFavoriteOrder(list, identity), mod);
    assert.deepStrictEqual(
      reloaded.map((r) => r.repo_key),
      ['github:me/same', 'gitcode:me/same'],
      '重新载入后只把被关注的那一条置顶'
    );
  });

  check('ReposView 使用载入快照排序并以平台前缀键写入关注', function () {
    const view = fs.readFileSync(VIEW, 'utf8');
    assert.ok(/import \{ captureFavoriteOrder, compareReposForDisplay \} from '\.\.\/lib\/repo-order\.js'/.test(view));
    assert.ok(/watch\(\s*repos\s*,[\s\S]{0,160}captureFavoriteOrder\(list, repoIdentity\)/.test(view));
    assert.ok(/compareReposForDisplay\(a, b, favoriteOrder\.value, repoIdentity\)/.test(view));
    assert.ok(/@click\.stop="toggleFavorite\(r, \$event\)"/.test(view));
    assert.ok(/:key="repoIdentity\(r\)"/.test(view));
    assert.ok(/const rk = repoIdentity\(r\)[\s\S]{0,120}\/repos\/favorite\?repo_key=/.test(view));

    const body = view.match(/function repoIdentity\(r\) \{[\s\S]*?\n\}/);
    assert.ok(body, 'ReposView 应定义 repoIdentity');
    const repoIdentity = eval('(function(){' + body[0] + '\nreturn repoIdentity})()');
    assert.strictEqual(repoIdentity({ repo_key: 'github:me/x', owner: 'a', name: 'b' }), 'github:me/x');
    assert.strictEqual(repoIdentity({ provider: 'gitcode', owner: 'me', name: 'x' }), 'gitcode:me/x');
    assert.strictEqual(repoIdentity({ owner: 'me', name: 'x' }), 'me/x');
  });

  console.log('\n#6477 星标点击次序回归全部通过 (' + passed + '/5)');
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});