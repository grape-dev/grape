/*
 * Issue #6788 — PR 详情 QA 结论展示误判（未执行/超时却显示「审查通过」）
 *
 * 运行：node tests/js/test_issue_6788_qa_verdict.js
 *
 * 缺陷：renderQaHistory 直接对结果正文搜索「安全」「通过」，排队超时记录
 *   `[SELECTOR_UNCLAIMED] 排队超时安全网` 因此命中「安全」被渲染成通过；
 *   failed 状态也回落到「待处理」，与看板「失败待处置」相反。
 *
 * 验证点：
 *   1. 判定以执行状态优先：failed/cancelled/skipped/queued/running 一律无结论。
 *   2. 未成功执行的正文即使含「审查通过」「安全」也不判通过（删除「安全网」不影响）。
 *   3. 成功执行时只认明确结论：过程信息（配置检查通过）降级为无明确结论。
 *   4. 结构化 JSON conclusion 按同一规则解析。
 *   5. 多轮历史各轮独立，前轮通过不覆盖最新超时。
 *   6. Vue 接线：导入纯函数、移除旧的正文关键词匹配、状态映射补 failed 分支。
 */
'use strict'

const assert = require('node:assert')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')

const ROOT = path.resolve(__dirname, '..', '..')
const VIEW_PATH = path.join(ROOT, 'src/api/frontend/app/src/views/IssuesView.vue')
const LIB_PATH = path.join(ROOT, 'src/api/frontend/app/src/lib/qaVerdict.js')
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

// lib 是 ESM（Vue 侧 import）——复制成临时 .mjs 后动态 import，与 #2649/#4707 同款做法。
function loadLib() {
  assert.ok(fs.existsSync(LIB_PATH), '缺少纯函数模块 lib/qaVerdict.js')
  const tmp = path.join(os.tmpdir(), 'qaVerdict-' + process.pid + '.mjs')
  fs.writeFileSync(tmp, fs.readFileSync(LIB_PATH, 'utf8'))
  return import('file://' + tmp).then((m) => {
    fs.unlinkSync(tmp)
    return m
  })
}

