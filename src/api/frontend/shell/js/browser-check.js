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
  try {
    if (typeof window.stop === 'function') window.stop();
  } catch (e) {}
})();