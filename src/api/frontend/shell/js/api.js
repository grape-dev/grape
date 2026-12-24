var _AGENT_TYPES = {};

function fmtLocalTime(utcStr) {
  if (!utcStr) return '';
  let s = String(utcStr).replace('T', ' ').replace('Z', '');
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ ](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?([+-]\d{2}:\d{2})?/);
  if (!m) return utcStr;
  let ms = Date.UTC(+m[1], +m[2]-1, +m[3], +m[4], +m[5], +m[6]);
  if (m[7]) {
    const sign = m[7][0] === '-' ? 1 : -1;
    const oh = parseInt(m[7].slice(1, 3), 10);
    const om = parseInt(m[7].slice(4, 6), 10);
    ms += sign * (oh * 3600 + om * 60) * 1000;
  }
  const d = new Date(ms);
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function fmtTimestamp8(v) {
  if (v === null || v === undefined || v === '') return '';
  if (typeof v === 'number' || (/^-?\d+$/.test(String(v).trim()) && String(v).trim() !== '')) {
    const n = Number(v);
    if (!isFinite(n) || n <= 0) return '';
    const ms = n < 1e11 ? n * 1000 : n;
    return _format8FromMs(ms);
  }
  const s = String(v).replace('T', ' ').replace('Z', '').trim();
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ ](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?([+-]\d{2}:\d{2})?/);
  if (!m) return String(v);
  let ms = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]);
  if (m[7]) {
    const sign = m[7][0] === '-' ? 1 : -1;
    const oh = parseInt(m[7].slice(1, 3), 10);
    const om = parseInt(m[7].slice(4, 6), 10);
    ms += sign * (oh * 3600 + om * 60) * 1000;
  }
  return _format8FromMs(ms);
}

function _format8FromMs(ms) {
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai', hour12: false,
      year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit',
    }).formatToParts(new Date(ms));
    const get = t => (parts.find(p => p.type === t) || {}).value || '';
    const day = `${get('year')}-${get('month')}-${get('day')}`;
    const hm = `${get('hour')}:${get('minute')}:${get('second')}`;
    if (day.includes('undefined') || hm.includes('undefined')) throw new Error('intl parts missing');
    return `${day} ${hm === '24:00:00' ? '00:00:00' : hm}`;
  } catch (e) {
    const d = new Date(ms + 8 * 3600 * 1000);
    const pad = n => String(n).padStart(2, '0');
    return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
  }
}

let _markedReady = false;
try {
  if (window.marked && typeof marked.parse === 'function') {
    marked.setOptions({breaks: true, gfm: true});
    _markedReady = true;
  }
} catch (e) { _markedReady = false; }

