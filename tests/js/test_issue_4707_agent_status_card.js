/*
 * Issue #4707 — 「AGENT 节点状态」卡片按场景节点派生（前端源码级 + 纯函数行为回归）
 *
 * 运行：node tests/js/test_issue_4707_agent_status_card.js
 *
 * 缺陷：卡片原样遍历 `tk.agent_statuses`（/issues/mine 字段，后端此前固定 5 节点），
 *   4 节点场景多画 SRE；且 `loadDetailExtras` 刷新把 `pipeline.data` 置 null，
 *   卡片与「流水线场景」卡一起闪断、随视图/入口间歇消失。
 *
 * 验证点：
 *   1. 状态码 0/1/2/3/4/5 → pending/running/completed/failed/cancelled/skipped；
 *      #6539 新增 6 → failed_passed（失败但已越过）。
 *   2. 场景节点派生：4 节点 → 4 行无 sre，label 取 name||id||tag，seq 取 latest_event.seq。
 *   3. 兜底过滤：pipeline.data 未就绪时按已知节点集合过滤 agent_statuses，绝不复活 sre；
 *      从未加载过（无帧）→ 整卡不渲染。
 *   4. 刷新不闪断：loadDetailExtras 只置 loading、不清空 data；旧帧带 task 身份。
 *   5. 卡片接线：sm 补 skipped、两个挂载点共用同一 computed、双语文案齐备。
 */
'use strict'

const assert = require('node:assert')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')

const ROOT = path.resolve(__dirname, '..', '..')
const VIEW_PATH = path.join(ROOT, 'src/api/frontend/app/src/views/IssuesView.vue')
const LIB_PATH = path.join(ROOT, 'src/api/frontend/app/src/lib/agentStatusCard.js')

const VIEW = fs.readFileSync(VIEW_PATH, 'utf8')

let passed = 0
function check(name, fn) {
  try {
    fn()
  } catch (e) {
    console.error('  ✗ ' + name + '\n    ' + (e && e.message))
    throw e
  }
  passed++
  console.log('  ✓ ' + name)
}

function readLocale(lang) {
  return JSON.parse(
    fs.readFileSync(
      path.join(ROOT, 'src/api/frontend/shell/locales', lang, 'tasks.json'),
      'utf8',
    ),
  )
}

// lib 是 ESM（Vue 侧 import）——复制成临时 .mjs 后动态 import，与 test_issue_2649 同款做法。
function loadLib() {
  assert.ok(fs.existsSync(LIB_PATH), '缺少纯函数模块 lib/agentStatusCard.js')
  const tmp = path.join(os.tmpdir(), 'agentStatusCard-' + process.pid + '.mjs')
  fs.writeFileSync(tmp, fs.readFileSync(LIB_PATH, 'utf8'))
  return import('file://' + tmp).then((m) => {
    fs.unlinkSync(tmp)
    return m
  })
}

const NODES_4 = [
  { id: 'vod', tag: 'vod', name: 'VOD', node_status: 2, latest_event: { seq: 11 } },
  { id: 'issue', tag: 'issue', name: 'Issue', node_status: 2, latest_event: { seq: 12 } },
  { id: 'coding', tag: 'coding', name: 'Coding', node_status: 1, latest_event: { seq: 13 } },
  { id: 'qa', tag: 'qa', name: 'QA', node_status: 0, latest_event: null },
]

// 后端旧口径（固定 5 节点）字段形态：4 节点场景会多一条 sre
const STATUSES_5 = [
  { agent: 'vod', label: 'VOD', status: 'completed', status_num: 2, latest_seq: 11, latest_title: '' },
  { agent: 'issue', label: 'Issue', status: 'completed', status_num: 2, latest_seq: 12, latest_title: '' },
  { agent: 'coding', label: 'Coding', status: 'running', status_num: 1, latest_seq: 13, latest_title: '' },
  { agent: 'qa', label: 'QA', status: 'pending', status_num: 0, latest_seq: null, latest_title: '' },
  { agent: 'sre', label: 'SRE', status: 'pending', status_num: 0, latest_seq: null, latest_title: '' },
]

