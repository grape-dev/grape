/* Issue #4338：浏览器基线能力检测（必须最先执行，且只能写 ES5）。
 *
 * 为什么是 ES5：Chrome<80 等低于基线的引擎要能先解析本文件，否则检测本身失效
 * （检测不到 → 后续 ?. / ??= 产物先炸成 SyntaxError，整页不可用）。
 * 语法面由 tests/api/test_issue_4338_browser_baseline.py 守卫（禁 ?. ?? ??= ||= &&=、
 * 箭头函数、let/const、模板字符串）。
 *
 * 行为：
 * - 探测产物实际依赖的语法（可选链 / 逻辑赋值）与基础 API（Promise / URLSearchParams）；
 * - 不支持 → 揭示 index.html 里的 #browserUpgrade 升级提示页，并 window.stop()
 *   中止后续解析：不再加载使用新语法的脚本，因此不产生 SyntaxError，也不会走到
 *   30s boot-watchdog 的「重试」死循环。
 */
(function () {
  var supported = true;
  try {
    // 用 new Function 编译而非直接写字面量：编译失败即「引擎不认这个语法」。
    new Function('var o = {}; return o.a?.b ?? o.c;');
    new Function('var n = 0; n ??= 1; n ||= 2; n &&= 3; return n;');
  } catch (e) {
    supported = false;
  }
  if (supported && typeof window.Promise === 'undefined') supported = false;
  if (supported && typeof window.URLSearchParams === 'undefined') supported = false;
  if (supported) return;

  window.__GRAPE_BROWSER_UNSUPPORTED__ = true;
  try {
    document.documentElement.setAttribute('data-browser-unsupported', '1');
  } catch (e) {}

  var box = document.getElementById('browserUpgrade');
  if (box) {
    box.removeAttribute('hidden');
    box.className = 'bu-on';
  }
  // 中止剩余文档解析与资源请求：避免旧引擎继续拿 ?. / ??= 产物刷 SyntaxError。
  try {
    if (typeof window.stop === 'function') window.stop();
  } catch (e) {}
})();