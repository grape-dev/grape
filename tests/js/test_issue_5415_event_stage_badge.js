/*
 * Issue #5415 — 事件详情页阶段徽标 / 迷你进度条 / 流水线入口。
 *
 * 覆盖：
 *   1. 共享阶段元数据模块的顺序、配色、显示名、节点状态与定位函数；
 *   2. EventView 徽标/进度条/非流水线分支/流水线入口携带 repo+stage；
 *   3. Pipeline.focus(num, stage?) 新签名与节点高亮，旧 focus(num) 兼容；
 *   4. app.js 路由透传阶段与跨仓库切换/中止；
 *   5. AgentView 引用共享阶段顺序常量；
 *   6. zh/en 新增文案齐备。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

const ROOT = path.resolve(__dirname, '../..');
const FRONTEND = path.join(ROOT, 'src/api/frontend');
const STAGE_META = path.join(FRONTEND, 'app/src/lib/stage-meta.js');
const EVENT_VIEW = path.join(FRONTEND, 'app/src/views/EventView.vue');
const PIPELINE = path.join(FRONTEND, 'app/src/views/Pipeline.vue');
const PIPELINE_ENTRY = path.join(FRONTEND, 'app/src/views/entries/pipeline.js');
const AGENT_VIEW = path.join(FRONTEND, 'app/src/views/AgentView.vue');
const APP_JS = path.join(FRONTEND, 'shell/js/app.js');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

async function main() {
  const stage = await import(pathToFileURL(STAGE_META).href);

  check('STAGE_ORDER 固定五阶段顺序', function () {
    assert.deepStrictEqual(stage.STAGE_ORDER, ['vod', 'issue', 'coding', 'qa', 'sre']);
  });

  check('TAG_COLORS 复用既有阶段配色', function () {
    assert.strictEqual(stage.TAG_COLORS.vod, '#e86aa8');
    assert.strictEqual(stage.TAG_COLORS.issue, '#ff7a70');
    assert.strictEqual(stage.TAG_COLORS.coding, '#6fb4ff');
    assert.strictEqual(stage.TAG_COLORS.qa, '#b39bf2');
    assert.strictEqual(stage.TAG_COLORS.sre, '#ffc66e');
  });

  check('normalizeStage 大小写/非法值', function () {
    assert.strictEqual(stage.normalizeStage('Coding'), 'coding');
    assert.strictEqual(stage.normalizeStage(' qa '), 'qa');
    assert.strictEqual(stage.normalizeStage('autopilot'), '');
    assert.strictEqual(stage.normalizeStage(null), '');
  });

  check('stageLabel 支持 i18n 翻译并回退', function () {
    assert.strictEqual(stage.stageLabel('coding', function (k) { return k === 'pipeline.agent_coding' ? '编码' : k; }), '编码');
    assert.strictEqual(stage.stageLabel('coding', function (k) { return k; }), 'Coding');
  });

  check('nodeStatusKind 映射节点状态', function () {
    assert.strictEqual(stage.nodeStatusKind([0, 1, 2, 3], 0), 'dim');
    assert.strictEqual(stage.nodeStatusKind([0, 1, 2, 3], 1), 'run');
    assert.strictEqual(stage.nodeStatusKind([0, 1, 2, 3], 2), 'done');
    assert.strictEqual(stage.nodeStatusKind([0, 1, 2, 3], 3), 'failed');
  });

  check('stageIndexOf 支持带 id/tag 的自定义节点', function () {
    const nodes = [{ id: 'vod' }, { tag: 'Coding' }, { tag: 'qa' }];
    assert.strictEqual(stage.stageIndexOf(nodes, 'coding'), 1);
    assert.strictEqual(stage.stageIndexOf(nodes, 'sre'), -1);
  });

  const ev = fs.readFileSync(EVENT_VIEW, 'utf8');
  catchAll('EventView 引用共享阶段模块', function () {
    assert.ok(/from '\.\.\/lib\/stage-meta\.js'/.test(ev));
  });
  catchAll('EventView 渲染阶段徽标', function () {
    assert.ok(/ev__stagebadge/.test(ev));
    assert.ok(/isPipelineEvent/.test(ev));
    assert.ok(/stageBadgeLabel/.test(ev));
    assert.ok(/stageHoverTitle/.test(ev));
    assert.ok(/pipelineStage/.test(ev));
  });
  catchAll('EventView 非流水线事件显示中性标签', function () {
    assert.ok(/ev__nonpipeline/.test(ev));
    assert.ok(/non_pipeline_event/.test(ev));
    assert.ok(/startsWith\('#pr_'\)/.test(ev));
  });
  catchAll('EventView 流水线入口携带 repoKey + stage', function () {
    assert.ok(/nav\('pipe', pipelineIssueNum\.value, \{/.test(ev));
    assert.ok(/repoKey: data\.value\.repo_key \|\| ''/.test(ev));
    assert.ok(/stage: pipelineStage\.value/.test(ev));
  });

  const pipe = fs.readFileSync(PIPELINE, 'utf8');
  catchAll('Pipeline.focus 扩展可选 stage', function () {
    assert.ok(/function focus\(num, stage\)/.test(pipe));
    assert.ok(/focusStage\.value = focusId/.test(pipe));
    assert.ok(/const focusId = normalizeStage\(stage\)/.test(pipe));
    assert.ok(/function isFocusNode\(/.test(pipe));
    assert.ok(/function focusNodeStyle\(/.test(pipe));
    assert.ok(/scrollSelectedRow/.test(pipe));
  });
  catchAll('Pipeline 复用共享阶段常量', function () {
    assert.ok(/import \{[\s\S]*STAGE_ORDER[\s\S]*\} from '\.\.\/lib\/stage-meta\.js'/.test(pipe));
  });

  const entry = fs.readFileSync(PIPELINE_ENTRY, 'utf8');
  catchAll('renderPipeline 透传 stage', function () {
    assert.ok(/function \(data, focusIssueNum, focusStage\)/.test(entry));
    assert.ok(/vm\.focus\(focusIssueNum, focusStage\)/.test(entry));
  });

  const app = fs.readFileSync(APP_JS, 'utf8');
  catchAll('app.js 跨仓库校验/切换与阶段透传', function () {
    assert.ok(/_ensureRepoForNav/.test(app));
    assert.ok(/_sameRepoKey/.test(app));
    assert.ok(/renderPipeline\(d, param, _focusStage\)/.test(app));
  });

  // ── 行为级：stageIndexOf → focus 高亮联动 ──
  check('Pipeline.focus 命中行才高亮，未命中/旧签名不残留高亮', function () {
    const customNodes = [{ id: 'vod' }, { tag: 'Coding' }, { tag: 'qa' }];
    assert.strictEqual(stage.stageIndexOf(customNodes, 'coding'), 1, 'stageIndexOf 定位自定义节点');

    function runFocus(pipes, num, focusArg, initial) {
      const body = extractFn(pipe, 'focus');
      const refs = {
        focusStage: { value: initial || '' },
        activeIdx: { value: 0 },
        page: { value: 1 },
      };
      let scrolled = 0;
      const runner = new Function(
        'allPipes', 'filteredPipes', 'PER_PAGE', 'page', 'activeIdx', 'focusStage',
        'normalizeStage', 'clampPage', 'scrollSelectedRow',
        body + '\nfocus(' + JSON.stringify(String(num)) + ', ' + JSON.stringify(focusArg) + ');' +
        '\nreturn { focusStage: focusStage.value, activeIdx: activeIdx.value, page: page.value };'
      );
      const out = runner(
        { value: pipes }, { value: pipes }, 10, refs.page, refs.activeIdx, refs.focusStage,
        stage.normalizeStage, function () {}, function () { scrolled++; }
      );
      return {
        focusStage: out.focusStage,
        activeIdx: out.activeIdx,
        page: out.page,
        scrolled: scrolled,
      };
    }

    const pipes = [{ issue_id: '#120' }, { issue_id: '#123' }, { issue_id: '124' }];
    const hit = runFocus(pipes, '#123', 'CODING', 'sre');
    assert.strictEqual(hit.focusStage, 'coding', '命中行：高亮阶段被规范化并生效');
    assert.strictEqual(hit.activeIdx, 1, '命中行：目标行被选中');
    assert.strictEqual(hit.scrolled, 1, '命中行且有阶段：滚动到选中行');

    const miss = runFocus(pipes, '#999', 'coding', 'sre');
    assert.strictEqual(miss.focusStage, '', '目标行不在已加载列表：不残留阶段高亮');
    assert.strictEqual(miss.activeIdx, 0, '未命中不改变选中行');
    assert.strictEqual(miss.scrolled, 0);

    const legacy = runFocus(pipes, '124', undefined, 'qa');
    assert.strictEqual(legacy.focusStage, '', '旧 focus(num) 不设置阶段高亮');
    assert.strictEqual(legacy.activeIdx, 2, '旧 focus(num) 仍选中目标行');
    assert.strictEqual(legacy.scrolled, 0, '旧 focus(num) 不滚动的既有行为保持不变');
  });

  // ── 行为级：跨仓导航只在清单内切换，无法解析即中止 ──
  check('app.js _ensureRepoForNav 命中清单才切换，否则提示中止', function () {
    function runNav(target, opts) {
      const session = {};
      if (opts.current) session.currentRepo = JSON.stringify(opts.current);
      const calls = { toast: [], applied: [] };
      const win = {
        _managedRepoOrgMap: opts.orgMap || {},
        _managedRepoFlags: opts.flags || {},
      };
      const body = ['stripRepoPrefix', '_sameRepoKey', '_findManagedRepo', '_ensureRepoForNav', '_defaultRepoState']
        .map(function (n) { return extractFn(app, n); }).join('\n');
      const runner = new Function(
        'currentRepo', '_applyRepoState', 'showToast', 'I18N', '_sidebarReposAll',
        '_cachedReposData', 'window',
        body + '\nreturn _ensureRepoForNav(' + JSON.stringify(target) + ');'
      );
      const result = runner(
        function () {
          return session.currentRepo ? JSON.parse(session.currentRepo) : null;
        },
        function (state) { calls.applied.push(state); return state; },
        function (msg) { calls.toast.push(msg); },
        { t: function (k) { return k; } },
        opts.sidebar || [],
        opts.cached || null,
        win
      );
      return { result: result, calls: calls };
    }

    const repo = {
      full_name: 'acme/demo', owner: 'acme', name: 'demo',
      repo_key: 'gitcode:acme/demo', is_org_repo: true, org_id: 'org-1',
    };
    const same = runNav('acme/demo', {
      current: { fullName: 'acme/demo', repoKey: 'gitcode:acme/demo' },
    });
    assert.strictEqual(same.result, true, '同仓直接放行');
    assert.strictEqual(same.calls.applied.length, 0);
    assert.strictEqual(same.calls.toast.length, 0);

    const hit = runNav('gitcode:acme/demo', { sidebar: [repo] });
    assert.strictEqual(hit.result, true, '托管清单命中 → 切换');
    assert.strictEqual(hit.calls.toast.length, 0);
    assert.deepStrictEqual(hit.calls.applied[0], {
      fullName: 'acme/demo', owner: 'acme', name: 'demo',
      repoKey: 'gitcode:acme/demo', isOrgRepo: true, orgId: 'org-1',
    }, '切换状态复用 _defaultRepoState 且保留 repo_key/组织上下文');

    const cached = runNav('acme/demo', { cached: { repos: [repo] } });
    assert.strictEqual(cached.result, true, '缓存清单命中 → 切换');
    assert.strictEqual(cached.calls.applied.length, 1);

    const miss = runNav('acme/missing', { sidebar: [repo] });
    assert.strictEqual(miss.result, false, '格式合法但不在托管/缓存清单 → 中止');
    assert.strictEqual(miss.calls.applied.length, 0);
    assert.deepStrictEqual(miss.calls.toast, ['events.cross_repo_unresolved']);

    const bad = runNav('acme', { sidebar: [repo] });
    assert.strictEqual(bad.result, false, '格式非法 → 中止');
    assert.deepStrictEqual(bad.calls.toast, ['events.cross_repo_unresolved']);

    // 同名异平台：目标带前缀时不得按裸名判同（否则不切换/切到错误平台）。
    const crossAbort = runNav('gitcode:acme/demo', {
      current: { fullName: 'acme/demo', repoKey: 'gitee:acme/demo' },
      sidebar: [Object.assign({}, repo, { repo_key: 'gitee:acme/demo' })],
    });
    assert.strictEqual(crossAbort.result, false, '同名异平台且目标平台不在清单 → 中止（不误判同仓）');
    assert.strictEqual(crossAbort.calls.applied.length, 0);
    assert.deepStrictEqual(crossAbort.calls.toast, ['events.cross_repo_unresolved']);

    const crossHit = runNav('gitcode:acme/demo', {
      current: { fullName: 'acme/demo', repoKey: 'gitee:acme/demo' },
      sidebar: [repo],
    });
    assert.strictEqual(crossHit.result, true, '同名异平台且目标平台在清单 → 切换');
    assert.strictEqual(crossHit.calls.applied.length, 1);
    assert.strictEqual(crossHit.calls.applied[0].repoKey, 'gitcode:acme/demo');
  });

  const agent = fs.readFileSync(AGENT_VIEW, 'utf8');
  catchAll('AgentView 引用共享阶段顺序常量', function () {
    assert.ok(/import \{ STAGE_ORDER \} from '@\/lib\/stage-meta\.js'/.test(agent));
    assert.ok(/STAGE_ORDER\.forEach/.test(agent));
  });

  catchAll('zh/en 新增文案齐备', function () {
    for (const lang of ['zh', 'en']) {
      const data = JSON.parse(
        fs.readFileSync(path.join(FRONTEND, `shell/locales/${lang}/events.json`), 'utf8')
      );
      for (const key of ['pipeline_entry', 'non_pipeline_event', 'cross_repo_unresolved', 'stage_progress_title']) {
        assert.ok(data[key], `${lang}.events.${key} 缺失`);
      }
    }
  });

  console.log('\n#5415 全部通过 (' + passed + '/' + passed + ')');
}

function catchAll(name, fn) {
  try {
    check(name, fn);
  } catch (e) {
    console.error('  ✗ ' + name);
    throw e;
  }
}

// 从 .vue/.js 源码按大括号配对抽出函数体，供无 DOM 的纯 JS 沙箱做行为验证。
function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, '未找到函数 ' + name);
  const braceStart = src.indexOf('{', src.indexOf(')', start));
  let depth = 0;
  for (let i = braceStart; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('无法配对 ' + name);
}

main().catch(function (e) {
  console.error(e && e.stack ? e.stack : e);
  process.exit(1);
});