;(async function main() {
  const lib = await loadLib()

  console.log('\n1. 状态码映射')
  check('0/1/2/3/4/5 → pending/running/completed/failed/cancelled/skipped', function () {
    const want = ['pending', 'running', 'completed', 'failed', 'cancelled', 'skipped']
    want.forEach(function (s, i) {
      assert.strictEqual(lib.agentStatusKey(i), s, 'node_status=' + i)
      assert.strictEqual(lib.agentStatusKey(s), s, 'status=' + s)
    })
  })
  check('skipped 不再落到 pending，未知值按 pending 容错', function () {
    assert.strictEqual(lib.agentStatusKey(5), 'skipped')
    assert.strictEqual(lib.agentStatusKey('skipped'), 'skipped')
    assert.strictEqual(lib.agentStatusKey(undefined), 'pending')
    assert.strictEqual(lib.agentStatusKey('weird'), 'pending')
    assert.strictEqual(lib.agentStatusKey('current'), 'running')
  })
  check('#6539 状态码 6 → failed_passed（失败但已越过）', function () {
    assert.strictEqual(lib.agentStatusKey(6), 'failed_passed')
    assert.strictEqual(lib.agentStatusKey('failed_passed'), 'failed_passed')
  })

  console.log('\n2. 场景节点派生（pipeline.nodes 优先）')
  check('4 节点场景 → 4 行、无 sre、顺序与场景一致', function () {
    const rows = lib.rowsFromNodes(NODES_4)
    assert.deepStrictEqual(
      rows.map(function (r) { return r.agent }),
      ['vod', 'issue', 'coding', 'qa'],
    )
    assert.ok(!rows.some(function (r) { return r.agent === 'sre' }), '不得出现 sre')
  })
  check('label 取 name || id || tag，seq 取 latest_event.seq', function () {
    const rows = lib.rowsFromNodes(NODES_4)
    assert.deepStrictEqual(
      rows.map(function (r) { return r.label }),
      ['VOD', 'Issue', 'Coding', 'QA'],
    )
    assert.strictEqual(rows[2].latest_seq, 13)
    assert.strictEqual(rows[3].latest_seq, null)
    const noName = lib.rowsFromNodes([{ id: 'org_vod', tag: 'vod', node_status: 1 }])
    assert.strictEqual(noName[0].label, 'org_vod', 'name 缺失回退 id')
    const tagOnly = lib.rowsFromNodes([{ tag: 'qa', node_status: 0 }])
    assert.strictEqual(tagOnly[0].label, 'qa', 'id/name 都缺回退 tag')
  })
  check('状态取 node_status（含 skipped/cancelled）', function () {
    const rows = lib.rowsFromNodes([
      { id: 'qa', node_status: 5 },
      { id: 'sre', node_status: 4 },
      { id: 'coding', node_status: 3 },
      { id: 'issue', node_status: 6 },
    ])
    assert.deepStrictEqual(
      rows.map(function (r) { return r.status }),
      ['skipped', 'cancelled', 'failed', 'failed_passed'],
    )
  })

  console.log('\n3. 兜底过滤（pipeline.data 未就绪）')
  check('按上一帧节点 id/tag 过滤 agent_statuses，不复活 sre', function () {
    const rows = lib.rowsFromStatuses(NODES_4, STATUSES_5)
    assert.deepStrictEqual(
      rows.map(function (r) { return r.agent }),
      ['vod', 'issue', 'coding', 'qa'],
    )
    assert.ok(!rows.some(function (r) { return r.agent === 'sre' }), '固定 5 节点不得画回来')
  })
  check('兜底行沿用 agent_statuses 的新鲜状态/序号，按节点序输出', function () {
    const stale = STATUSES_5.slice(0, 4).map(function (s, i) {
      return Object.assign({}, s, { status: i === 2 ? 'completed' : s.status, latest_seq: 90 + i })
    })
    const rows = lib.rowsFromStatuses(NODES_4, stale)
    assert.deepStrictEqual(
      rows.map(function (r) { return r.status }),
      ['completed', 'completed', 'completed', 'pending'],
    )
    assert.deepStrictEqual(
      rows.map(function (r) { return r.latest_seq }),
      [90, 91, 92, 93],
    )
  })
  check('org 场景 id≠tag：按 tag 命中 agent_statuses 行', function () {
    const nodes = [{ id: 'org_vod', tag: 'vod', name: '组织受理' }]
    const rows = lib.rowsFromStatuses(nodes, [
      { agent: 'vod', label: 'VOD', status: 'running', latest_seq: 7 },
    ])
    assert.strictEqual(rows.length, 1)
    assert.strictEqual(rows[0].agent, 'org_vod')
    assert.strictEqual(rows[0].status, 'running')
    assert.strictEqual(rows[0].latest_seq, 7)
  })
  check('无已知节点集合 → 不渲染（空数组），绝不回退固定 5 节点', function () {
    assert.deepStrictEqual(lib.rowsFromStatuses([], STATUSES_5), [])
    assert.deepStrictEqual(lib.rowsFromNodes(null), [])
    assert.deepStrictEqual(lib.rowsFromNodes([]), [])
  })

  console.log('\n4. 刷新不闪断（源码级接线）')
  check('loadDetailExtras 不再清空 pipeline.data，失败保留旧帧', function () {
    const fn = VIEW.match(/function loadDetailExtras\(tk\) \{[\s\S]*?\n\}/)
    assert.ok(fn, '未找到 loadDetailExtras')
    const body = fn[0]
    assert.ok(!/pipeline\.data\s*=\s*null/.test(body), '刷新/失败不得把 pipeline.data 置 null')
    assert.ok(/pipeline\.loading\s*=\s*true/.test(body), '应置 loading')
    assert.ok(/pipeline\.frame\s*=/.test(body), '成功帧应记录到 pipeline.frame')
    assert.ok(/pipeline\.taskId\s*=/.test(body), '帧应带 task 身份，防换需求串味')
  })
  check('旧帧按 task 归属校验（跨需求视为空）', function () {
    assert.ok(/pipeline\.taskId/.test(VIEW), 'pipeline reactive 应含 taskId')
    assert.ok(
      /String\(pipeline\.taskId\)\s*!==\s*String\(/.test(VIEW),
      'pipelineData 应按 taskId 过滤他人旧帧',
    )
  })

  console.log('\n5. 卡片接线与文案')
  check('卡片数据源改为 pipeline.nodes（共用同一 computed）', function () {
    const fn = VIEW.match(/const agentStatusCardHtml = computed\(\(\) => \{[\s\S]*?\n\}\)/)
    assert.ok(fn, '未找到 agentStatusCardHtml')
    const body = fn[0]
    assert.ok(/rowsFromNodes/.test(body), 'fresh 帧应走 rowsFromNodes')
    assert.ok(/rowsFromStatuses/.test(body), '兜底帧应走 rowsFromStatuses')
    assert.ok(!/tk\.agent_statuses\s*\)\s*$/.test(body), '不得再直接遍历 tk.agent_statuses')
    const mounts = VIEW.match(/v-html="agentStatusCardHtml"/g) || []
    assert.strictEqual(mounts.length, 2, '列表详情 + 全屏详情两挂载点共用同一 computed')
  })
  check('状态映射表 sm 补 skipped（不得落 pending）', function () {
    assert.ok(/skipped:\s*\{[\s\S]{0,120}agent_status\.skipped/.test(VIEW), 'sm.skipped 缺失')
  })
  check('TASK_DEFAULTS 与 zh/en 词条补 agent_status.skipped', function () {
    assert.ok(/'agent_status\.skipped'/.test(VIEW), 'TASK_DEFAULTS 缺 agent_status.skipped')
    for (const lang of ['zh', 'en']) {
      const d = readLocale(lang)
      assert.ok(d.agent_status, lang + ' 缺 agent_status 段')
      assert.ok(d.agent_status.skipped, lang + ' 缺 agent_status.skipped')
      assert.strictEqual(d.agent_status.skipped, lang === 'zh' ? '已跳过' : 'Skipped')
    }
  })
  check('#6539 zh/en 词条补 agent_status.failed_passed', function () {
    for (const lang of ['zh', 'en']) {
      const d = readLocale(lang)
      assert.ok(d.agent_status, lang + ' 缺 agent_status 段')
      assert.ok(d.agent_status.failed_passed, lang + ' 缺 agent_status.failed_passed')
    }
  })
  check('详情仍不渲染 PR 伪卡片', function () {
    assert.ok(/tk\.is_pr_event/.test(VIEW.match(/const agentStatusCardHtml = computed[\s\S]*?\n\}\)/)[0]))
  })

  console.log('\n#4707 全部通过 (' + passed + '/17)')
})().catch(function (e) {
  console.error(e && e.stack ? e.stack : e)
  process.exit(1)
})