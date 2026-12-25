/*
 * Issue #4372：场景详情「高级选项」分支选择框搜索（忽略大小写）。
 * Issue #5137：视图改用「名称包含」匹配（前缀匹配搜不到中间一截，用户报「搜索框没作用」）；
 *   前缀函数 filterBranchesByPrefix 保留并继续受测，新增 filterBranchesByKeyword。
 *
 * 运行：node tests/js/test_issue_4372_branch_prefix_filter.js
 *
 * 验证点：
 *   1. 纯函数 filterBranchesByPrefix：前缀命中、未命中、忽略大小写、空关键字、首尾空白、非数组/坏数据容错。
 *   1b. 纯函数 filterBranchesByKeyword：包含命中、忽略大小写、空关键字、坏数据容错。
 *   2. 接线：分支搜索收进下拉面板（点触发器才出现），行内不再常驻搜索框。
 *   3. 中英文 i18n 词条齐备。
 */
const path = require('path')
const fs = require('fs')
const os = require('os')

const root = path.resolve(__dirname, '../..')
const LIB = path.join(root, 'src/api/frontend/app/src/lib/branchFilter.js')
const VIEW = path.join(root, 'src/api/frontend/app/src/views/DashboardView.vue')
const SEL = path.join(root, 'src/api/frontend/app/src/components/AGSearchSelect.vue')

let pass = 0
let fail = 0
function ok(cond, name) {
  if (cond) {
    pass++
  } else {
    fail++
    console.error('✗ ' + name)
  }
}

