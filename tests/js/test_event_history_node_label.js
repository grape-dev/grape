const assert = require('assert')
const fs = require('fs')
const path = require('path')
const { pathToFileURL } = require('url')

const ROOT = path.resolve(__dirname, '../..')
const VIEWS = path.join(ROOT, 'src/api/frontend/app/src/views')
const ROLES_JS = path.join(ROOT, 'src/api/frontend/app/src/lib/roles.js')
const ISSUES = fs.readFileSync(path.join(VIEWS, 'IssuesView.vue'), 'utf8')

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

async function main() {
  const { toRole } = await import(pathToFileURL(ROLES_JS).href)

  check('节点条与事件历史共用同一套显示名解析', function () {
    assert.match(ISSUES, /esc\(nodeDisplayName\(n\)\)/, '节点条未使用 nodeDisplayName')
    assert.match(ISSUES, /: eventNodeLabel\(e, nodes\)/, '事件历史列未使用 eventNodeLabel')
    assert.ok(
      !/e\.agent_type \|\| e\.event_type/.test(ISSUES),
      '事件历史仍直接回退原始 agent_type'
    )
  })

  const helpers = new Function(
    'toRole',
    fnBody(ISSUES, 'nodeDisplayName') +
      '\n' +
      fnBody(ISSUES, 'eventNodeLabel') +
      '\nreturn { nodeDisplayName, eventNodeLabel }'
  )(toRole)

  check('节点自定义显示名优先，其次角色名首字母大写', function () {
    assert.strictEqual(
      helpers.nodeDisplayName({ id: 'vod', tag: 'vod', display_name: '剪辑师' }),
      '剪辑师'
    )
    assert.strictEqual(helpers.nodeDisplayName({ id: 'vod', tag: 'vod' }), 'Aligner')
    assert.strictEqual(helpers.nodeDisplayName({ id: 'qa' }), 'Validator')
  })

  check('事件历史节点标签按 agent_type 命中节点的显示名', function () {
    const nodes = [
      { id: 'vod', tag: 'vod' },
      { id: 'qa', tag: 'qa', display_name: '质检节点' },
    ]
    assert.strictEqual(helpers.eventNodeLabel({ agent_type: 'vod' }, nodes), 'Aligner')
    assert.strictEqual(helpers.eventNodeLabel({ agent_type: 'qa' }, nodes), '质检节点')
    assert.strictEqual(helpers.eventNodeLabel({ agent_type: 'sre' }, nodes), 'Releaser')
    assert.strictEqual(helpers.eventNodeLabel({ agent_type: '' }, nodes), '')
    assert.strictEqual(
      helpers.eventNodeLabel({ agent_type: '', event_type: 'takeover' }, nodes),
      'takeover'
    )
  })

  console.log('\n事件历史节点显示名全部通过 (' + passed + '/' + passed + ')')
}

main().catch((err) => {
  console.error(err)
  process.exit(1)
})