const BARE_URL_CJK_BOUNDARY = /(^|[^A-Za-z0-9:/@.\-_~#?&=%+])(https?:\/\/[A-Za-z0-9\-._~:/?#\[\]@!$&'*+,;=%]+)(?=[\u2E80-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF\u3000-\u303F\u00B7\u2010-\u2027\u2030-\u205E\uFE10-\uFE1F\uFE30-\uFE6F]|[\uD840-\uD87F][\uDC00-\uDFFF])/g;

function separateBareUrlDescription(text) {
  if (!text) return '';
  return String(text).replace(BARE_URL_CJK_BOUNDARY, '$1$2 ');
}

function renderMarkdown(text) {
  if (!text) return '';
  const safe = separateBareUrlDescription(text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
  try {
    return _markedReady ? marked.parse(safe) : safe;
  } catch (e) {
    return safe;
  }
}

const API = (() => {
  const BASE = '/api';
  let _refreshPromise = null;
  let _sessionExpiredNotified = false;
  function _notifySessionExpired() {
    if (_sessionExpiredNotified) return;
    _sessionExpiredNotified = true;
    try {
      if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
        window.dispatchEvent(new CustomEvent('grape:session-expired'));
      }
    } catch (e) {}
  }
  function _notifySessionRestored() {
    try {
      if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
        window.dispatchEvent(new CustomEvent('grape:session-restored'));
      }
    } catch (e) {}
  }

  var _REAUTH_MARK_KEY = 'grape_reauth_redirect';
  var _REAUTH_MARK_TTL_MS = 60 * 1000;
  var _REAUTH_PROVIDER_PATHS = {gitcode: '/auth/login/gitcode', github: '/auth/login/github'};
  var _REAUTH_NOTICE_ID = 'oauthReauthNotice';
  var _REAUTH_PROVIDER_LABELS = {gitcode: 'GitCode', github: 'GitHub'};

  function _reauthProviderLabel(provider) {
    return (typeof window.platformLabel === 'function' && window.platformLabel(provider))
      || _REAUTH_PROVIDER_LABELS[provider] || provider;
  }

  function _normalizeReauthProvider(provider) {
    var p = String(provider || '').trim().toLowerCase();
    if (!p) return 'gitcode';
    return _REAUTH_PROVIDER_PATHS[p] ? p : '';
  }

  function _readReauthMarks() {
    try {
      var m = JSON.parse(sessionStorage.getItem(_REAUTH_MARK_KEY) || 'null');
      return (m && typeof m === 'object') ? m : {};
    } catch (e) { return {}; }
  }

  function _setReauthMark(provider) {
    try {
      var m = _readReauthMarks();
      m[provider] = Date.now();
      sessionStorage.setItem(_REAUTH_MARK_KEY, JSON.stringify(m));
    } catch (e) {  }
  }

  function _clearReauthMark(provider) {
    try {
      if (!provider) { sessionStorage.removeItem(_REAUTH_MARK_KEY); return; }
      var m = _readReauthMarks();
      delete m[provider];
      if (Object.keys(m).length) sessionStorage.setItem(_REAUTH_MARK_KEY, JSON.stringify(m));
      else sessionStorage.removeItem(_REAUTH_MARK_KEY);
    } catch (e) {}
  }

  function _recentlyRedirected(provider) {
    var ts = Number(_readReauthMarks()[provider] || 0);
    return !!ts && (Date.now() - ts) < _REAUTH_MARK_TTL_MS;
  }

  function _consumeBindSuccessMark() {
    try {
      var p = new URLSearchParams(window.location.search || '').get('bind_success');
      if (p) _clearReauthMark(String(p).trim().toLowerCase());
    } catch (e) {}
  }
  _consumeBindSuccessMark();

  function _reauthNoticeText(key, provider, fallback) {
    try {
      if (typeof I18N !== 'undefined' && I18N.t) {
        return I18N.t('app.error.' + key, {label: _reauthProviderLabel(provider)}, fallback);
      }
    } catch (e) {}
    return fallback;
  }

  function _showReauthNotice(provider, textKey, fallbackText) {
    var msg = textKey
      ? _reauthNoticeText(textKey, provider, fallbackText)
      : _reauthNoticeText('reauth_expired', provider,
          _reauthProviderLabel(provider) + ' 授权已过期，请到 账号设置 → 第三方绑定 重新授权');
    var shown = false;
    try {
      var old = document.getElementById(_REAUTH_NOTICE_ID);
      if (old && old.parentNode) old.parentNode.removeChild(old);
      var bar = document.createElement('div');
      bar.id = _REAUTH_NOTICE_ID;
      bar.setAttribute('role', 'alert');
      bar.style.cssText = 'position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:10001;'
        + 'background:#fff7e6;color:#7a4d00;border:1px solid #ffd591;border-radius:10px;padding:10px 14px;'
        + 'font-size:13px;line-height:1.4;box-shadow:0 8px 24px rgba(0,0,0,.12);display:flex;'
        + 'align-items:center;gap:10px;max-width:min(92vw,720px)';
      var span = document.createElement('span');
      span.textContent = msg;
      var go = document.createElement('a');
      go.href = '#account/profile';
      go.textContent = _reauthNoticeText('reauth_go_settings', provider, '去账号设置');
      go.style.cssText = 'color:#0a6cff;text-decoration:underline;white-space:nowrap';
      go.onclick = function (ev) {
        if (typeof app !== 'undefined' && app.nav) {
          ev.preventDefault();
          app.nav('account', 'profile');
        }
      };
      var close = document.createElement('button');
      close.type = 'button';
      close.textContent = '×';
      close.setAttribute('aria-label', 'close');
      close.style.cssText = 'background:transparent;border:0;font-size:16px;line-height:1;cursor:pointer;color:inherit';
      close.onclick = function () { if (bar.parentNode) bar.parentNode.removeChild(bar); };
      bar.appendChild(span);
      bar.appendChild(go);
      bar.appendChild(close);
      (document.body || document.documentElement).appendChild(bar);
      shown = true;
    } catch (e) {  }
    if (!shown) {
      try {
        if (typeof app !== 'undefined' && app.showToast) app.showToast(msg, '', 6000);
      } catch (e) {}
    }
  }

  function _redirectToOAuth(provider) {
    var p = _normalizeReauthProvider(provider);
    if (!p) {
      _showReauthNotice(String(provider || '').trim().toLowerCase());
      return;
    }
    if (_reauthRedirecting) return;
    if (_isOnLoginPage()) return;
    if (_recentlyRedirected(p)) {
      _showReauthNotice(p);
      return;
    }
    _reauthRedirecting = true;
    API.get(_REAUTH_PROVIDER_PATHS[p]).then(function (d) {
      if (d && d.redirect_url) {
        _setReauthMark(p);
        location.href = d.redirect_url;
        return;
      }
      _reauthRedirecting = false;
      _showReauthNotice(p);
    }).catch(function (e) {
      var st = (e && e.status) || 0;
      _reauthRedirecting = false;
      if (st === 429) {
        _showReauthNotice(p, 'reauth_retry_later',
          _reauthProviderLabel(p) + ' 授权入口请求过于频繁，请稍后重试');
      } else if (st === 400) {
        _showReauthNotice(p, 'reauth_not_configured',
          _reauthProviderLabel(p) + ' OAuth 未配置，请联系管理员完成平台应用配置');
      } else {
        _showReauthNotice(p, 'reauth_redirect_failed',
          _reauthProviderLabel(p) + ' 授权跳转失败，请稍后重试');
      }
    });
  }

  if (typeof window !== 'undefined') {
    window.addEventListener('storage', (e) => {
      if (e.key === 'token') {
        if (!e.newValue) {
          localStorage.removeItem('user');
          if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
        } else {
          scheduleProactiveRefresh();
        }
      }
      if (e.key === 'repo_member_cache' || e.key === 'user') {
        if (e.key === 'user' && e.newValue) {
          try {
            var _ub = JSON.parse(e.newValue).bindings || [];
            for (var _bi = 0; _bi < _ub.length; _bi++) {
              _clearReauthMark(String(_ub[_bi] || '').toLowerCase());
            }
          } catch (ex) {}
        }
        try {
          var cr = JSON.parse(sessionStorage.getItem('currentRepo') || 'null');
          if (cr && cr.repoKey) {
            var _u = JSON.parse(localStorage.getItem('user') || '{}');
            var _bindings = _u.bindings || [];
            var _colonIdx = cr.repoKey.indexOf(':');
            if (_colonIdx > 0) {
              var _provider = cr.repoKey.substring(0, _colonIdx);
              if (_provider && _provider !== cr.repoKey && _bindings.indexOf(_provider) < 0) {
                sessionStorage.removeItem('currentRepo');
                if (typeof app !== 'undefined' && app._clearCachedReposData) app._clearCachedReposData();
                if (typeof app !== 'undefined' && app.goToRepos) app.goToRepos();
              }
            }
          }
        } catch(ex) {}
      }
    });
  }

  function doRefresh() {
    if (_refreshPromise) return _refreshPromise;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    _refreshPromise = fetch(BASE + '/auth/refresh', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      },
      credentials: 'same-origin',
      signal: controller.signal,
    }).then(r => {
      if (!r.ok) throw new Error('refresh failed');
      return r.json();
    }).then(d => {
      if (d.token) {
        localStorage.setItem('token', d.token);
        return d.token;
      }
      throw new Error('no token in refresh response');
    }).catch(e => {
      if (e.name === 'AbortError') throw e;
      if (e instanceof TypeError) throw e;
      localStorage.removeItem('token');
      localStorage.removeItem('user');
      if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
      _notifySessionExpired();
      throw e;
    }).finally(() => {
      clearTimeout(timer);
      _refreshPromise = null;
    });
    return _refreshPromise;
  }

  const _REFRESH_THRESHOLD_MS = 2 * 60 * 1000;
  let _proactiveTimer = null;

  function _parseTokenExp(token) {
    if (!token) return 0;
    try {
      const payload = JSON.parse(atob(token.split('.')[1]));
      return (payload.exp || 0) * 1000;
    } catch (e) { return 0; }
  }

  function _getRemainingMs(token) {
    const exp = _parseTokenExp(token);
    if (!exp) return Infinity;
    return exp - Date.now();
  }

  async function ensureTokenValid() {
    const token = localStorage.getItem('token');
    if (!token) return null;
    const remaining = _getRemainingMs(token);
    if (remaining > _REFRESH_THRESHOLD_MS) return token;
    try {
      return await doRefresh();
    } catch (e) {
      if (e instanceof TypeError) return token;
      if (e.name === 'AbortError') return token;
      await new Promise(r => setTimeout(r, 500));
      try {
        return await doRefresh();
      } catch (e2) {
        return token;
      }
    }
  }

  function scheduleProactiveRefresh() {
    if (_proactiveTimer) { clearTimeout(_proactiveTimer); _proactiveTimer = null; }
    const token = localStorage.getItem('token');
    if (!token) return;
    const remaining = _getRemainingMs(token);
    if (remaining <= 0) return;
    const delay = Math.max(remaining - _REFRESH_THRESHOLD_MS, 30000);
    _proactiveTimer = setTimeout(async () => {
      try {
        const newToken = await ensureTokenValid();
        if (newToken) scheduleProactiveRefresh();
      } catch (e) {
      }
    }, delay);
  }

  function handle401(retryFn) {
    return doRefresh().then(() => retryFn()).catch(e => {
      if (e.name === 'AbortError' || e instanceof TypeError) throw e;
      throw new Error(I18N.t('common.session_expired'));
    });
  }

  function _safeErrJson(r) {
    var ct = r.headers.get('content-type') || '';
    if (ct.indexOf('text/html') !== -1) return Promise.resolve(null);
    return r.json().catch(() => null);
  }

  function _permissionDeniedMessage(detail) {
    var d = detail || {}
    var original = String(d.message || '').trim()
    if (original) {
      if (original.indexOf('权限不足') === 0 || /^permission denied/i.test(original)) return original
      return I18N.t('common.permission_denied_with_detail', {detail: original})
    }
    var cap = String(d.capability || '').trim()
    if (cap) return I18N.t('common.permission_denied_missing', {capability: cap})
    return I18N.t('common.permission_denied_title') || '权限不足'
  }
  function _decoratePermissionError(err, status, detail) {
    if (!err || status !== 403) return err
    var message = _permissionDeniedMessage(detail)
    err.message = message
    err.detail = Object.assign({}, detail || {}, {message: message})
    return err
  }

  function handleResp(r, retryFn, orgSent) {
    if (!r.ok) {
      if (r.status === 401 && retryFn) {
        return _safeErrJson(r).then(err => {
          if (err?.detail?.action === 'reauth_required') {
            _redirectToOAuth(err?.detail?.provider);
            throw _reauthError(err.detail);
          }
          var reqUrl = r.url || '';
          var isPublicAuthEndpoint = /\/api\/auth\/(login|refresh|exchange)$/.test(reqUrl)
            || /\/api\/auth\/login\/[^/]+\/associate$/.test(reqUrl);
          if (!localStorage.getItem('token') || isPublicAuthEndpoint) {
            var detail = (err && err.detail) || {};
            var e = new Error(detail.message || I18N.t('common.request_failed', {status: 401}));
            e.status = 401;
            e.detail = detail;
            e.error_code = detail.error_code || '';
            if (!localStorage.getItem('token')) _notifySessionExpired();
            throw e;
          }
          return handle401(retryFn);
        });
      }
      if (r.status === 401) {
        return _safeErrJson(r).then(err => {
          if (err?.detail?.action === 'reauth_required') {
            _redirectToOAuth(err?.detail?.provider);
            throw _reauthError(err.detail);
          }
          var reqUrl = r.url || '';
          var isPublicAuthEndpoint = /\/api\/auth\/(login|refresh|exchange)$/.test(reqUrl)
            || /\/api\/auth\/login\/[^/]+\/associate$/.test(reqUrl);
          if (isPublicAuthEndpoint) {
            var detail33 = (err && err.detail) || {};
            var e33 = new Error(detail33.message || I18N.t('common.request_failed', {status: 401}));
            e33.status = 401;
            e33.error_code = detail33.error_code || '';
            throw e33;
          }
          localStorage.removeItem('token');
          localStorage.removeItem('user');
          if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
          _notifySessionExpired();
          throw new Error(err?.detail?.message || I18N.t('common.session_expired'));
        });
      }
      if (r.status === 403 && retryFn && orgSent) {
        return _safeErrJson(r).then(err => {
          var _d = (err && err.detail) || {};
          var _code = String(_d.error_code || '').toUpperCase();
          var _msg = String(_d.message || '');
          var _isOrgNotMember = _code === 'ORG_NOT_MEMBER'
            || _msg.indexOf('不是该组织的成员') >= 0 || _msg.indexOf('not a member') >= 0;
          if (!_isOrgNotMember) {
            var _e403 = new Error(_msg || I18N.t('common.request_failed', {status: 403}));
            _e403.status = 403;
            _e403.detail = _d;
            _e403.error_code = _code;
            _decoratePermissionError(_e403, 403, _d);
            throw _e403;
          }
          localStorage.removeItem('current_org_id');
          if (typeof app !== 'undefined' && app._updateTbOrgName) {
            try { app._updateTbOrgName(); } catch (_) {}
          }
          return retryFn();
        });
      }

      return _safeErrJson(r).then(err => {
        const detail = (err && err.detail) || {};
        const msg = r.status === 403
          ? _permissionDeniedMessage(detail)
          : (detail.message || I18N.t('common.request_failed', {status: r.status}));
        const e = new Error(msg);
        e.status = r.status;
        e.errors = detail.errors || null;
        e.detail = r.status === 403 ? Object.assign({}, detail, {message: msg}) : detail;
        e.error_code = detail.error_code || '';
        throw e;
      });
    }
    if (_sessionExpiredNotified) {
      _sessionExpiredNotified = false;
      _notifySessionRestored();
    }
    var ct = r.headers.get('content-type') || '';
    if (ct.indexOf('text/html') !== -1) {
      var e = new Error(I18N.t('common.server_error') || '服务器异常，请稍后重试');
      e.status = r.status;
      throw e;
    }
    return r.json();
  }

  function _isOnLoginPage() {
    var p = location.pathname;
    return p === '/login' || p === '/en/login';
  }

  var _reauthRedirecting = false;

  function _reauthError(detail) {
    var e = new Error((detail && detail.message) || I18N.t('common.request_failed', {status: 401}));
    e.status = 401;
    e.detail = detail || {};
    e.reauth_required = true;
    return e;
  }

  const _DEFAULT_TIMEOUT = 30000;
  const _MAX_NET_RETRIES = 2;
  const _NET_RETRY_DELAYS = [500, 1500];
  const _IDEMPOTENT_METHODS = ['GET', 'PUT', 'DELETE'];
  function _fetchWithTimeout(url, opts, timeout, _retried, _skipNavSignal) {
    const _t0 = performance.now();
    const controller = new AbortController();
    const timer = setTimeout(() => { controller._timedOut = true; controller.abort(); }, timeout || _DEFAULT_TIMEOUT);
    if (!_skipNavSignal) {
      var navSignal = window._navSignal;
      var tabSignal = window._tabSignal;
      if (navSignal && !navSignal.aborted) {
        navSignal.addEventListener('abort', function() { controller.abort(); });
      }
      if (tabSignal && !tabSignal.aborted) {
        tabSignal.addEventListener('abort', function() { controller.abort(); });
      }
    }
    opts = Object.assign({}, opts, { signal: controller.signal });
    try {
      var _cr = JSON.parse(sessionStorage.getItem('currentRepo') || 'null');
      var _rk = (_cr && (_cr.repoKey || _cr.repo_key)) || '';
      if (_rk && String(_rk).indexOf(':') > 0) {
        var _hdrs = Object.assign({}, opts.headers || {});
        if (!_hdrs['X-Repo-Key']) _hdrs['X-Repo-Key'] = String(_rk);
        opts.headers = _hdrs;
      }
    } catch (e) {}
    return fetch(url, opts).finally(() => clearTimeout(timer)).then(r => {
      _reportLatency(url, opts.method || 'GET', r.status, Math.round(performance.now() - _t0));
      return r;
    }).catch(e => {
      _reportLatency(url, opts.method || 'GET', 0, Math.round(performance.now() - _t0));
      if (e.name === 'AbortError') {
        if (controller._timedOut) throw e;
        e.silent = true; throw e;
      }
      if (e instanceof TypeError) {
        const method = (opts.method || 'GET').toUpperCase();
        const idempotent = _IDEMPOTENT_METHODS.indexOf(method) >= 0;
        const attempt = (_retried || 0);
        if (idempotent && attempt < _MAX_NET_RETRIES) {
          const delay = _NET_RETRY_DELAYS[Math.min(attempt, _NET_RETRY_DELAYS.length - 1)];
          return new Promise(r => setTimeout(r, delay))
            .then(() => _fetchWithTimeout(url, opts, timeout, attempt + 1, _skipNavSignal));
        }
      }
      throw e;
    });
  }

  async function _makeHeaders(noOrg) {
    const token = await ensureTokenValid();
    const h = {'Content-Type': 'application/json'};
    if (token) h['Authorization'] = 'Bearer ' + token;
    const orgId = noOrg ? null : localStorage.getItem('current_org_id');
    if (orgId) h['X-Org-ID'] = orgId;
    return h;
  }

  function _get(path, timeout) {
    return _makeHeaders().then(h => _fetchWithTimeout(BASE + path, {headers: h}, timeout, false, false).then(r => handleResp(r, () => _get(path, timeout), (h && h['X-Org-ID']) || '')));
  }
  function _post(path, body, timeout) {
    return _makeHeaders().then(h => _fetchWithTimeout(BASE + path, {method: 'POST', headers: h, body: JSON.stringify(body)}, timeout, false, true).then(r => handleResp(r, () => _post(path, body, timeout), ((h && h['X-Org-ID']) || ''))));
  }
  function _put(path, body, timeout) {
    return _makeHeaders().then(h => _fetchWithTimeout(BASE + path, {method: 'PUT', headers: h, body: JSON.stringify(body)}, timeout, false, true).then(r => handleResp(r, () => _put(path, body, timeout), ((h && h['X-Org-ID']) || ''))));
  }
  function _patch(path, body, timeout) {
    return _makeHeaders().then(h => _fetchWithTimeout(BASE + path, {method: 'PATCH', headers: h, body: JSON.stringify(body)}, timeout, false, true).then(r => handleResp(r, () => _patch(path, body, timeout), ((h && h['X-Org-ID']) || ''))));
  }
  function _del(path, timeout) {
    return _makeHeaders().then(h => _fetchWithTimeout(BASE + path, {method: 'DELETE', headers: h}, timeout, false, true).then(r => handleResp(r, () => _del(path, timeout), ((h && h['X-Org-ID']) || ''))));
  }

  function localizeOrgError(e) {
    e = e || {};
    var code = String(e.error_code || '').toUpperCase();
    var status = Number(e.status || 0);
    var key = {
      PERMISSION_DENIED: 'organizations.errors.permission_denied',
      REPO_ALREADY_BOUND: 'organizations.errors.repo_already_bound',
      ORG_REPO_PROTECTED: 'organizations.errors.org_repo_protected',
      ORG_REPO_QUOTA_EXCEEDED: 'organizations.errors.quota_exceeded',
      DISPATCH_IN_PROGRESS: 'organizations.errors.dispatch_in_progress',
      TARGET_RETRY_IN_PROGRESS: 'organizations.errors.dispatch_in_progress',
      INVALID_TARGET: 'organizations.errors.invalid_target',
      INVALID_REPO: 'organizations.errors.invalid_target',
      INVALID_ORG_CONTEXT: 'organizations.errors.invalid_target',
      NO_TARGET_SCENE: 'organizations.errors.invalid_target',
      INVALID_CONTEXT_KIND: 'organizations.errors.invalid_kind',
      INVALID_NAME: 'organizations.errors.invalid_name',
      INVALID_CONTENT: 'organizations.errors.invalid_content',
      CONTENT_TOO_LARGE: 'organizations.errors.content_too_large',
      SENSITIVE_CONTENT_REJECTED: 'organizations.errors.sensitive_rejected',
      INVALID_STATUS_TRANSITION: 'organizations.errors.invalid_transition',
      PUBLISH_BUSY: 'organizations.errors.publish_busy',
    }[code];
    if (!key && status === 403) key = 'organizations.errors.forbidden';
    if (!key && status === 409) key = 'organizations.errors.conflict';
    if (!key && status === 404) key = 'organizations.errors.not_found';
    if (!key) return e.message || I18N.t('common.request_failed', {status: status});
    var localized = I18N.t(key);
    return (localized && localized !== key) ? localized : (e.message || localized || key);
  }

  function _orgCatch(promise) {
    return promise.catch(function(e) {
      e.message = localizeOrgError(e);
      throw e;
    });
  }

  function _orgRepoPath(repoKey) {
    return String(repoKey || '').split('/').map(encodeURIComponent).join('/');
  }

  var orgRepos = {
    list: function(orgId) {
      return _orgCatch(_get('/orgs/' + orgId + '/repos'));
    },
    bind: function(orgId, repoKey) {
      return _orgCatch(_post('/orgs/' + orgId + '/repos', {repo_key: repoKey || ''}));
    },
    unbind: function(orgId, repoKey) {
      return _orgCatch(_del('/orgs/' + orgId + '/repos/' + _orgRepoPath(repoKey) + '?confirm=true'));
    },
    transfer: function(orgId, repoKey, targetOrgId) {
      return _orgCatch(_post(
        '/orgs/' + orgId + '/repos/' + _orgRepoPath(repoKey) + '/transfer',
        {target_org_id: Number(targetOrgId || 0)}
      ));
    },
  };

  function _orgFilterQuery(filters) {
    var f = filters || {};
    var names = ['kind', 'status', 'tag', 'q'];
    var parts = [];
    for (var i = 0; i < names.length; i++) {
      var value = f[names[i]];
      if (value === undefined || value === null || value === '') continue;
      parts.push(names[i] + '=' + encodeURIComponent(String(value)));
    }
    return parts.length ? '?' + parts.join('&') : '';
  }

  var orgContext = {
    list: function(orgId, filters) {
      return _orgCatch(_get('/orgs/' + orgId + '/context' + _orgFilterQuery(filters)));
    },
    get: function(orgId, ctxId) {
      return _orgCatch(_get('/orgs/' + orgId + '/context/' + ctxId));
    },
    create: function(orgId, payload) {
      return _orgCatch(_post('/orgs/' + orgId + '/context', payload || {}));
    },
    update: function(orgId, ctxId, payload) {
      return _orgCatch(_put('/orgs/' + orgId + '/context/' + ctxId, payload || {}));
    },
    publish: function(orgId, ctxId) {
      return _orgCatch(_post('/orgs/' + orgId + '/context/' + ctxId + '/publish', {}));
    },
    deprecate: function(orgId, ctxId) {
      return _orgCatch(_post('/orgs/' + orgId + '/context/' + ctxId + '/deprecate', {}));
    },
    remove: function(orgId, ctxId) {
      return _orgCatch(_del('/orgs/' + orgId + '/context/' + ctxId));
    },
  };

  var orgKnowledge = {
    list: function(orgId, filters) {
      return _orgCatch(_get('/orgs/' + orgId + '/knowledge' + _orgFilterQuery(filters)));
    },
    get: function(orgId, knowledgeId) {
      return _orgCatch(_get('/orgs/' + orgId + '/knowledge/' + knowledgeId));
    },
    create: function(orgId, payload) {
      return _orgCatch(_post('/orgs/' + orgId + '/knowledge', payload || {}));
    },
    update: function(orgId, knowledgeId, payload) {
      return _orgCatch(_put('/orgs/' + orgId + '/knowledge/' + knowledgeId, payload || {}));
    },
    publish: function(orgId, knowledgeId) {
      return _orgCatch(_post('/orgs/' + orgId + '/knowledge/' + knowledgeId + '/publish', {}));
    },
    deprecate: function(orgId, knowledgeId) {
      return _orgCatch(_post('/orgs/' + orgId + '/knowledge/' + knowledgeId + '/deprecate', {}));
    },
    archive: function(orgId, knowledgeId) {
      return _orgCatch(_post('/orgs/' + orgId + '/knowledge/' + knowledgeId + '/archive', {}));
    },
    remove: function(orgId, knowledgeId) {
      return _orgCatch(_del('/orgs/' + orgId + '/knowledge/' + knowledgeId));
    },
  };

  var orgDispatches = {
    list: function(orgId, limit) {
      var n = Number(limit || 50);
      return _orgCatch(_get('/orgs/' + orgId + '/dispatches?limit=' + n));
    },
    detail: function(orgId, dispatchId) {
      return _orgCatch(_get('/orgs/' + orgId + '/dispatches/' + dispatchId));
    },
    create: function(orgId, payload) {
      return _orgCatch(_post('/orgs/' + orgId + '/dispatches', payload || {}));
    },
    cancel: function(orgId, dispatchId) {
      return _orgCatch(_post('/orgs/' + orgId + '/dispatches/' + dispatchId + '/cancel', {}));
    },
    retryTarget: function(orgId, dispatchId, repoKey) {
      return _orgCatch(_post(
        '/orgs/' + orgId + '/dispatches/' + dispatchId + '/targets/' + _orgRepoPath(repoKey) + '/retry',
        {}
      ));
    },
  };

  var _LATENCY_SKIP_PREFIXES = ['/runtime/runtimes/', '/runtime/heartbeat', '/runtime/tasks/', '/latency/report'];
  var _latencyBuffer = [];
  var _latencyTimer = null;
  var _LATENCY_BATCH_SIZE = 10;
  var _LATENCY_FLUSH_INTERVAL = 30000;
  var _LATENCY_THRESHOLD_MS = 200;

  function _reportLatency(url, method, status, durationMs) {
    try {
      if (durationMs < _LATENCY_THRESHOLD_MS) return;
      var path = url.replace(BASE, '');
      for (var i = 0; i < _LATENCY_SKIP_PREFIXES.length; i++) {
        if (path.startsWith(_LATENCY_SKIP_PREFIXES[i])) return;
      }
      _latencyBuffer.push({ url: path, method: method, status: status, durationMs: durationMs, ts: Date.now() });
      if (_latencyBuffer.length >= _LATENCY_BATCH_SIZE) {
        _flushLatency();
      } else if (!_latencyTimer) {
        _latencyTimer = setTimeout(_flushLatency, _LATENCY_FLUSH_INTERVAL);
      }
    } catch(e) {  }
  }

  function _flushLatency() {
    if (!_latencyBuffer.length) return;
    var batch = _latencyBuffer.splice(0);
    _latencyTimer = null;
    try {
      var blob = new Blob([JSON.stringify({ entries: batch })], { type: 'application/json' });
      navigator.sendBeacon(BASE + '/latency/report', blob);
    } catch(e) {  }
  }

  if (typeof window !== 'undefined') {
    window.addEventListener('visibilitychange', function() {
      if (document.visibilityState === 'hidden') _flushLatency();
    });
    window.addEventListener('beforeunload', _flushLatency);
  }

  function deleteFeedback(fid) {
    return _del('/feedback/' + fid);
  }

  return {
    get: _get,
    post: _post,
    put: _put,
    patch: _patch,
    del: _del,
    localizeOrgError: localizeOrgError,
    orgRepos: orgRepos,
    orgDispatches: orgDispatches,
    orgContext: orgContext,
    orgKnowledge: orgKnowledge,
    deleteFeedback: deleteFeedback,
    scheduleProactiveRefresh: scheduleProactiveRefresh,
    getRaw: (path, timeout) => {
      return _makeHeaders().then(h => _fetchWithTimeout(BASE + path, {headers: h}, timeout, false, false));
    },
    ensureTokenValid: ensureTokenValid,
    setToken: (t) => {
      if (t) localStorage.setItem('token', t); else localStorage.removeItem('token');
      _refreshPromise = null;
      scheduleProactiveRefresh();
    },
    upload: (path, formData, onUploadProgress) => {
      return ensureTokenValid().then(token => {
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('POST', BASE + path);
        if (token) xhr.setRequestHeader('Authorization', 'Bearer ' + token);
        const _orgId = localStorage.getItem('current_org_id');
        if (_orgId) xhr.setRequestHeader('X-Org-ID', _orgId);
        xhr.upload.onprogress = (e) => {
          if (onUploadProgress && e.lengthComputable) {
            onUploadProgress(Math.round((e.loaded / e.total) * 100));
          }
        };
        xhr.onload = () => {
          const resp = xhr.responseText;
          let json = null;
          try { json = JSON.parse(resp); } catch {  }
          if (xhr.status >= 200 && xhr.status < 300) {
            resolve(json || {message: resp});
          } else {
            if (xhr.status === 401) {
              doRefresh().then(newToken => {
                const xhr2 = new XMLHttpRequest();
                xhr2.open('POST', BASE + path);
                xhr2.setRequestHeader('Authorization', 'Bearer ' + newToken);
                if (_orgId) xhr2.setRequestHeader('X-Org-ID', _orgId);
                xhr2.upload.onprogress = (e) => {
                  if (onUploadProgress && e.lengthComputable) {
                    onUploadProgress(Math.round((e.loaded / e.total) * 100));
                  }
                };
                xhr2.onload = () => {
                  let json2 = null;
                  try { json2 = JSON.parse(xhr2.responseText); } catch {  }
                  if (xhr2.status >= 200 && xhr2.status < 300) {
                    resolve(json2 || {message: xhr2.responseText});
                  } else {
                    const d2 = json2?.detail || {};
                    const msg2 = xhr2.status === 403 ? _permissionDeniedMessage(d2) : (d2.message || I18N.t('common.request_failed', {status: xhr2.status}));
                    const err2 = new Error(msg2);
                    err2.errors = d2.errors || null;
                    err2.status = xhr2.status;
                    err2.detail = xhr2.status === 403 ? Object.assign({}, d2, {message: msg2}) : d2;
                    err2.error_code = d2.error_code || '';
                    reject(err2);
                  }
                };
                xhr2.onerror = () => reject(new Error(I18N.t('common.network_upload_error')));
                xhr2.send(formData);
              }).catch(() => {
                localStorage.removeItem('token');
                localStorage.removeItem('user');
                if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
                const err = new Error(json?.detail?.message || I18N.t('common.session_expired'));
                err.errors = json?.detail?.errors || null;
                reject(err);
              });
              return;
            }
            const dx = json?.detail || {};
            const msgx = xhr.status === 403 ? _permissionDeniedMessage(dx) : (dx.message || I18N.t('common.request_failed', {status: xhr.status}));
            const err = new Error(msgx);
            err.errors = dx.errors || null;
            err.status = xhr.status;
            err.detail = xhr.status === 403 ? Object.assign({}, dx, {message: msgx}) : dx;
            err.error_code = dx.error_code || '';
            reject(err);
          }
        };
        xhr.onerror = () => reject(new Error(I18N.t('common.network_upload_error')));
        xhr.send(formData);
      });
      });
    },
    _redirectToOAuth: _redirectToOAuth,
    _clearReauthMark: _clearReauthMark,
    _recentlyRedirected: _recentlyRedirected,
  };
})();

window.API = API;
window.renderMarkdown = renderMarkdown;
window.separateBareUrlDescription = separateBareUrlDescription;