;(async function main() {
  const tmpFile = path.join(os.tmpdir(), 'branchFilter-' + process.pid + '.mjs')
  fs.writeFileSync(tmpFile, fs.readFileSync(LIB, 'utf8'))
  const mod = await import('file://' + tmpFile)
  fs.unlinkSync(tmpFile)

  const list = [
    { name: 'main' },
    { name: 'feature/login', protected: true },
    { name: 'Feature/PAY' },
    { name: 'hotfix/1.0' },
  ]

  // ---- 1. 纯函数过滤 ----
  const empty = mod.filterBranchesByPrefix(list, '')
  ok(empty.length === 4, '空关键字返回全部')
  ok(mod.filterBranchesByPrefix(list, '   ').length === 4, '纯空白关键字视为空')

  const hit = mod.filterBranchesByPrefix(list, 'feat')
  ok(hit.length === 2, '前缀命中忽略大小写')
  ok(
    hit[0].name === 'feature/login' && hit[1].name === 'Feature/PAY',
    '命中保持原顺序'
  )
  ok(hit[0].protected === true, '命中保留原对象字段')

  ok(mod.filterBranchesByPrefix(list, 'MAIN').length === 1, '大写关键字命中小写分支')
  ok(mod.filterBranchesByPrefix(list, 'FeAtUrE/PaY').length === 1, '混合大小写前缀命中')

  ok(mod.filterBranchesByPrefix(list, 'nope').length === 0, '未命中返回空列表')
  ok(mod.filterBranchesByPrefix(list, 'ain').length === 0, '包含匹配不算命中（必须前缀）')
  ok(mod.filterBranchesByPrefix(list, ' feat ').length === 2, '关键字首尾空白被裁剪')

  ok(mod.filterBranchesByPrefix(null, 'main').length === 0, '非数组容错为空列表')
  ok(mod.filterBranchesByPrefix([null, { name: null }, { name: 'main' }], 'mai').length === 1, '坏数据跳过不抛错')

  ok(empty !== list, '空关键字返回副本而非原数组引用')

  // ---- 1a. 包含匹配（视图实际使用，Issue #5137）----
  ok(mod.filterBranchesByKeyword(list, '').length === 4, '包含匹配：空关键字返回全部')
  ok(mod.filterBranchesByKeyword(list, '   ').length === 4, '包含匹配：纯空白视为空')
  ok(mod.filterBranchesByKeyword(list, 'ain').length === 1, '包含匹配：中间片段命中')
  ok(
    mod.filterBranchesByKeyword(list, 'PAY').length === 1 &&
      mod.filterBranchesByKeyword(list, 'PAY')[0].name === 'Feature/PAY',
    '包含匹配忽略大小写'
  )
  ok(mod.filterBranchesByKeyword(list, 'feature/').length === 2, '包含匹配可命中多分支')
  ok(mod.filterBranchesByKeyword(list, 'nope').length === 0, '包含匹配：未命中返回空')
  ok(mod.filterBranchesByKeyword(list, ' feat ').length === 2, '包含匹配：关键字首尾空白被裁剪')
  ok(mod.filterBranchesByKeyword(null, 'main').length === 0, '包含匹配：非数组容错为空列表')
  ok(
    mod.filterBranchesByKeyword([null, { name: null }, { name: 'main' }], 'mai').length === 1,
    '包含匹配：坏数据跳过不抛错'
  )

  // ---- 1b. 选中值对账（过滤后不得提交隐藏旧值）----
  ok(mod.reconcileBranchSelection('main', hit) === 'feature/login', '选中值被过滤后回退首个可见项')
  ok(mod.reconcileBranchSelection('Feature/PAY', hit) === 'Feature/PAY', '选中值仍在结果内则保持')
  ok(mod.reconcileBranchSelection('main', []) === '', '可见列表为空时清空选中值')
  ok(mod.reconcileBranchSelection(null, hit) === 'feature/login', '无选中值回退首个可见项')
  ok(mod.reconcileBranchSelection('main', null) === '', '非数组容错为空选中值')

  // ---- 2. 视图接线：搜索框收进「点开才出现」的下拉面板（Issue #5137）----
  const vue = fs.readFileSync(VIEW, 'utf8')
  const sel = fs.readFileSync(SEL, 'utf8')

  ok(/import \{ reconcileBranchSelection \} from '\.\.\/lib\/branchFilter\.js'/.test(vue), '视图只引入对账纯函数')
  ok(
    /import AGSearchSelect from '\.\.\/components\/AGSearchSelect\.vue'/.test(vue),
    '引入可搜索下拉组件'
  )
  ok(/filterBranchesByKeyword/.test(sel), '组件内复用名称包含匹配纯函数')
  ok(/type="search"/.test(sel), '面板内搜索框使用 type=search')
  ok(/v-if="keyword"/.test(sel), '面板搜索框有清除入口')
  ok(/v-if="loading"/.test(sel) && /v-else-if="errorText"/.test(sel), '面板内加载/失败状态')
  ok(/@click="\$emit\('retry'\)"/.test(sel), '面板失败态可重试')
  ok(/v-if="!filtered\.length"/.test(sel), '无匹配空态仍可见')
  ok(/@click\.stop="toggle"/.test(sel), '点击触发器才打开面板')
  ok(/agss-searchwrap/.test(sel) && /agss-menu/.test(sel), '搜索框与选项同处一个浮层面板')

  // 关键回归：搜索框不许再常驻在行内（用户口径「一直漏在外面」）
  ok(!/class="dbv-branch-searchwrap"/.test(vue), '高级选项行内不再常驻搜索框')
  ok(!/class="dbv-nb-searchwrap"/.test(vue), '新建分支行内不再常驻搜索框')
  ok((vue.match(/<AGSearchSelect/g) || []).length === 6, '两个模式各挂工作分支+基准+关联仓库三个可搜索下拉')
  ok(/const branchOptions = computed\(/.test(vue), '分支选项 computed 存在')
  ok(
    /v-model="advWorkBranch"[\s\S]{0,220}:options="branchOptions"/.test(vue),
    '工作分支下拉绑定选项'
  )
  ok(
    /v-model="newBranchRef"[\s\S]{0,220}:options="branchOptions"/.test(vue),
    '分支基准下拉绑定选项'
  )
  ok(/function onBranchMenuOpen\(\)/.test(vue), '点开下拉时按需重拉分支列表')
  // 关联仓库下拉同款：点开才搜 + 按平台分组（Issue #5137 follow-up）
  ok(!/<select v-model="lr\.repoKey"/.test(vue), '关联仓库不再用原生 select')
  ok(
    (vue.match(/:options="linkedRepoPickerOptions"/g) || []).length === 2,
    '两处关联仓库下拉绑定平台分组选项'
  )
  ok(/const linkedRepoPickerOptions = computed\(/.test(vue), '关联仓库选项 computed 存在')
  ok(/function pickLinkedRepo\(i, value\)/.test(vue), '选择关联仓库后加载分支')
  ok(/agss-group/.test(sel) && /agss-opt-icon/.test(sel), '组件支持平台分组标题与图标')

  // Issue #5137：跨页面共享的展开态必须复位，否则「新建分支」看着常驻开启
  ok(/function resetNewBranchState\(\)/.test(vue), '有新建分支状态复位函数')
  ok(/resetNewBranchState\(\)/.test(vue), '进入场景详情/新建场景时调用复位')
  ok(/branchesLoading/.test(vue) && /branchesError/.test(vue), '分支列表加载态/失败态接线')
  ok(
    !/branches\.value = \(b && b\.branches\) \|\| \[\]\s*existingBranchSearch\.value = ''/.test(vue),
    '加载分支不复位搜索词（避免"输入后列表回来把关键字清掉"）'
  )
  ok(
    /watch\(\s*\[branches, advWorkBranch\]/.test(vue),
    '已有分支选项变化时对账选中值'
  )
  ok(
    /watch\(\s*\[branches, newBranchRef\]/.test(vue),
    '新建分支选项变化时对账选中值'
  )
  ok(/if \(next !== selected\) advWorkBranch\.value = next/.test(vue), '已有分支选中值对账接线')
  ok(/if \(next !== selected\) newBranchRef\.value = next/.test(vue), '新建分支基准对账接线')
  ok(/if \(!newBranchRef\.value\)/.test(vue), '无可选基准时阻止创建并提示')
  ok(/refs: newBranchRef\.value,/.test(vue), '创建分支提交当前可见基准值')

  // ---- 3. i18n 词条 ----
  for (const lang of ['zh', 'en']) {
    const dict = JSON.parse(
      fs.readFileSync(path.join(root, `src/api/frontend/shell/locales/${lang}/dashboard.json`), 'utf8')
    )
    ok(!!dict.branch_search_placeholder, `${lang} 有 branch_search_placeholder`)
    ok(!!dict.branch_no_match, `${lang} 有 branch_no_match`)
    ok(!!dict.branch_ref_required, `${lang} 有 branch_ref_required`)
  }

  console.log(`\n${pass} passed, ${fail} failed`)
  if (fail) process.exit(1)
})()