loadLib()
  .then((lib) => {
    check('排队超时安全网 → 执行失败、无结论、不判通过', function () {
      const qa = { status: 'failed', result: '[SELECTOR_UNCLAIMED] 排队超时安全网' }
      const info = lib.qaVerdict(qa)
      assert.strictEqual(info.state, 'failed')
      assert.strictEqual(info.executed, false)
      assert.strictEqual(info.verdict, 'none')
      assert.strictEqual(lib.qaStatusLabel(info.state), 'failed')
    })

    check('删除「安全网」不改变判定', function () {
      const before = lib.qaVerdict({ status: 'failed', result: '[SELECTOR_UNCLAIMED] 排队超时安全网' })
      const after = lib.qaVerdict({ status: 'failed', result: '[SELECTOR_UNCLAIMED] 排队超时' })
      assert.strictEqual(before.verdict, after.verdict)
      assert.strictEqual(after.verdict, 'none')
    })

    check('失败正文含「审查通过」仍不判通过', function () {
      const info = lib.qaVerdict({ status: 'failed', result: '上一轮审查通过，本轮排队超时' })
      assert.strictEqual(info.verdict, 'none')
    })

    check('取消/跳过/排队/运行中均无结论', function () {
      for (const status of ['cancelled', 'skipped', 'queued', 'dispatched', 'running']) {
        const info = lib.qaVerdict({ status, result: '审查通过 无风险' })
        assert.strictEqual(info.executed, false, status + ' 不应视为已执行')
        assert.strictEqual(info.verdict, 'none', status + ' 不应判通过')
      }
    })

    check('缺失状态降级状态未知、无结论并保留原文', function () {
      const info = lib.qaVerdict({ result: '审查通过' })
      assert.strictEqual(info.state, 'unknown')
      assert.strictEqual(info.executed, false)
      assert.strictEqual(info.verdict, 'none')
    })

    check('完成 + 明确通过 → pass', function () {
      assert.strictEqual(
        lib.qaVerdict({ status: 'completed', result: '审查结论：审查通过，可以合入' }).verdict,
        'pass'
      )
    })

    check('完成 + 明确需要修改 → fail', function () {
      assert.strictEqual(
        lib.qaVerdict({ status: 'completed', result: '审查不通过，需要修改' }).verdict,
        'fail'
      )
    })

    check('完成 + 过程信息（配置检查通过）→ 无明确结论', function () {
      assert.strictEqual(
        lib.qaVerdict({ status: 'completed', result: '配置检查通过，继续其他流程' }).verdict,
        'none'
      )
    })

    check('完成 + 结构化 conclusion 按同一规则解析', function () {
      const pass = lib.qaVerdict({
        status: 'completed',
        result: JSON.stringify({ conclusion: '审查通过', actions: ['merge'] }),
      })
      assert.strictEqual(pass.verdict, 'pass')
      assert.ok(pass.structured && pass.structured.actions[0] === 'merge')
      const fail = lib.qaVerdict({
        status: 'completed',
        result: JSON.stringify({ conclusion: '建议修改后重新提交' }),
      })
      assert.strictEqual(fail.verdict, 'fail')
    })

    check('多轮历史各轮独立：前轮通过 + 最新超时', function () {
      const history = [
        { status: 'completed', result: '审查通过' },
        { status: 'failed', result: '[SELECTOR_UNCLAIMED] 排队超时安全网' },
      ]
      const verdicts = history.map((qa) => lib.qaVerdict(qa).verdict)
      assert.deepStrictEqual(verdicts, ['pass', 'none'])
    })

    check('timeout 终态归入执行失败、无结论', function () {
      const info = lib.qaVerdict({ status: 'timeout', result: '[SELECTOR_UNCLAIMED] 排队超时' })
      assert.strictEqual(info.state, 'failed')
      assert.strictEqual(info.executed, false)
      assert.strictEqual(info.verdict, 'none')
      assert.strictEqual(lib.qaStatusLabel(info.state), 'failed')
      assert.strictEqual(lib.qaConclusionLabel(info.state), 'no_conclusion')
    })

    check('非完成轮次徽标表达无结论，完成轮次不附加', function () {
      for (const status of ['failed', 'cancelled', 'skipped', 'timeout', 'bogus']) {
        assert.strictEqual(
          lib.qaConclusionLabel(lib.qaStatusState(status)),
          'no_conclusion',
          status + ' 应表达无结论'
        )
      }
      for (const status of ['completed', 'queued', 'running']) {
        assert.strictEqual(
          lib.qaConclusionLabel(lib.qaStatusState(status)),
          '',
          status + ' 不应附加无结论'
        )
      }
    })

    check('Vue 接线：使用纯函数并移除旧关键词匹配', function () {
      assert.ok(/from '\.\.\/lib\/qaVerdict\.js'/.test(VIEW), '应导入 qaVerdict')
      assert.ok(/qaVerdict\(/.test(VIEW), 'renderQaHistory 应调用 qaVerdict')
      assert.ok(/qaConclusionLabel\(/.test(VIEW), '徽标应经 qaConclusionLabel 表达无结论')
      assert.ok(!/\(\?:?审查通过\|审核通过\|通过\|无风险\|安全\)/.test(VIEW), '不应保留旧关键词正则')
      assert.ok(!/text\.match\(\/\(审查通过\|审核通过\|通过/.test(VIEW), '不应对正文直接匹配通过')
    })

    check('Vue 状态映射补 failed 分支', function () {
      assert.ok(/st === 'failed' \|\| st === 'cancelled'/.test(VIEW), '颜色映射应覆盖 failed')
      assert.ok(/st === 'failed'[\s\S]{0,80}review_status\.pr_failed/.test(VIEW), '文案应显示审查失败')
    })

    console.log('\n#6788 全部通过 (' + passed + '/14)')
  })
  .catch((e) => {
    console.error(e && e.stack ? e.stack : e)
    process.exit(1)
  })
