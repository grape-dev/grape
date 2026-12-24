(function () {
  'use strict';
  if (window.__FARO_ENABLED__ === false) { return; }
  var SDK = window.GrafanaFaroWebSdk;
  if (!SDK) { console.warn('[faro] SDK not loaded, telemetry disabled'); return; }
  var TRACING = window.GrafanaFaroWebTracing;

  var FARO_COLLECT_URL = '/faro/collect';

  var ver = (window.GRAPE_VERSION || (document.documentElement.getAttribute('data-version')) || 'dev');
  var envMeta = document.querySelector('meta[name="grape-env"]');
  var env = (envMeta && envMeta.content) || '';
  if (!env) {
    env = (location.hostname === '127.0.0.1' || location.hostname === 'localhost') ? 'local' : 'dev';
  }

  var instrumentations = undefined;
  if (TRACING && TRACING.TracingInstrumentation) {
    instrumentations = SDK.getWebInstrumentations().concat([new TRACING.TracingInstrumentation({
      instrumentationOptions: {
        propagateTraceHeaderCorsUrls: [/./],
      },
    })]);
  }

  SDK.initializeFaro({
    url: FARO_COLLECT_URL,
    app: {
      name: 'grape-web',
      version: ver,
      environment: env
    },
    instrumentations: instrumentations,
    sessionTracking: { persistent: false, samplingRate: 1 }
  });

  var _applyUser = function () {
    try {
      var u = JSON.parse(localStorage.getItem('user') || 'null');
      if (u && (u.username || u.nickname || u.id)) {
        SDK.faro.api.setUser({ id: String(u.id || u.username || ''), username: (u.username || u.nickname || '') });
      }
    } catch (e) {  }
  };
  _applyUser();
  var _lastU = null;
  setInterval(function () {
    var raw = null;
    try { raw = localStorage.getItem('user'); } catch (e) { return; }
    if (raw && raw !== _lastU) { _lastU = raw; _applyUser(); }
  }, 5000);
  window.addEventListener('storage', _applyUser);

  var _lastPath = null;
  var reportView = function () {
    var p = location.pathname + (location.search || '');
    if (p === _lastPath) return;
    _lastPath = p;
    try { SDK.faro.api.pushEvent('view', { path: p }); } catch (e) {  }
  };
  reportView();
  ['pushState', 'replaceState'].forEach(function (m) {
    var orig = history[m];
    if (typeof orig === 'function') {
      history[m] = function () { orig.apply(this, arguments); setTimeout(reportView, 0); };
    }
  });
  window.addEventListener('hashchange', reportView);

  window.__faro = SDK.faro;
})();
