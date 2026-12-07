/*
 * Issue #5518 — 插件市场·「创建」无代码生成向导（源码级断言）
 *
 * Seam（用户可见行为 → 契约实查口径）：
 *   1. 「上传」旁新增「创建」入口（非 official scope）→ 三步向导弹窗
 *   2. 第一步三源：OpenAPI 文档地址 / MCP 地址 / 现有 Skill → POST /api/plugin-market/convert
 *      （{source_type, source, overrides}；后端纯预览，不回落库）
 *   3. 第二步预览可编辑：name / display_name / category / description + 命令勾选，
 *      改完「重新生成」再 POST 同一端点（overrides 生效）
 *   4. 第三步上架复用既有链：validate-package 门禁先行 → POST /api/plugins/upload
 *      （文件由 preview.package.base64 还原成 zip File）
 *   5. 生成期结构化错误（check/code/path/reason/hint）复用 pm__l0err 面板，不合并成一句
 *   6. i18n：plugins.wizard.* 在 shell/locales/{zh,en}/plugins.json 双语对齐
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const FE = path.resolve(__dirname, '../../src/api/frontend');
const read = (p) => fs.readFileSync(path.join(FE, p), 'utf8');
const VUE = read('app/src/views/PluginMarketView.vue');

function readJson(p) {
  return JSON.parse(fs.readFileSync(path.join(FE, p), 'utf8'));
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

const tpl = VUE.slice(0, VUE.indexOf('<script'));
const script = VUE.slice(VUE.indexOf('<script'));

// 弹窗模板片段：从向导弹窗标记切到</AGModal>
// 脚本「创建向导」区段（到 onMounted 为止）
function wizardZone() {
  const i = script.indexOf('// ── 创建向导');
  assert.ok(i >= 0, '脚本应有创建向导区段');
  const j = script.indexOf('onMounted(function () {', i);
  assert.ok(j > i, '向导区段应在 onMounted 前结束');
  return script.slice(i, j);
}

function wizardTpl() {
  const i = tpl.indexOf('<!-- ═══ 创建插件向导');
  assert.ok(i >= 0, '模板应有「创建插件向导」弹窗');
  const j = tpl.indexOf('</AGModal>', i);
  assert.ok(j > i, '向导弹窗应有闭合');
  return tpl.slice(i, j);
}

check('工具栏「上传」旁有「创建」入口（非 official scope）', function () {
  const i = tpl.indexOf('pm__upload-btn');
  assert.ok(i >= 0, '模板应有上传按钮');
  const j = tpl.indexOf('</button>', i);
  const after = tpl.slice(j, j + 600);
  assert.ok(/create_plugin|openWizard/.test(after), '「上传」按钮后应紧跟创建入口（同一工具条行）');
  assert.ok(/v-if="tab !== 'official'"/.test(after), '创建入口应与上传同显隐条件');
});

check('三步向导：来源 → 预览编辑 → 校验上架', function () {
  const w = wizardTpl();
  assert.ok(/wizardStep === 1/.test(w), '第一步：选择来源');
  assert.ok(/wizardStep === 2/.test(w), '第二步：预览编辑');
  assert.ok(/wizardStep === 3/.test(w), '第三步：校验上架');
  assert.ok(/showWizard/.test(w), '向导由 showWizard 控制');
});

check('第一步三源齐备（OpenAPI URL / MCP 地址 / 现有 Skill）', function () {
  const w = wizardTpl();
  const zone = wizardZone();
  assert.ok(/value: 'openapi_url'/.test(zone), '应有 OpenAPI 文档地址源');
  assert.ok(/value: 'mcp_url'/.test(zone), '应有 MCP 地址源');
  assert.ok(/value: 'skill_id'/.test(zone), '应有现有 Skill 源');
  assert.ok(/wizardSourceOpts/.test(w) && /wizardSource/.test(w), '应有源类型下拉 + 源输入框');
});

check('生成预览调用 POST /plugin-market/convert（source_type + source + overrides）', function () {
  const zone = wizardZone();
  assert.ok(/function generatePreview/.test(zone), '应有 generatePreview');
  assert.ok(/API\.post\('\/plugin-market\/convert'/.test(zone), '应 POST /plugin-market/convert');
  assert.ok(/source_type:/.test(zone) && /source:/.test(zone), '应传 source_type + source');
  assert.ok(/overrides:/.test(zone), '应传 overrides（预览编辑项）');
});

check('第二步预览可编辑：名称/显示名/分类/描述 + 命令勾选', function () {
  const w = wizardTpl();
  assert.ok(/wizardForm\.name/.test(w), '应可编辑插件名');
  assert.ok(/wizardForm\.displayName/.test(w), '应可编辑显示名');
  assert.ok(/wizardForm\.category/.test(w), '应可编辑市场分类');
  assert.ok(/wizardForm\.description/.test(w), '应可编辑描述');
  assert.ok(/wizardSelectedCommands/.test(w), '命令面应可勾选');
  assert.ok(/wizardPreview\.commands/.test(w), '命令清单来自生成预览');
});

check('提交复用既有上架链：validate-package 门禁 → /plugins/upload', function () {
  const zone = wizardZone();
  assert.ok(/function submitWizard/.test(zone), '应有 submitWizard');
  assert.ok(/API\.upload\('\/plugin-market\/validate-package'/.test(zone), '门禁先行');
  assert.ok(/API\.upload\('\/plugins\/upload'/.test(zone), '上传走既有端点');
  assert.ok(/category_id/.test(zone), '上传需带 category_id');
  const gate = zone.indexOf("validate-package");
  const up = zone.indexOf("API.upload('/plugins/upload'");
  assert.ok(gate >= 0 && up > gate, '门禁必须先于上传调用');
});

check('zip 由 preview.package.base64 还原为可上传文件', function () {
  const zone = wizardZone();
  assert.ok(/window\.atob|atob/.test(zone), '应解码 base64');
  assert.ok(/new Blob\(/.test(zone) || /new File\(/.test(zone), '应构造 Blob/File');
  assert.ok(/application\/zip/.test(zone), '类型应为 zip');
  assert.ok(/\.zip/.test(zone), '文件名应为 zip（append 时传）');
});

check('生成期错误复用 pm__l0err 面板（check/code/path/reason/hint）', function () {
  const w = wizardTpl();
  assert.ok(/pm__l0err/.test(w), '错误面板类名复用');
  assert.ok(/wizardErrors/.test(w), '错误清单状态');
  assert.ok(/err\.check/.test(w) && /err\.code/.test(w) && /err\.path/.test(w), '逐条展示 check/code/path');
  assert.ok(/err\.reason/.test(w) && /err\.hint/.test(w), '逐条展示 reason/hint');
});

check('生成告警与静态自检结果可见（不静默吞掉）', function () {
  const w = wizardTpl();
  assert.ok(/wizardWarnings/.test(w), '告警清单可见');
  assert.ok(/wizardPreview\.l0/.test(w) || /wizardL0/.test(w), '预览自检结果可见');
});

check('插件市场分类下拉复用 categoryOpts（与上传同一口径）', function () {
  const w = wizardTpl();
  assert.ok(/categoryOpts/.test(w), '第三步分类下拉复用 categoryOpts');
});

check('浏览器基线：向导代码不含可选链/空值合并', function () {
  const zone = wizardZone();
  assert.ok(!/\?\./.test(zone), '不得使用 ?.（旧基线浏览器不支持）');
  assert.ok(!/\?\?/.test(zone), '不得使用 ??（旧基线浏览器不支持）');
});

check('既有无代码上传链保持可读（不破坏 openUpload）', function () {
  assert.ok(/function openUpload\(/.test(script), 'openUpload 仍在');
  assert.ok(/API\.upload\('\/plugins\/upload'/.test(script), '既有上传仍走同一端点');
});

check('i18n：plugins.wizard.* 在 zh/en 双语对齐且非空', function () {
  const zh = readJson('shell/locales/zh/plugins.json');
  const en = readJson('shell/locales/en/plugins.json');
  assert.ok(zh.wizard && en.wizard, '两个语言包都应有 wizard 命名空间');
  const zhKeys = Object.keys(zh.wizard);
  const enKeys = Object.keys(en.wizard);
  assert.ok(zhKeys.length >= 15, '中文 wizard 键应成组（≥15），实际 ' + zhKeys.length);
  assert.deepStrictEqual(zhKeys.sort(), enKeys.sort(), '中英文 key 集合必须一致');
  zhKeys.forEach((k) => {
    assert.ok(String(zh.wizard[k]).trim().length > 0, k + ' 中文文案不得为空');
    assert.ok(String(en.wizard[k]).trim().length > 0, k + ' 英文文案不得为空');
  });
  ['title', 'step_source', 'step_preview', 'step_publish',
   'generate', 'regenerate', 'submit'].forEach((k) => {
    assert.ok(zh.wizard[k], '缺关键键 wizard.' + k);
  });
  // 视图内所有 tp('wizard.*') 引用的键都必须在语言包里（防漏键回退成 key 字面）
  const used = new Set();
  const re = /tp\('wizard\.([a-z_]+)'/g;
  let m;
  while ((m = re.exec(VUE)) !== null) used.add(m[1]);
  while ((m = re.exec(VUE)) !== null) used.add(m[1]);
  // 动态拼键（wizard.source_hint_<type> / wizard.placeholder_<type>）按三源展开核键
  ['openapi', 'mcp', 'skill'].forEach((t) => {
    used.delete('source_hint_');
    used.delete('placeholder_');
    used.add('source_hint_' + t);
    used.add('placeholder_' + t);
  });
  const missing = [...used].filter((k) => !zh.wizard[k]);
  assert.deepStrictEqual(missing, [], '缺少 i18n 键: ' + missing.join(','));
  // 中文包与视图兜底文案（KEY_DEFAULTS）保持一致，避免双语漂移
  used.forEach((k) => {
    const fallback = new RegExp("'wizard\\." + k + "':").test(script);
    assert.ok(fallback, 'KEY_DEFAULTS 缺 wizard.' + k);
  });
});

console.log('\n' + passed + ' checks passed (Issue #5518 插件市场创建向导)');