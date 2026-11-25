/* Issue #4338：浏览器基线能力检测（必须最先执行，且只能写 ES5）。
 *
 * 为什么是 ES5：Chrome<80 等低于基线的引擎要能先解析本文件，否则检测本身失效
 * （检测不到 → 后续产物先炸成 SyntaxError，整页不可用）。
 * 语法面由 tests/api/test_issue_4338_browser_baseline.py 守卫（禁 ?. ?? ??= ||= &&=、
 * 箭头函数、let/const、模板字符串）。
 *
 * 探测集 = 产物实际所需能力，而不是构建源码里出现过的语法：
 * - 构建链已把 shell js/vendor 与 Vue 产物统一转译到 es2019（browser-baseline.json），
 *   因此不再需要 ES2020/ES2021 的可选链与逻辑赋值——用它们探测会把基线内的
 *   Chrome/Edge 80-84、Safari 13.1-13.3 误判成「不支持」而整站拦截。
 * - ES2019 代表语法（可选 catch 绑定）+ 基线 API（Promise / URLSearchParams）足以
 *   区分低于基线的 UA（如现场 Chrome 57）。
 * - `Array.prototype.at` / `String.prototype.at`（ES2022 运行期 API，转译不会降级）
 *   由本文件补齐，否则 marked 等 vendor 在 Chrome<92 / Safari<15.4 会抛 TypeError。
 *
 * 行为：
 * - 不支持 → 揭示 index.html 里的 #browserUpgrade 升级提示页，并 window.stop()
 *   中止后续解析：不再加载不兼容脚本，因此不产生 SyntaxError，也不会走到
 *   30s boot-watchdog 的「重试」死循环。
 */
(function () {
  function defineAt(proto) {
    if (!proto || proto.at) return;
    try {
      Object.defineProperty(proto, 'at', {
        value: function at(index) {
          var len = this.length >>> 0;
          var i = Math.trunc(index) || 0;
          if (i < 0) i += len;
          if (i < 0 || i >= len) return undefined;
          return this[i];
        },
        writable: true,
        configurable: true,
      });
    } catch (e) {}
  }
  defineAt(typeof Array !== 'undefined' && Array.prototype);
  defineAt(typeof String !== 'undefined' && String.prototype);

  var supported = true;
  try {
    // 用 new Function 编译而非直接写字面量：编译失败即「引擎不认这个语法」。
    // 可选 catch 绑定 = ES2019（低于基线的 Chrome 57 / 早期 60 系不认）。
    new Function('try { throw 1; } catch { return true; }');
  } catch (e) {
    supported = false;
  }
  if (supported && typeof window.Promise === 'undefined') supported = false;
  if (supported && typeof window.URLSearchParams === 'undefined') supported = false;
  if (supported && typeof Array.prototype.flat !== 'function') supported = false;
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