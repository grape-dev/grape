const assert = require('assert')
const fs = require('fs')
const path = require('path')

const UI = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/components/UserDashboards.vue'),
  'utf8',
)

let passed = 0
function check(name, fn) {
  fn()
  passed++
  console.log('  ✓ ' + name)
}

function fnBody(source, name) {
  const i = source.indexOf('function ' + name + '(')
  assert.ok(i >= 0, '未找到函数 ' + name)
  let depth = 0
  let started = false
  for (let j = i; j < source.length; j++) {
    if (source[j] === '{') {
      depth++
      started = true
    } else if (source[j] === '}') {
      depth--
      if (started && depth === 0) return source.slice(i, j + 1)
    }
  }
  throw new Error(name + ' 括号不闭合')
}

check('table 组件保存保留 source/range/dims 且不带 metric', function () {
  const payload = new Function('return (' + fnBody(UI, 'componentPayload') + ')')()
  const out = payload({
    id: 't1', type: 'table',
    binding: { source: 'events', range: '7d', dims: { repo: 'gitcode:acme/web' }, metric: 'drop' },
    layout: { x: 0, y: 0, w: 12, h: 8 },
  }, 0)
  assert.strictEqual(out.binding.source, 'events')
  assert.strictEqual(out.binding.range, '7d')
  assert.deepStrictEqual(out.binding.dims, { repo: 'gitcode:acme/web' })
  assert.ok(!('metric' in out.binding))
})

check('非 table 组件保存保留 metric/range/dims/split_by/reduce', function () {
  const payload = new Function('return (' + fnBody(UI, 'componentPayload') + ')')()
  const out = payload({
    id: 'c1', type: 'line',
    binding: {
      metric: 'task_success_rate', range: '24h',
      dims: { repo: 'gitcode:acme/web' },
      split_by: 'engine', reduce: 'mean',
    },
    layout: { x: 0, y: 0, w: 6, h: 8 },
  }, 1)
  assert.strictEqual(out.binding.metric, 'task_success_rate')
  assert.strictEqual(out.binding.split_by, 'engine')
  assert.strictEqual(out.binding.reduce, 'mean')
  assert.ok(!('source' in out.binding))
})

check('保存默认 range=24h，table 缺 source 默认 logs', function () {
  const payload = new Function('return (' + fnBody(UI, 'componentPayload') + ')')()
  const out = payload({ id: 't2', type: 'table', binding: {}, layout: null }, 2)
  assert.strictEqual(out.binding.source, 'logs')
  assert.strictEqual(out.binding.range, '24h')
  assert.deepStrictEqual(out.layout, { x: 0, y: 8, w: 6, h: 8 })
})

check('saveDashboard 使用 componentPayload', function () {
  const body = fnBody(UI, 'saveDashboard')
  assert.ok(/editorComponents\.value\.map\(componentPayload\)/.test(body))
})

check('runGenerate 轮询异步生成任务并读取 result', function () {
  const body = fnBody(UI, 'runGenerate')
  assert.ok(/G\.API\.post\('\/obs\/dashboards\/generate'/.test(body))
  assert.ok(/job_id/.test(body))
  assert.ok(/\/obs\/dashboards\/generate\/jobs\//.test(body))
  assert.ok(/status === 'done'/.test(body))
  assert.ok(/st\.result/.test(body))
})

console.log('\n#3086 dashboards frontend 全部通过 (' + passed + '/' + passed + ')')