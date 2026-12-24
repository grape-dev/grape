(function () {
  if (typeof window === 'undefined') return;

  var PROBE_URL = '/api/ping';
  var HEARTBEAT_INTERVAL = 60 * 1000;
  var RELOAD_BASE_DELAY = 3000;
  var RELOAD_JITTER = 3000;
  var RELOAD_LOCK_KEY = 'grapeAutoReloadAt';
  var AUTO_RELOAD_FLAG = 'grapeAutoReload';

  var _toastEl = null;
  var _toastTimer = null;
  function _toast(msg) {
    try {
      if (!_toastEl) {
        _toastEl = document.createElement('div');
        _toastEl.style.cssText =
          'position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:99999;' +
          'background:rgba(30,30,32,.92);color:#fff;padding:10px 18px;border-radius:10px;' +
          'font-size:13px;box-shadow:0 6px 24px rgba(0,0,0,.25);display:flex;align-items:center;gap:10px;' +
          'max-width:80vw';
        document.body.appendChild(_toastEl);
      }
      var btnTxt = (window.I18N && I18N.t('common.refresh')) || '刷新';
      _toastEl.innerHTML = '<span style="flex:1">' + msg + '</span>' +
        '<button style="border:1px solid #fff6;background:transparent;color:#fff;border-radius:6px;' +
        'padding:3px 10px;font-size:12px;cursor:pointer;flex-shrink:0">' + btnTxt + '</button>';
      _toastEl.style.display = 'flex';
      var btn = _toastEl.querySelector('button');
      btn.onclick = function () { window.location.reload(); };
      if (_toastTimer) clearTimeout(_toastTimer);
      _toastTimer = setTimeout(function () { if (_toastEl) _toastEl.style.display = 'none'; }, 12000);
    } catch (e) {  }
  }

  function _isTyping() {
    var el = document.activeElement;
    if (!el) return false;
    var tag = el.tagName || '';
    return tag === 'INPUT' || tag === 'TEXTAREA' || el.isContentEditable === true;
  }
  function _isCriticalPage() {
    return !!document.querySelector('[data-critical]');
  }

  function _autoReloadEnabled() {
    try {
      if (document.documentElement && document.documentElement.getAttribute('data-auto-reload') === '1') return true;
      return localStorage.getItem(AUTO_RELOAD_FLAG) === '1';
    } catch (e) { return false; }
  }

  function _reloadLocked() {
    try {
      var last = parseInt(sessionStorage.getItem(RELOAD_LOCK_KEY) || '0', 10);
      if (last && Date.now() - last < 5000) return true;
    } catch (e) {  }
    return false;
  }
  function _lockReload() {
    try { sessionStorage.setItem(RELOAD_LOCK_KEY, String(Date.now())); } catch (e) {  }
  }

  var _recoveryScheduled = false;
  function _scheduleRecovery() {
    if (_recoveryScheduled) return;
    _recoveryScheduled = true;

    fetch(PROBE_URL, {method: 'GET', cache: 'no-store'})
      .then(function (r) {
        if (r && r.ok) { _recoveryScheduled = false; return; }
        return _afterFailedProbe();
      })
      .catch(function () { return _afterFailedProbe(); });
  }

  function _afterFailedProbe() {
    var msg = (window.I18N && I18N.t('common.network_error')) || '连接已断开，点击刷新';
    _toast(msg);
    _recoveryScheduled = false;

    if (_autoReloadEnabled() && !_isTyping() && !_isCriticalPage() && !_reloadLocked()) {
      _lockReload();
      var delay = RELOAD_BASE_DELAY + Math.round(Math.random() * RELOAD_JITTER);
      setTimeout(function () {
        try { if (window._flushLatency) window._flushLatency(); } catch (e) {  }
        window.location.reload();
      }, delay);
    }
  }

  var _hbTimer = null;
  function _startHeartbeat() {
    if (_hbTimer) clearInterval(_hbTimer);
    _hbTimer = setInterval(function () {
      if (document.visibilityState === 'hidden') return;
      try {
        fetch(PROBE_URL, {method: 'GET', cache: 'no-store'}).catch(function () {  });
      } catch (e) {  }
    }, HEARTBEAT_INTERVAL);
  }

  window.addEventListener('unhandledrejection', function (ev) {
    try {
      var reason = ev && ev.reason;
      if (reason && reason.name === 'TypeError' && /Failed to fetch/i.test(String(reason.message || ''))) {
        ev.preventDefault();
        _scheduleRecovery();
      }
    } catch (e) {  }
  });

  function _init() { _startHeartbeat(); }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', _init);
  } else {
    _init();
  }
})();