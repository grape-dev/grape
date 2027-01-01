/*
 * Issue #7794 — payload guard feedback surfaces.
 *
 * Locks the contract between backend fields, locale packs, and AutopilotView:
 * findings_detail trigger, payload_kinds, persistent form error block, detail
 * recovery hint and list categories.
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const os = require('os');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/AutopilotView.vue'),
  'utf8',
);
const LIB = path.join(ROOT, 'src/api/frontend/app/src/lib/payloadFeedback.js');
const LIB_SRC = fs.readFileSync(LIB, 'utf8');
const LOCALES = path.join(ROOT, 'src/api/frontend/shell/locales');
const PACKS = {
  zh: JSON.parse(fs.readFileSync(path.join(LOCALES, 'zh', 'autopilot.json'), 'utf8')),
  en: JSON.parse(fs.readFileSync(path.join(LOCALES, 'en', 'autopilot.json'), 'utf8')),
};
const KINDS = [
  'sensitive_path_exfil',
  'echo_intent',
  'inline_credential',
  'presigned_url',
  'remote_fetch_exec',
  'public_ssh_no_hostkey',
  'pack_and_upload',
  'private_key',
  'deep_url_encoding',
];

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

async function loadPayloadFeedback() {
  const source = fs.readFileSync(LIB, 'utf8');
  const tmpFile = path.join(os.tmpdir(), 'payloadFeedback-' + process.pid + '.mjs');
  fs.writeFileSync(tmpFile, source);
  const mod = await import('file://' + tmpFile);
  fs.unlinkSync(tmpFile);
  return mod;
}

function makeTr(messages) {
  return function tr(key, fallback) {
    if (Object.prototype.hasOwnProperty.call(messages, key)) return messages[key];
    if (fallback && Object.prototype.hasOwnProperty.call(messages, fallback)) {
      return messages[fallback];
    }
    return fallback ? (messages[fallback] || '') : '';
  };
}

;(async function main() {
  check('9 类 kind 的 zh/en 说明与改法齐全且有文案', function () {
    for (const kind of KINDS) {
      for (const loc of ['zh', 'en']) {
        const entry = PACKS[loc].payload_guard.kinds[kind];
        assert.ok(entry && typeof entry.title === 'string' && entry.title.trim(), `${loc}.${kind}.title 缺失`);
        assert.ok(entry && typeof entry.fix === 'string' && entry.fix.trim(), `${loc}.${kind}.fix 缺失`);
      }
    }
  });

  check('en 语言包 payload_guard 无中文残留', function () {
    const text = JSON.stringify(PACKS.en.payload_guard);
    assert.ok(!/[\u4e00-\u9fff]/.test(text), 'en.payload_guard 含中文');
  });

  check('表单错误块读取 findings_detail/findings 并常驻渲染', function () {
    assert.ok(VIEW.indexOf('findings_detail') >= 0 || LIB_SRC.indexOf('findings_detail') >= 0,
      '应读取 findings_detail');
    assert.ok(LIB_SRC.indexOf("det.reason_code === 'payload_rejected'") >= 0,
      '应识别 payload_rejected');
    assert.ok(LIB_SRC.indexOf('Array.isArray(det.findings)') >= 0,
      '应兼容 findings 判断');
    assert.ok(VIEW.indexOf('v-if="formPayloadError"') >= 0, '应常驻错误块');
    assert.ok(VIEW.indexOf('role="alert"') >= 0, '错误块应可被无障碍识别');
    assert.ok(VIEW.indexOf('payload_guard.form_toast') >= 0, 'toast 应同步载荷拦截结果');
    assert.ok(VIEW.indexOf('payload_guard.form_fix_label') >= 0, '应展示改法');
    assert.ok(VIEW.indexOf('payload_guard.form_trigger_label') >= 0, '应展示触发位置');
    assert.ok(VIEW.indexOf('payload_guard.form_trigger_range') >= 0, '应展示字符区间');
  });

  check('保存被拦截时弹窗保持打开并保留输入', function () {
    const i = VIEW.indexOf('const pe = payloadErrorFrom(e)');
    assert.ok(i > 0, 'catch 应识别载荷拦截错误');
    const block = VIEW.slice(i, i + 420);
    assert.ok(block.indexOf('formPayloadError.value = pe') >= 0, '应写入常驻错误状态');
    assert.ok(block.indexOf('dlg.open = false') < 0, '拦截后不得关闭弹窗');
    assert.ok(VIEW.indexOf("app().showToast(tt('payload_guard.form_toast'") >= 0, 'toast 应同步');
  });

  check('未知 kind / 缺省 findings 回退通用文案', function () {
    assert.ok(LIB_SRC.indexOf('payload_guard.generic_title') >= 0, '应回退通用标题');
    assert.ok(LIB_SRC.indexOf('payload_guard.generic_fix') >= 0, '应回退通用改法');
    assert.ok(LIB_SRC.indexOf("payload_guard.kinds.' + safeKind") >= 0, '应按 kind 查语言包');
  });

  check('详情与列表使用 payload_kinds 展示类别与改法', function () {
    assert.ok(VIEW.indexOf('detail.payload_kinds') >= 0 || VIEW.indexOf('d.payload_kinds') >= 0,
      '详情应读取 payload_kinds');
    assert.ok(VIEW.indexOf('payloadKindsLabels(t.payload_kinds)') >= 0, '列表应展示类别');
    assert.ok(VIEW.indexOf('detailPayloadItems') >= 0, '详情应展示命中类别');
    assert.ok(VIEW.indexOf('detailPayloadBlocked') >= 0, '详情应识别载荷拦截状态');
    assert.ok(VIEW.indexOf('payload_guard.detail_recover_hint') >= 0, '详情应展示恢复派发说明');
  });

  check('视图引用的 payload_guard 字面量词条在双包中存在', function () {
    const keys = new Set();
    for (const m of VIEW.matchAll(/tt\('(payload_guard\.[a-z0-9_]+)'/g)) keys.add(m[1]);
    assert.ok(keys.size > 0, '应引用 payload_guard 词条');
    for (const fullKey of keys) {
      const parts = fullKey.split('.');
      for (const loc of ['zh', 'en']) {
        let cur = PACKS[loc];
        for (const part of parts) cur = cur && cur[part];
        assert.ok(typeof cur === 'string' && cur.trim(), `${loc} 缺少 ${fullKey}`);
      }
    }
  });

  const mod = await loadPayloadFeedback();
  const tr = makeTr({
    'payload_guard.kinds.sensitive_path_exfil.title': '读取或引用敏感路径',
    'payload_guard.kinds.sensitive_path_exfil.fix': '移除敏感路径',
    'payload_guard.generic_title': '指令命中安全载荷审查',
    'payload_guard.generic_fix': '移除敏感内容后重存',
  });

  check('旧响应缺少 findings_detail 时由 findings 回退构建', function () {
    const error = {
      detail: {
        reason_code: 'payload_rejected',
        findings: ['sensitive_path_exfil'],
      },
    };
    const result = mod.payloadErrorFrom(error, tr);
    assert.ok(result && result.items.length === 1);
    assert.strictEqual(result.items[0].title, '读取或引用敏感路径');
    assert.strictEqual(result.items[0].fix, '移除敏感路径');
    assert.strictEqual(result.items[0].trigger, null);
    assert.ok(result.summary.indexOf('读取或引用敏感路径') >= 0);
  });

  check('未知 kind 与缺省 findings 回退通用文案', function () {
    const unknown = mod.payloadErrorFrom({
      detail: {
        reason_code: 'payload_rejected',
        findings_detail: [{ kind: 'unknown_kind', trigger: null }],
      },
    }, tr);
    assert.strictEqual(unknown.items[0].title, '指令命中安全载荷审查');
    assert.strictEqual(unknown.items[0].fix, '移除敏感内容后重存');
    const empty = mod.payloadErrorFrom({ detail: { reason_code: 'payload_rejected' } }, tr);
    assert.strictEqual(empty.items[0].title, '指令命中安全载荷审查');
    assert.strictEqual(empty.items[0].fix, '移除敏感内容后重存');
    assert.strictEqual(mod.payloadErrorFrom({ detail: { reason_code: 'cron_invalid' } }, tr), null);
  });

  check('详情缺省 payload_kinds 回退通用条目', function () {
    const items = mod.buildDetailPayloadItems([], tr);
    assert.strictEqual(items.length, 1);
    assert.strictEqual(items[0].title, '指令命中安全载荷审查');
    const known = mod.buildDetailPayloadItems(['sensitive_path_exfil'], tr);
    assert.strictEqual(known[0].title, '读取或引用敏感路径');
  });

  check('表单字符区间按 1-based 闭区间展示触发词位置', function () {
    const item = mod.buildPayloadItem('sensitive_path_exfil', tr, {
      word: '.env',
      start: 4,
      end: 8,
    });
    assert.deepStrictEqual(item.range, { start: 5, end: 8 });
    const noRange = mod.buildPayloadItem('sensitive_path_exfil', tr, { word: '.env' });
    assert.strictEqual(noRange.range, null);
  });

  console.log(`\ntest_issue_7794_payload_guard_feedback.js: ${passed} checks passed`);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
