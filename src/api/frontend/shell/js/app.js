



function stripRepoPrefix(s) {
  
  
  
  var str = String(s || '');
  var i = str.indexOf(':');
  if (i > 0 && /^[a-z][a-z0-9_-]*$/.test(str.slice(0, i)) && str.slice(i + 1).indexOf('/') > 0) {
    return str.slice(i + 1);
  }
  return str;
}

function platformLabelOf(k) {
  return (typeof window.platformLabel === 'function' && window.platformLabel(k)) || k;
}
window.stripRepoPrefix = stripRepoPrefix;


function wbTinyLoadingHtml(text) {
  var label = String(text == null ? '' : text)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  return '<div class="tiny-loading-tip" style="height:88px">' +
    '<div class="tiny-loading tiny-loading__mask" data-tag="tiny-loading">' +
    '<div class="tiny-loading__spinner tiny-loading__spinner-medium">' +
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">' +
    '<defs><linearGradient id="wb-tl-a" x1="-1285.88" y1="25.63" x2="-1286.89" y2="25.13" gradientTransform="matrix(29.6 0 0 29.6 38096.4 -732.8)" gradientUnits="userSpaceOnUse">' +
    '<stop offset="0" stop-color="#191919" stop-opacity="0"></stop><stop offset="1" stop-color="#191919"></stop></linearGradient></defs>' +
    '<mask id="wb-tl-b" fill="none" mask-type="alpha" maskUnits="userSpaceOnUse" x="0" y="0">' +
    '<path fill="url(#wb-tl-a)" d="M16 1.2c1 0 1.8.8 1.8 1.8S17 4.8 16 4.8C9.8 4.8 4.8 9.8 4.8 16s5 11.2 11.2 11.2 11.2-5 11.2-11.2c0-1 .8-1.8 1.8-1.8s1.8.8 1.8 1.8c0 8.2-6.6 14.8-14.8 14.8S1.2 24.2 1.2 16 7.8 1.2 16 1.2Z">' +
    '<animateTransform attributeName="transform" attributeType="XML" type="rotate" from="0 16 16" to="360 16 16" dur="1s" repeatCount="indefinite"></animateTransform></path></mask>' +
    '<g mask="url(#wb-tl-b)"><path d="M-.1 32H32V-.11H-.1V32Z" fill-rule="evenodd"></path></g></svg>' +
    (label ? '<p class="tiny-loading__text">' + label + '</p>' : '') +
    '</div></div></div>';
}





const _CF_RESERVED_ENV_NAMES = [
  'PATH','HOME','USER','USERNAME','SHELL','LANG','LANGUAGE','LC_ALL','LC_CTYPE',
  'PWD','OLDPWD','HOSTNAME','HOST','TERM','TMPDIR','TMP','TEMP','EDITOR','VISUAL',
  'SHLVL','PS1','OSTYPE','MACHTYPE','LOGNAME','MAIL','WINDIR','SYSTEMROOT','COMSPEC',
  'NUMBER_OF_PROCESSORS','PROCESSOR_ARCHITECTURE','REPO_FULL_NAME','ACCOUNT',
  'BOT_USERNAME','ISSUE_NUMBER','PR_NUMBER','GIT_ASKPASS','GRAPE_SERVER_URL',
  'GRAPE_WORK_BRANCH','GRAPE_SCENE_ID','GRAPE_SESSION_TOKEN','GRAPE_CLI_MODE',
  'BOT_GITCODE_TOKEN','USER_ID','CONVERSATION_ID','RUNTIME_SERVER_URL'
];
const _CF_SECRET_SUFFIXES = ['_KEY','_SK','_SECRET','_TOKEN','_PASSWORD','_PWD','_CREDENTIALS'];

function _cfIsReservedName(name) {
  const n = (name || '').trim().toUpperCase();
  return n.startsWith('GRAPE_') || _CF_RESERVED_ENV_NAMES.indexOf(n) >= 0;
}
function _cfIsUpperName(name) {
  return /^[A-Z][A-Z0-9_]*$/.test((name || '').trim());
}
function _cfIsSecretName(name) {
  const up = (name || '').trim().toUpperCase();
  return _CF_SECRET_SUFFIXES.some(s => up.endsWith(s));
}
function _cfNameError(name) {
  const n = (name || '').trim();
  if (!n) return '自定义环境变量名不能为空';
  if (!_cfIsUpperName(n)) return '自定义环境变量名需使用大写字母（如 MY_API_KEY），当前：' + n;
  if (_cfIsReservedName(n)) return '变量名 "' + n + '" 与系统保留环境变量冲突，请更换名称';
  return '';
}
function _cfComputeIsSecret(name, isSecret) {
  if (isSecret === true) return true;
  if (isSecret === false) return false;
  return _cfIsSecretName(name);
}
const _CF_SCOPE_AGENTS = ['all', 'vod', 'issue', 'coding', 'qa', 'sre'];


function _cfScopeToggle(cb) {
  const row = cb.closest('.adv-kv');
  if (!row) return;
  const boxes = row.querySelectorAll('.adv-kv-scope');
  if (cb.value === 'all') {
    if (cb.checked) boxes.forEach(b => { if (b.value !== 'all') b.checked = false; });
  } else {
    if (cb.checked) {
      const allBox = row.querySelector('.adv-kv-scope[value="all"]');
      if (allBox) allBox.checked = false;
    }
  }
}

function _cfScopeHtml(scope) {
  const sel = Array.isArray(scope) ? scope : [scope || 'all'];
  const hasAll = sel.indexOf('all') >= 0;
  return _CF_SCOPE_AGENTS.map(a => {
    const checked = (a === 'all') ? hasAll : (sel.indexOf(a) >= 0 && !hasAll);
    return '<label class="adv-kv-scope-lbl" style="font-size:11px;color:#86868b;display:inline-flex;align-items:center;gap:2px;white-space:nowrap">' +
      '<input type="checkbox" class="adv-kv-scope" value="' + a + '"' + (checked ? ' checked' : '') + ' onchange="_cfScopeToggle(this)">' + a + '</label>';
  }).join('');
}


function _cfCollectFields(prefix) {
  const rows = document.querySelectorAll(prefix + ' .adv-kv');
  const fields = [];
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i];
    const vEl = row.querySelector('.adv-kv-val');
    if (!vEl) continue;
    const nEl = row.querySelector('.adv-kv-key');
    const staticEl = row.querySelector('.adv-kv-key-static');
    const isPreset = !!row.querySelector('.adv-kv-preset');
    const n = nEl ? (nEl.value || '').trim() : (staticEl ? (staticEl.textContent || '').trim() : '');
    if (!n) continue;
    if (!isPreset) {
      const err = _cfNameError(n);
      if (err) return { error: err + '（第 ' + (i + 1) + ' 行）' };
    }
    const isSec = vEl.type === 'password';
    
    const keepValue = vEl.getAttribute('data-keep-value') === '1';
    
    const checked = Array.prototype.slice.call(row.querySelectorAll('.adv-kv-scope:checked'))
      .map(cb => cb.value);
    const scope = checked.length ? checked : ['all'];
    const item = { name: n, value: (vEl.value || '').trim(), is_secret: isSec, scope: scope, preset: isPreset };
    if (keepValue) item.keep_value = true;
    fields.push(item);
  }
  return { fields: fields };
}








window._cfRevealSecretField = function(input, btn) {
  if (!input) return;
  var row = input.closest ? input.closest('.adv-kv') : null;
  var nEl = row ? row.querySelector('.adv-kv-key') : null;
  var staticEl = row ? row.querySelector('.adv-kv-key-static') : null;
  var name = nEl ? (nEl.value || '').trim() : (staticEl ? (staticEl.textContent || '').trim() : '');
  var ctx = window._cfAdvCtx || {};
  if (!name || !ctx.sceneId || !ctx.repoParam) {
    if (window.app && app.showToast) app.showToast('当前上下文不支持取回明文');
    return;
  }
  var overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:9999;display:flex;align-items:center;justify-content:center';
  overlay.innerHTML = '<div style="background:#fff;border-radius:16px;padding:24px;min-width:300px;max-width:380px;box-shadow:0 12px 48px rgba(0,0,0,.15)">' +
    '<div style="font-size:15px;font-weight:600;color:#1d1d1f;margin-bottom:8px">查看明文：' + name + '</div>' +
    '<div style="font-size:12px;color:#86868b;margin-bottom:12px">查看密钥明文需重新输入 Grape 密码确认，读取动作将记入审计日志。</div>' +
    '<input id="cfRevealPwd" type="password" placeholder="Grape 密码" style="width:100%;padding:8px 12px;border:1px solid #e8e8ed;border-radius:10px;font-size:13px;outline:none;background:#f5f5f7;margin-bottom:16px">' +
    '<div style="display:flex;justify-content:flex-end;gap:8px">' +
      '<button class="ap-btn" onclick="this.closest(\'[style*=fixed]\').remove()">取消</button>' +
      '<button class="ap-btn" id="cfRevealConfirmBtn">确认</button>' +
    '</div></div>';
  document.body.appendChild(overlay);
  var pwdInput = document.getElementById('cfRevealPwd');
  if (pwdInput) pwdInput.focus();
  document.getElementById('cfRevealConfirmBtn').onclick = function() {
    var pwd = (document.getElementById('cfRevealPwd') || {}).value || '';
    API.post('/scenes/' + encodeURIComponent(ctx.sceneId) + '/advanced-options/reveal?repo=' + encodeURIComponent(ctx.repoParam),
      { name: name, password: pwd })
      .then(function(d) {
        overlay.remove();
        input.value = (d && d.value) || '';
        input.type = 'text';
        input.removeAttribute('data-keep-value');
        if (btn) btn.textContent = '🙈';
      })
      .catch(function(e) {
        overlay.remove();
        if (window.app && app.showToast) app.showToast((e && e.detail && e.detail.message) || (e && e.message) || '取回明文失败');
      });
  };
};

const app = (() => {
  const $ = id => document.getElementById(id);
  
  
  const PLUGINS_ENABLED = !(window.__FEATURES__ && window.__FEATURES__.plugins === false);
  
  
  
  const _UI_CFG = (window.__FEATURES__ && window.__FEATURES__.ui) || {};
  function _uiNum(v) {
    return typeof v === 'number' && isFinite(v) ? v : null;
  }
  const UI_DRAG_THRESHOLD_PX = _uiNum(_UI_CFG.drag_threshold_px);
  const PAGE_SIZE_DEFAULT = Array.isArray(_UI_CFG.page_sizes) ? _uiNum(_UI_CFG.page_size_default) : null;
  
  const VIEWS = ['dash','pipe','vod','issue','coding','qa','sre','chat','im-channel','settings','skills','knowledge','runtimes','event','repos','skill','tasks','observability','scene-market','scene-detail','my-feedback','my-feedback-detail','account','permissions','plugins','sandbox'].filter(function (view) {
    return view !== 'plugins' || PLUGINS_ENABLED;
  });

  
  
  
  
  
  
const NO_REPO_VIEWS = ['repos', 'settings', 'tasks', 'runtimes', 'event', 'scene-market', 'scene-detail', 'scene-detail-local', 'my-feedback', 'my-feedback-detail', 'autopilot', 'autopilot-detail', 'observability', 'organizations', 'org-pipeline', 'account', 'permissions', 'plugins', 'sandbox'];





const AUTO_DEFAULT_REPO_VIEWS = ['autopilot', 'scene-market', 'scene-detail', 'scene-detail-local'];

  
  
  function _defaultView() { return 'chat'; }

  
  
  
  
  let _replaying = false;
  let _histReady = false

  
  
  
  function _applyRepoState(repo, opts) {
    if (!repo || !repo.fullName) return null;
    const _keepOrg = !!(opts && opts.keepOrgContext);
    
    
    
    const _full = stripRepoPrefix(String(repo.fullName));
    const _seg = _full.split('/');
    if (_seg.length < 2) return null;
    const _owner = stripRepoPrefix(String(repo.owner || '')) ||
      (_seg.length === 2 ? _seg[0] : _seg.slice(0, -1).join('/'));
    const _name = repo.name || (_seg.length === 2 ? _seg[1] : _seg[_seg.length - 1]);
    const state = {
      fullName: _full,
      owner: _owner,
      name: _name,
      repoKey: repo.repoKey || repo.repo_key || '',
    };
    if (repo.isOrgRepo !== undefined) state.isOrgRepo = !!repo.isOrgRepo;
    if (repo.orgId !== undefined) state.orgId = repo.orgId;
    sessionStorage.setItem('currentRepo', JSON.stringify(state));
    
    
    if (state.orgId && !(_keepOrg && localStorage.getItem('current_org_id'))) {
      localStorage.setItem('current_org_id', state.orgId);
    }
    _syncAppPath(state.owner, state.name);
    const sel = $('repoSelect');
    if (sel) _selectRepoOption(sel, state.repoKey, state.fullName);
    _updateRepoOrgBadge();
    _updateTbOrgName();
    return state;
  }

  
  
  function _isMissingSkillParam(param) {
    return param === undefined || param === null || param === '' ||
      param === 'undefined' || param === 'null';
  }

  
  
  function _isMissingSceneParam(param) {
    return param === undefined || param === null || param === '' ||
      param === 'undefined' || param === 'null';
  }

  function _pushHistory(view, param, opts) {
    if (_replaying) return;
    
    
    if (view === 'skill' && _isMissingSkillParam(param)) {
      view = 'skills';
      param = null;
    }
    
    
    const seq = opts && opts.seq ? String(opts.seq) : '';
    const hash = '#' + view + (param !== undefined && param !== null ? '/' + encodeURIComponent(param) : '')
      + (seq ? '/' + encodeURIComponent(seq) : '');
    if (window.location.hash === hash) return; 
    try {
      const fn = _histReady ? 'pushState' : 'replaceState';
      if (window.history[fn]) {
        
        const cur = window.history.state;
        const curTrail = cur && Array.isArray(cur.trail) ? cur.trail : [];
        const trail = (cur && cur.view
          ? curTrail.concat([{
              view: cur.view,
              param: cur.param !== undefined && cur.param !== null ? cur.param : null,
              seq: cur.seq || null,
            }])
          : curTrail).slice(-6);
        
        
        window.history[fn]({
          view: view,
          param: (param !== undefined && param !== null) ? param : null,
          seq: seq || null,
          repo: currentRepo(),
          trail: trail,
        }, '', hash);
        _histReady = true;
      }
    } catch (e) {}
  }

  
  
  
  
  function _migrateCurrentRepo() {
    try {
      const inSession = sessionStorage.getItem('currentRepo');
      const inLocal = localStorage.getItem('currentRepo');
      if (!inSession && inLocal) {
        sessionStorage.setItem('currentRepo', inLocal);
        localStorage.removeItem('currentRepo');
      }
    } catch (e) {}
  }

  function currentRepo() {
    try {
      const r = JSON.parse(sessionStorage.getItem('currentRepo'));
      if (r && r.fullName) {
        
        
        
        
        const _bareFull = stripRepoPrefix(String(r.fullName));
        if (_bareFull !== String(r.fullName)) {
          r.fullName = _bareFull;
          const _bs = _bareFull.split('/');
          if (_bs.length === 2) {
            r.owner = _bs[0];
            r.name = _bs[1];
          } else if (_bs.length > 2) {
            r.owner = _bs.slice(0, -1).join('/');
            r.name = _bs[_bs.length - 1];
          }
          sessionStorage.setItem('currentRepo', JSON.stringify(r));
        }
        
        
        
        const parts = String(r.fullName).split('/');
        
        
        
        const _ownerFix = parts.length > 2 ? parts.slice(0, -1).join('/') : (parts[0] || '');
        const _nameFix = parts.length > 1 ? parts[parts.length - 1] : '';
        if (_nameFix && (r.name !== _nameFix || !r.owner)) {
          r.name = _nameFix;
          if (!r.owner) r.owner = _ownerFix;
          sessionStorage.setItem('currentRepo', JSON.stringify(r));
        }
      }
      
      
      
      return (r && r.fullName) ? r : null;
    } catch { return null; }
  }

  
  
  
  function _isOrgRepo(repo) {
    if (!repo) return false;
    if (repo.isOrgRepo === true) return true;
    var _rk = repo.repoKey || repo.repo_key || '';
    if (_rk && window._managedRepoFlags && window._managedRepoFlags[_rk]) return true;
    var fn = repo.fullName || '';
    return !!(fn && window._managedRepoFlags && window._managedRepoFlags[fn]);
  }

  function _currentOrgMeta() {
    try {
      var id = localStorage.getItem('current_org_id') || '';
      return (window._orgMetaById || {})[id] || null;
    } catch (e) {
      return null;
    }
  }

  
  function _isTeamOrgContext() {
    var meta = _currentOrgMeta();
    if (meta) return !meta.is_personal;
    var cur = currentRepo() || {};
    if (cur.orgId) {
      var byRepo = (window._orgMetaById || {})[String(cur.orgId)] || null;
      if (byRepo) return !byRepo.is_personal;
      return false; 
    }
    return false;
  }

  function _platformRepoLink(repo, labelOverride) {
    var _rk = repo.repoKey || repo.repo_key || '';
    
    
    var _fn = repo.fullName || stripRepoPrefix(_rk) || '';
    if (!_fn && repo.owner && repo.name) _fn = repo.owner + '/' + repo.name;
    if (!_fn) {
      return '<span style="color:var(--t3);font-weight:500">'
        + (I18N.t('app.repo.pick_first') || '请先在仓库下拉里选择一个仓库') + '</span>';
    }
    var _prov = _rk.indexOf(':') > 0 ? _rk.slice(0, _rk.indexOf(':')) : '';
    var _repoLink = repo.web_url || repo.webUrl || '';
    if (!_repoLink && typeof window.platformRepoUrl === 'function') {
      _repoLink = window.platformRepoUrl(_prov, _fn);
    }
    var _logo = (typeof window.platformIcon === 'function')
      ? '<span style="margin-right:5px;color:var(--t2)">' + window.platformIcon(_prov || 'gitcode', 14) + '</span>'
      : '';
    var _label = labelOverride || _fn;
    if (!_repoLink) {
      return _logo + '<span style="color:var(--t2);font-weight:500">' + _label + '</span>';
    }
    return `${_logo}<a href="${_repoLink}" target="_blank" rel="noopener" style="color:var(--a);font-weight:500;text-decoration:none" title="打开 ${_fn}">${_label} ↗</a>`;
  }

  function _updateRepoOrgBadge() {
    var badge = document.getElementById('repoOrgBadge');
    if (!badge) return;
    var isTeam = _isTeamOrgContext();
    var _cur0 = currentRepo() || {};
    var _curIsOrgRepo = _isOrgRepo(_cur0) ||
      !!(window._managedRepoFlags && _cur0.fullName && window._managedRepoFlags[_cur0.fullName]);
    
    
    badge.style.display = (isTeam && _curIsOrgRepo) ? 'inline-flex' : 'none';
    var sel = document.getElementById('repoSelect');
    if (sel) {
      sel.style.borderColor = isTeam ? 'rgba(123,60,242,.7)' : '';
      sel.style.boxShadow = isTeam ? '0 0 0 2px rgba(49,104,224,.16)' : '';
    }
    var _trig = document.getElementById('repoPickerBtn');
    if (_trig) {
      _trig.style.borderColor = isTeam ? 'rgba(123,60,242,.7)' : '';
      _trig.style.boxShadow = isTeam ? '0 0 0 2px rgba(49,104,224,.16)' : '';
    }
    
    if (!_currentOrgMeta() && (localStorage.getItem('current_org_id') || '')) {
      API.get('/orgs').then(function (orgs) {
        _cacheOrgs(orgs);
        _updateRepoOrgBadge();
      }).catch(function () {});
    }
  }

  function _orgProjectLink(orgId) {
    var _cur = currentRepo() || {};
    var id = String(orgId || _cur.orgId || localStorage.getItem('current_org_id') || '');
    var label = I18N.t('app.repo.org_project') || '组织项目';
    if (!id) return '<span style="color:var(--t2);font-weight:500">' + label + '</span>';
    var safe = id.replace(/\\/g, '\\\\').replace(/'/g, "\\'");
    var title = I18N.t('organizations.workbench.demands.title') || '组织需求';
    return '<a href="javascript:void(0)" onclick="app._openOrgDemandCenter(\'' + safe + '\')" style="color:var(--a);font-weight:600;text-decoration:none" title="' + title + '">' + label + ' ↗</a>';
  }

  
  
  
  function _openOrgDemandCenter(orgId) {
    var _cur = currentRepo() || {};
    var id = String(orgId || _cur.orgId || localStorage.getItem('current_org_id') || '');
    if (!id) return;
    localStorage.setItem('current_org_id', id);
    API.get('/repos/managed').then(function (md) {
      var list = (md && md.repos) || [];
      var orgRepo = list.find(function (r) { return !!r.is_org_repo; });
      if (!orgRepo || !orgRepo.full_name) {
        nav('organizations', id);
        return;
      }
      var parts = String(orgRepo.full_name).split('/');
      var owner = orgRepo.repo_owner || parts[0] || '';
      var name = orgRepo.repo_name || parts[1] || '';
      if (!owner || !name) {
        nav('organizations', id);
        return;
      }
      sessionStorage.setItem('currentRepo', JSON.stringify({
        fullName: orgRepo.full_name, owner: owner, name: name,
        repoKey: orgRepo.repo_key || '', isOrgRepo: true, orgId: id
      }));
      _syncAppPath(owner, name);
      var sel = $('repoSelect');
      if (sel) _selectRepoOption(sel, orgRepo.repo_key, orgRepo.full_name);
      initSidebarRepos();
      _updateRepoOrgBadge();
      nav('tasks');
    }).catch(function () {
      nav('organizations', id);
    });
  }

  function _escOpt(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  
  
  
  
  function _selectRepoOption(sel, repoKey, fullName) {
    if (!sel) return;
    var _rk = String(repoKey || '');
    var _fn = stripRepoPrefix(String(fullName || ''));
    var opts = sel.options || [];
    var i;
    
    if (_rk) {
      for (i = 0; i < opts.length; i++) {
        if (String(opts[i].value) === _rk ||
            (opts[i].getAttribute && opts[i].getAttribute('data-rk') === _rk)) {
          sel.selectedIndex = i;
          _renderRepoPickerList(sel);
          _syncRepoPickerTrigger();
          return;
        }
      }
      
      for (i = 0; i < opts.length; i++) {
        var _or2 = opts[i].getAttribute && opts[i].getAttribute('data-rk');
        if (_or2 && stripRepoPrefix(_or2) === _fn && _or2 === _rk) {
          sel.selectedIndex = i;
          _renderRepoPickerList(sel);
          _syncRepoPickerTrigger();
          return;
        }
      }
    }
    
    for (i = 0; i < opts.length; i++) {
      if (stripRepoPrefix(String(opts[i].value || '')) === _fn && _fn) {
        sel.selectedIndex = i;
        _renderRepoPickerList(sel);
        _syncRepoPickerTrigger();
        return;
      }
    }
    _renderRepoPickerList(sel);
    _syncRepoPickerTrigger();
  }

  
  
  function _syncCurrentRepoKeyFromSelect() {
    try {
      
      
      if (_sidebarReposQuery || (_sidebarProviders && _sidebarProviders.length)) return;
      var sel = $('repoSelect');
      if (!sel || sel.selectedIndex < 0) return;
      var opt = sel.options[sel.selectedIndex];
      var rk = (opt && opt.getAttribute && opt.getAttribute('data-rk')) || '';
      if (!rk || rk.indexOf(':') <= 0) return;
      var cur = currentRepo();
      if (!cur || !cur.fullName) return;
      if (String(cur.repoKey || '') === rk) return;
      if (cur.repoKey && stripRepoPrefix(cur.repoKey) !== stripRepoPrefix(rk)) return; 
      cur.repoKey = rk;
      sessionStorage.setItem('currentRepo', JSON.stringify(cur));
    } catch (e) {}
  }

  
  
  
  
  var _sidebarReposAll = [];
  
  
  
  
  
  
  
  
  
  var _REPO_PIN_LIMIT = 10;  
  var _sidebarReposQuery = '';
  var _sidebarProviders = [];       
  var _repoPickerOpen = false;
  
  
  
  var _orgsReady = false;
  var _sidebarAwaitingOrgs = false;
  
  
  window.addEventListener('grape:langchange', function() {
    try {
      
      
      
      _paintSidebarRepoOptions(true);
    } catch (_) {
      _syncRepoPickerTrigger();
    }
  });
  var _paintSelfHealDone = false;   
  var _sidebarEmptyConfirmed = false; 

  
  
  
  
  var _SB_FILL = (function () {
    var _f = (window.__FEATURES__ && window.__FEATURES__.sidebar_fill) || {};
    function _pick(v, d, lo, hi) {
      var n = parseInt(v, 10);
      if (isNaN(n)) n = d;
      return Math.max(lo, Math.min(hi, n));
    }
    return {
      firstDelayMs: _pick(_f.first_delay_ms, 900, 0, 60000),
      intervalMs: _pick(_f.interval_ms, 1200, 50, 60000),
      maxTries: _pick(_f.max_tries, 4, 1, 10)
    };
  })();

  
  
  function _sidebarRepoMatch(r, q) {
    var fn = (typeof window !== 'undefined') && window.grapeRepoMatchesQuery;
    
    if (typeof fn !== 'function') return true;
    return !!fn(r, q);
  }

  
  
  function _providerOfRepo(r) {
    if (!r) return '';
    var rk = String(r.repo_key || '');
    var i = rk.indexOf(':');
    if (i > 0) return rk.slice(0, i);
    return String(r.provider || '') || 'gitcode';
  }
  function _providersOfRepoList(repos) {
    var seen = [];
    var out = [];
    (repos || []).forEach(function(r) {
      var p = _providerOfRepo(r);
      if (!p || seen.indexOf(p) >= 0) return;
      seen.push(p);
      out.push(p);
    });
    return out;
  }

  function filterSidebarRepos(q) {
    _sidebarReposQuery = String(q || '');
    _updateRepoSearchClear();
    _paintSidebarRepoOptions();
  }

  function _updateRepoSearchClear() {
    var btn = document.getElementById('repoSearchClear');
    if (btn) btn.hidden = !String(_sidebarReposQuery || '').length;
  }

  function clearSidebarRepoSearch(ev) {
    if (ev) ev.stopPropagation();
    _sidebarReposQuery = '';
    var inp = document.getElementById('repoSearch');
    if (inp) {
      inp.value = '';
      try { inp.focus(); } catch (_) {}
    }
    _updateRepoSearchClear();
    _paintSidebarRepoOptions();
  }

  
  
  function _resetSidebarRepoSearch() {
    var hadQuery = !!_sidebarReposQuery;
    var hadProviders = !!(_sidebarProviders && _sidebarProviders.length);
    _sidebarReposQuery = '';
    _sidebarProviders = [];
    var inp = document.getElementById('repoSearch');
    if (inp) inp.value = '';
    if (hadQuery || hadProviders) {
      
      _paintSidebarRepoOptions();
    }
  }

  
  
  
  
  function _scopeSidebarRepos(repos, state) {
    state = state || {};
    if (!state.ready) return null;
    var ctx = state.ctx || _orgContext();
    return _scopedRepoList(repos, ctx);
  }

  
  function _renderSidebarRepoOptions(repos) {
    _sidebarReposAll = (repos || []).slice();
    return _paintSidebarRepoOptions();
  }

  
  
  function _partitionSidebarPinned(repos) {
    var pinned = [];
    var grouped = [];
    (repos || []).forEach(function(r) {
      if (r.is_favorite) pinned.push(r);
      else grouped.push(r);
    });
    pinned.sort(function(a, b) {
      var ta = String(a.favorite_at || ''), tb = String(b.favorite_at || '');
      if (ta !== tb) return ta < tb ? 1 : -1;
      return 0;
    });
    return { pinned: pinned, grouped: grouped };
  }

  function _paintSidebarRepoOptions(skipSelfHeal) {
    var q = String(_sidebarReposQuery || '').trim().toLowerCase();
    var repos = _sidebarReposAll.filter(function(r) { return _sidebarRepoMatch(r, q); });
    
    if (_sidebarProviders && _sidebarProviders.length) {
      repos = repos.filter(function(r) {
        return _sidebarProviders.indexOf(_providerOfRepo(r)) >= 0;
      });
    }
    var sel = $('repoSelect');
    if (!sel) return;
    
    
    var _orgState = { ready: _orgsReady };
    if (_orgsReady) _orgState.ctx = _orgContext();
    var _visible = _scopeSidebarRepos(repos, _orgState);
    if (_visible === null) {
      _sidebarAwaitingOrgs = true;
      return;
    }
    repos = _visible;
    var current = currentRepo();
    
    
    var _splitPinned = _partitionSidebarPinned(repos);
    var pinned = _splitPinned.pinned;
    var grouped = _splitPinned.grouped;
    var _orgProjects = [];
    var normal = [];
    var externalRepos = [];
    grouped.forEach(function(r) {
      var scope = r.repo_scope || (r.org_id ? 'org' : 'personal');
      if (scope === 'org') {
        if (_isOrgRepo(r)) _orgProjects.push(r);
        else normal.push(r);
      } else if (scope === 'external') externalRepos.push(r);
      else normal.push(r);
    });
    var html = '';
    if (pinned.length) {
      html += '<optgroup label="' + _escOpt(I18N.t('app.repo.pinned_group') || '置顶') + '">';
      pinned.forEach(function(r) {
        var _rkPin = r.repo_key || '';
        var _valPin = _rkPin || r.full_name;
        var selected = current &&
          (String(current.repoKey || '') ? String(current.repoKey) === _rkPin
                                         : current.fullName === r.full_name) ? ' selected' : '';
        
        var _isOrgPin = !!(r.is_org_repo || (window._managedRepoFlags && window._managedRepoFlags[r.full_name]));
        var _labelPin;
        if (_isOrgPin) {
          var _ownerPin = String(r.full_name || '').split('/')[0] || '';
          var _orgNamePin = String(r.org_name || '').trim();
          var _prefixPin = _orgNamePin || _ownerPin;
          _labelPin = _prefixPin + ' / ' + (I18N.t('app.repo.org_project') || '组织项目');
        } else {
          _labelPin = r.full_name;
        }
        html += '<option value="' + _escOpt(_valPin) + '"'
          + (_rkPin ? ' data-rk="' + _escOpt(_rkPin) + '"' : '') + selected + '>'
          + _escOpt(_labelPin) + '</option>';
      });
      html += '</optgroup>';
    }
    if (_orgProjects.length) {
      html += '<optgroup label="' + _escOpt(I18N.t('app.repo.org_group') || '组织') + '">';
      _orgProjects.forEach(function(r) {
        var selected = current && current.fullName === r.full_name ? ' selected' : '';
        
        var _owner = String(r.full_name || '').split('/')[0] || '';
        var _orgName = String(r.org_name || '').trim();
        var _prefix = _orgName || _owner;
        var _orgLabel = _prefix + ' / ' + (I18N.t('app.repo.org_project') || '组织项目');
        html += '<option value="' + _escOpt(r.repo_key || r.full_name) + '"'
          + (r.repo_key ? ' data-rk="' + _escOpt(r.repo_key) + '"' : '') + selected + '>'
          + _escOpt(_orgLabel) + '</option>';
      });
      html += '</optgroup>';
    }
    
    
    var groups = {};
    normal.forEach(function(r) {
      var p = _providerOfRepo(r) || 'gitcode';
      (groups[p] = groups[p] || []).push(r);
    });
    var order = (window.__REPO_PLATFORMS__ || []).map(function(x) { return x && x.provider; })
      .filter(function(k) { return k && groups[k]; });
    Object.keys(groups).forEach(function(k) { if (order.indexOf(k) < 0) order.push(k); });
    var _ctxForGroup = _orgContext();
    order.forEach(function(p) {
      var list = groups[p];
      if (!list || !list.length) return;
      var _groupLabel = (_ctxForGroup.isPersonal
        ? (I18N.t('app.repo.personal_group') || '个人仓') + ' / ' : '') + platformLabelOf(p);
      html += '<optgroup label="' + _escOpt(_groupLabel) + '">';
      list.forEach(function(r) {
        
        
        
        var _rkOpt = r.repo_key || '';
        var _valOpt = _rkOpt || r.full_name;
        var selected = current &&
          (String(current.repoKey || '') ? String(current.repoKey) === _rkOpt
                                         : current.fullName === r.full_name) ? ' selected' : '';
        html += '<option value="' + _escOpt(_valOpt) + '"'
          + (_rkOpt ? ' data-rk="' + _escOpt(_rkOpt) + '"' : '') + selected + '>'
          + _escOpt(r.full_name) + '</option>';
      });
      html += '</optgroup>';
    });
    if (externalRepos.length) {
      var _extGroups = {};
      externalRepos.forEach(function(r) {
        var p = _providerOfRepo(r) || 'gitcode';
        (_extGroups[p] = _extGroups[p] || []).push(r);
      });
      Object.keys(_extGroups).forEach(function(p) {
        html += '<optgroup label="' + _escOpt((I18N.t('app.repo.external_group') || '外部协作仓') + ' / ' + platformLabelOf(p)) + '">';
        _extGroups[p].forEach(function(r) {
          var rk = r.repo_key || '';
          html += '<option value="' + _escOpt(rk || r.full_name) + '"'
            + (rk ? ' data-rk="' + _escOpt(rk) + '"' : '')
            + (current && current.fullName === r.full_name ? ' selected' : '') + '>'
            + _escOpt(r.full_name) + '</option>';
        });
        html += '</optgroup>';
      });
    }
    if (!repos.length && (q || (_sidebarProviders && _sidebarProviders.length))) {
      html += '<option value="" disabled>' + _escOpt(I18N.t('app.repo.no_match') || '无匹配仓库') + '</option>';
    }
    html += '<option value="__add__">＋ ' + _escOpt(I18N.t('app.repo.add_new') || '新增仓库托管') + '</option>';
    sel.innerHTML = html;
    sel.onclick = null;
    _syncCurrentRepoKeyFromSelect();
    _renderRepoProviderChips();
    _renderRepoPickerList(sel);
    _syncRepoPickerTrigger();
    _updateRepoSearchClear();

    
    
    
    
    
    try {
      var _realOpts = sel.querySelectorAll('option:not([value="__add__"])').length;
      if (_realOpts === 0 && !skipSelfHeal) {
        if (!_sidebarReposQuery && !(_sidebarProviders && _sidebarProviders.length) && !_paintSelfHealDone) {
          _paintSelfHealDone = true;
          try {
            localStorage.removeItem('repo_member_cache');
            localStorage.removeItem('currentRepo');
            sessionStorage.removeItem('currentRepo');
          } catch (_) {}
          API.get('/repos/managed').then(function (d) {
            var list = (d && d.repos) || [];
            if (!list.length) return;
            _sidebarReposAll = list;
            _paintSidebarRepoOptions();
          }).catch(function () {});
        } else if (window.console && console.warn) {
          
          console.warn('[sidebar] empty repo list', {
            all: (_sidebarReposAll || []).length,
            q: String(_sidebarReposQuery || ''),
            org: String(localStorage.getItem('current_org_id') || '')
          });
        }
      }
    } catch (_) {}
    _updateRepoOrgBadge();
    
    var _repoViews = ['dash', 'pipe', 'vod', 'issue', 'coding', 'qa', 'sre', 'chat', 'knowledge', 'skills'];
    if (_isOrgRepo(current) && _repoViews.indexOf(window._currentView || '') >= 0) {
      var _rt = $('repoTitle');
      if (_rt) _rt.innerHTML = _orgProjectLink(current.orgId);
    }
  }

  
  function _bindRepoChipScroll(wrap) {
    if (!wrap || wrap._chipScrollBound) return;
    wrap._chipScrollBound = true;
    wrap.addEventListener('wheel', function(ev) {
      if (wrap.scrollWidth <= wrap.clientWidth + 1) return;
      if (Math.abs(ev.deltaY) <= Math.abs(ev.deltaX)) return;
      wrap.scrollLeft += ev.deltaY;
      ev.preventDefault();
    }, { passive: false });
    var dragging = false, moved = false, startX = 0, startLeft = 0, suppress = false;
    wrap.addEventListener('pointerdown', function(ev) {
      if (ev.pointerType === 'touch' || ev.button !== 0) return;
      if (wrap.scrollWidth <= wrap.clientWidth + 1) return;
      dragging = true; moved = false; startX = ev.clientX; startLeft = wrap.scrollLeft;
    });
    wrap.addEventListener('pointermove', function(ev) {
      if (!dragging) return;
      var dx = ev.clientX - startX;
      var passed = UI_DRAG_THRESHOLD_PX === null ? dx !== 0 : Math.abs(dx) > UI_DRAG_THRESHOLD_PX;
      if (passed) { moved = true; wrap.classList.add('is-dragging'); }
      if (!moved) return;
      wrap.scrollLeft = startLeft - dx;
      ev.preventDefault();
    });
    function endDrag() {
      if (!dragging) return;
      dragging = false;
      wrap.classList.remove('is-dragging');
      if (moved) { suppress = true; setTimeout(function() { suppress = false; }, 0); }
      moved = false;
    }
    wrap.addEventListener('pointerup', endDrag);
    wrap.addEventListener('pointercancel', endDrag);
    wrap.addEventListener('pointerleave', endDrag);
    wrap.addEventListener('click', function(ev) {
      if (!suppress) return;
      suppress = false;
      ev.preventDefault();
      ev.stopPropagation();
    }, true);
  }

  function _renderRepoProviderChips() {
    var wrap = $('repoProviderChips');
    if (!wrap) return;
    _bindRepoChipScroll(wrap);
    
    
    
    var pool = _scopeSidebarRepos(_sidebarReposAll, {
      ready: _orgsReady,
      ctx: _orgsReady ? _orgContext() : null
    });
    if (pool === null) { wrap.hidden = true; wrap.innerHTML = ''; return; }
    var present = _providersOfRepoList(pool);
    if (!present.length) { wrap.hidden = true; wrap.innerHTML = ''; return; }
    var order = (window.__REPO_PLATFORMS__ || [])
      .map(function(x) { return x && x.provider; })
      .filter(function(k) { return k && present.indexOf(k) >= 0; });
    present.forEach(function(p) { if (order.indexOf(p) < 0) order.push(p); });
    var allOn = !(_sidebarProviders && _sidebarProviders.length);
    var html = '<button type="button" class="sb-repochip' + (allOn ? ' on' : '')
      + '" aria-pressed="' + (allOn ? 'true' : 'false') + '" onclick="app.clearRepoProviders(event)">'
      + _escOpt(I18N.t('app.repo.provider_all') || '全部') + '</button>';
    order.forEach(function(p) {
      var on = _sidebarProviders.indexOf(p) >= 0;
      var icon = (typeof window.platformIcon === 'function') ? window.platformIcon(p, 12) : '';
      html += '<button type="button" class="sb-repochip' + (on ? ' on' : '')
        + '" aria-pressed="' + (on ? 'true' : 'false') + '" data-provider="' + _escOpt(p) + '" onclick="app.toggleRepoProvider(this.dataset.provider, event)">'
        + (icon ? '<span class="sb-repochip-icon">' + icon + '</span>' : '')
        + _escOpt(platformLabelOf(p)) + '</button>';
    });
    wrap.innerHTML = html;
    wrap.hidden = false;
  }

  function _providerOfValue(val) {
    var s = String(val || '');
    var i = s.indexOf(':');
    return i > 0 ? s.slice(0, i) : 'gitcode';
  }

  function _repoIconOfValue(val, size) {
    return (typeof window.platformIcon === 'function')
      ? window.platformIcon(_providerOfValue(val), size || 13) : '';
  }

  
  var _REPO_SWAP_ICON = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none"'
    + ' stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    + '<path d="m17 2 4 4-4 4M3 11v-1a4 4 0 0 1 4-4h14M7 22l-4-4 4-4m14-1v1a4 4 0 0 1-4 4H3"/></svg>';

  
  function _repoOfOptionValue(val) {
    var v = String(val || '');
    if (!v) return null;
    var all = _sidebarReposAll || [];
    for (var i = 0; i < all.length; i++) {
      var r = all[i];
      if (!r) continue;
      if (String(r.repo_key || '') === v || String(r.full_name || '') === v) return r;
    }
    return null;
  }

  function _renderRepoPickerList(sel) {
    var list = $('repoPickerList');
    if (!list || !sel) return;
    var openTitle = I18N.t('app.repo.open_on_platform') || '在平台打开';
    var html = '';
    function optHtml(o) {
      var v = String(o.value == null ? '' : o.value);
      var text = String(o.textContent == null ? '' : o.textContent);
      var _slash = text.lastIndexOf('/');
      var shortText = _slash >= 0 ? text.slice(_slash + 1).trim() : text;
      if (v === '') {
        return text ? '<div class="sb-repoopt-empty">' + _escOpt(text) + '</div>' : '';
      }
      
      if (v === '__add__') return '';
      var rec = _repoOfOptionValue(v);
      
      var recProv = rec ? _providerOfRepo(rec) : '';
      var hrefVal = (v.indexOf(':') > 0 || !recProv) ? v : (recProv + ':' + v);
      var openUrl = (rec && (rec.web_url || rec.webUrl)) || _vcsUrl(hrefVal, '');
      var icon = _repoIconOfValue(v, 17);
      
      var pinHtml = '';
      if (rec && rec.repo_key) {
        var fav = !!rec.is_favorite;
        var pinTitle = fav ? (I18N.t('app.repo.unpin') || '取消置顶')
                           : (I18N.t('app.repo.pin') || '置顶');
        pinHtml = '<button type="button" class="sb-repoopt-pin' + (fav ? ' on' : '')
          + '" data-rk="' + _escOpt(rec.repo_key) + '"'
          + ' title="' + _escOpt(pinTitle) + '" aria-label="' + _escOpt(pinTitle) + '"'
          + ' aria-pressed="' + (fav ? 'true' : 'false') + '"'
          + ' onclick="app.toggleRepoPin(this.dataset.rk, event)">'
          + '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.4l2.62 5.31 5.86.85-4.24 4.13 1 5.84L12 16.78l-5.24 2.75 1-5.84L3.52 9.56l5.86-.85z"/></svg></button>';
      }
      return '<div class="sb-repoopt-row' + (o.selected ? ' is-selected' : '') + '">'
        + '<button type="button" class="sb-repoopt" data-val="' + _escOpt(v)
        + '" title="' + _escOpt(text) + '" onclick="app.pickSidebarRepo(this.dataset.val)">'
        + (icon ? '<span class="sb-repoopt-icon">' + icon + '</span>' : '')
+ '<span class="sb-repoopt-text">' + _escOpt(shortText) + '</span></button>'
        + '<a class="sb-repoopt-open" href="' + _escOpt(openUrl) + '"'
        + ' target="_blank" rel="noopener" title="' + _escOpt(openTitle)
        + '" aria-label="' + _escOpt(openTitle) + '">'
        + '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>'
        + '<path d="M15 3h6v6"/><path d="M10 14 21 3"/></svg></a>'
        + pinHtml + '</div>';
    }
    Array.prototype.forEach.call(sel.children || [], function(child) {
      
      if (child.tagName === 'OPTGROUP') {
        Array.prototype.forEach.call(child.children || [], function(o) { html += optHtml(o); });
      } else if (child.tagName === 'OPTION') {
        html += optHtml(child);
      }
    });
    if (!html) {
      html = '<div class="sb-repoopt-empty">'
        + _escOpt(I18N.t('app.repo.no_match') || '无匹配仓库') + '</div>';
    }
    list.innerHTML = html;
  }

  
  
  
  function _syncRepoPickerTrigger() {
    var sel = $('repoSelect');
    var label = $('repoPickerLabel');
    if (!label) return;
    var cur = null;
    try { cur = currentRepo(); } catch (_) {}
    
    
    if (cur && !_repoInScope(cur)) cur = null;
    var want = cur ? String(cur.repoKey || cur.fullName || '') : '';
    var wantBare = cur ? stripRepoPrefix(String(cur.fullName || cur.repoKey || '')) : '';
    var text = '';
    if (sel && want && sel.options) {
      var i;
      for (i = 0; i < sel.options.length; i++) {
        var o = sel.options[i];
        var v = String(o.value == null ? '' : o.value);
        var rk = (o.getAttribute && o.getAttribute('data-rk')) || '';
        if (v && (v === want || rk === want)) { text = String(o.textContent || ''); break; }
      }
      if (!text && wantBare) {
        for (i = 0; i < sel.options.length; i++) {
          var o2 = sel.options[i];
          var v2 = String(o2.value == null ? '' : o2.value);
          if (v2 && stripRepoPrefix(v2) === wantBare) { text = String(o2.textContent || ''); break; }
        }
      }
    }
    if (!text && cur && (cur.fullName || cur.repoKey)) text = String(cur.fullName || cur.repoKey);
    
    
    if (!text && cur && sel && sel.selectedIndex >= 0 && sel.options[sel.selectedIndex]) {
      var selOpt = sel.options[sel.selectedIndex];
      if (String(selOpt.value == null ? '' : selOpt.value) !== '') text = String(selOpt.textContent || '');
    }
    if (text) {
      var shown = text;
      var slash = shown.lastIndexOf('/');
      if (slash >= 0) shown = shown.slice(slash + 1).trim() || shown;
      label.textContent = shown;
      label.setAttribute('title', text);
      label.classList.remove('is-placeholder');
    } else {
      label.textContent = I18N.t('app.repo.select') || '选择仓库...';
      label.removeAttribute('title');
      label.classList.add('is-placeholder');
    }
    
    var iconEl = $('repoPickerIcon');
    if (iconEl) iconEl.innerHTML = (want && _repoIconOfValue(want, 17)) || _REPO_SWAP_ICON;
  }

  
  
  function _repoPanelMetric(name) {
    var panel = $('repoPickerPanel');
    if (!panel || !window.getComputedStyle) return 0;
    var v = window.getComputedStyle(panel).getPropertyValue(name);
    var n = parseFloat(v);
    return isFinite(n) ? n : 0;
  }

  function _placeRepoPicker() {
    var panel = $('repoPickerPanel');
    var btn = $('repoPickerBtn');
    if (!panel || !btn || panel.hidden) return;
    var r = btn.getBoundingClientRect();
    var vw = window.innerWidth || 1024;
    var vh = window.innerHeight || 768;
    var minW = _repoPanelMetric('--rp-min-w');
    var capH = _repoPanelMetric('--rp-max-h');
    var edge = _repoPanelMetric('--rp-edge');
    var gap = _repoPanelMetric('--rp-gap');
    if (!minW || !capH || !edge || !gap) return;   
    
    var width = Math.min(Math.max(r.width, minW), vw - edge * 2);
    var maxH = Math.min(capH, vh - edge * 2);
    var left = Math.max(edge, Math.min(r.left, vw - width - edge));
    var top = r.bottom + gap;
    if (top + maxH > vh - edge) top = Math.max(edge, r.top - maxH - gap);
    panel.style.left = Math.round(left) + 'px';
    panel.style.top = Math.round(top) + 'px';
    panel.style.width = Math.round(width) + 'px';
    panel.style.maxHeight = Math.round(maxH) + 'px';
  }

  function _onRepoPickerDoc(ev) {
    var panel = $('repoPickerPanel');
    var btn = $('repoPickerBtn');
    if (!panel || panel.hidden) return;
    if ((panel.contains && panel.contains(ev.target))
      || (btn && btn.contains && btn.contains(ev.target))) return;
    closeRepoPicker();
  }

  
  function _onRepoPickerKey(ev) {
    if (!ev || ev.key !== 'Escape' || !_repoPickerOpen) return;
    closeRepoPicker();
    var btn = $('repoPickerBtn');
    if (btn) { try { btn.focus(); } catch (_) {} }
  }

  function closeRepoPicker() {
    _repoPickerOpen = false;
    var panel = $('repoPickerPanel');
    if (panel) panel.hidden = true;
    var btn = $('repoPickerBtn');
    if (btn) btn.setAttribute('aria-expanded', 'false');
    document.removeEventListener('click', _onRepoPickerDoc, false);
    document.removeEventListener('keydown', _onRepoPickerKey, false);
    window.removeEventListener('resize', _placeRepoPicker);
    window.removeEventListener('scroll', _placeRepoPicker, true);
  }

  function toggleRepoPicker(ev) {
    if (ev) ev.stopPropagation();
    var panel = $('repoPickerPanel');
    if (!panel) return;
    if (_repoPickerOpen) { closeRepoPicker(); return; }
    _repoPickerOpen = true;
    panel.hidden = false;
    _syncRepoPickerTrigger();
    _placeRepoPicker();
    var inp = $('repoSearch');
    if (inp) {
      inp.value = _sidebarReposQuery || '';
      setTimeout(function() { try { inp.focus(); } catch (_) {} }, 0);
    }
    _updateRepoSearchClear();
    document.addEventListener('click', _onRepoPickerDoc, false);
    document.addEventListener('keydown', _onRepoPickerKey, false);
    window.addEventListener('resize', _placeRepoPicker);
    window.addEventListener('scroll', _placeRepoPicker, true);
    var btn = $('repoPickerBtn');
    if (btn) btn.setAttribute('aria-expanded', 'true');
  }

  function pickSidebarRepo(val) {
    closeRepoPicker();
    if (!val) return;
    switchRepo(val);
  }

  function toggleRepoProvider(p, ev) {
    if (ev) ev.stopPropagation();
    if (!p) return;
    var i = _sidebarProviders.indexOf(p);
    if (i >= 0) _sidebarProviders.splice(i, 1);
    else _sidebarProviders.push(p);
    _paintSidebarRepoOptions();
  }

  function clearRepoProviders(ev) {
    if (ev) ev.stopPropagation();
    if (!_sidebarProviders.length) return;
    _sidebarProviders = [];
    _paintSidebarRepoOptions();
  }

  
  
  function toggleRepoPin(rk, ev) {
    if (ev) ev.stopPropagation();
    rk = String(rk || '');
    if (!rk) return;
    var repo = null;
    var all = _sidebarReposAll || [];
    for (var i = 0; i < all.length; i++) {
      if (all[i] && String(all[i].repo_key || '') === rk) { repo = all[i]; break; }
    }
    if (!repo) return;
    var next = !repo.is_favorite;
    if (next) {
      var favCount = 0;
      for (var j = 0; j < all.length; j++) {
        if (all[j] && all[j].is_favorite) favCount += 1;
      }
      if (favCount >= _REPO_PIN_LIMIT) {
        showToast(I18N.t('app.repo.pin_limit', { limit: _REPO_PIN_LIMIT })
          || ('置顶已达上限 ' + _REPO_PIN_LIMIT + ' 个'));
        return;
      }
    }
    var url = '/repos/favorite?repo_key=' + encodeURIComponent(rk);
    var req = next ? API.put(url) : API.del(url);
    req.then(function (d) {
      repo.is_favorite = (d && typeof d.is_favorite !== 'undefined') ? !!d.is_favorite : next;
      repo.favorite_at = (repo.is_favorite && d && d.favorite_at) || '';
      _paintSidebarRepoOptions();
    }).catch(function (e) {
      showToast((I18N.t('app.repo.pin_failed') || '置顶操作失败') + ': ' + errMsg(e));
    });
  }

  
  
  function _appPathCtx() {
    try {
      
      if (/^\/(?:en\/)?app\/permissions\/(?:org|personal)(?:\/(?:roles|members))?\/?$/.test(window.location.pathname || '')) return null;
      const dl = window.GrapeDeepLink;
      return (dl && dl.parseAppPath) ? dl.parseAppPath(window.location.pathname || '') : null;
    } catch (e) { return null; }
  }

  function _setCurrentRepoFromDeeplink(repo) {
    try {
      const owner = repo.owner || String(repo.full_name || '').split('/')[0] || '';
      const name = repo.name || String(repo.full_name || '').split('/')[1] || '';
      const _rawFull = String(repo.full_name || '');
      const _bareFull = stripRepoPrefix(_rawFull) || (stripRepoPrefix(owner) + '/' + name);
      
      const _ownerBare = (name && _bareFull.length > name.length + 1) &&
        _bareFull.slice(-(name.length + 1)) === '/' + name
        ? _bareFull.slice(0, -(name.length + 1))
        : stripRepoPrefix(owner);
      const state = {
        fullName: _bareFull,
        owner: _ownerBare,
        name: name,
        repoKey: repo.repo_key || ''
      };
      
      const orgId = String(repo.org_id || repo.orgId || '');
      if (orgId) state.orgId = orgId;
      if (repo.is_org_repo !== undefined || repo.isOrgRepo !== undefined) {
        state.isOrgRepo = !!(repo.is_org_repo || repo.isOrgRepo);
      }
      sessionStorage.setItem('currentRepo', JSON.stringify(state));
      if (orgId) localStorage.setItem('current_org_id', orgId);
    } catch (e) {}
    
    
    _updateTbOrgName();
    initSidebarRepos();
  }

  
  
  function _applyAppPathRepo() {
    const ctx = _appPathCtx();
    if (!ctx) return Promise.resolve(false);
    const cur = currentRepo();
    if (cur && window.GrapeDeepLink.sameRepo(cur.fullName, ctx.full)) {
      
      
      if (cur.orgId) {
        try { localStorage.setItem('current_org_id', String(cur.orgId)); } catch (e) {}
      }
      return Promise.resolve(true);
    }

    function pick(list) {
      
      
      const matches = (list || []).filter(function (r0) {
        const f0 = (r0 && (r0.full_name || ((r0.owner || '') + '/' + (r0.name || '')))) || '';
        return window.GrapeDeepLink.sameRepo(f0, ctx.full);
      });
      const keptRk = String((currentRepo() || {}).repoKey || '');
      matches.sort(function (a, b) {
        const ra = String(a.repo_key || ''), rb = String(b.repo_key || '');
        const ma = keptRk && ra === keptRk ? 0 : (ra.indexOf('gitcode:') === 0 ? 1 : 2);
        const mb = keptRk && rb === keptRk ? 0 : (rb.indexOf('gitcode:') === 0 ? 1 : 2);
        return ma - mb;
      });
      for (let i = 0; i < matches.length; i++) {
        const r = matches[i] || {};
        const full = r.full_name || ((r.owner || '') + '/' + (r.name || ''));
        {
          _setCurrentRepoFromDeeplink({
            full_name: full, owner: r.owner, name: r.name, repo_key: r.repo_key,
            org_id: r.org_id, orgId: r.orgId, is_org_repo: r.is_org_repo, isOrgRepo: r.isOrgRepo,
            org_name: r.org_name
          });
          return true;
        }
      }
      return false;
    }

    
    let cachedHit = false;
    try {
      const c = JSON.parse(localStorage.getItem(REPO_CACHE_KEY) || 'null');
      cachedHit = pick(c && c.repos);
    } catch (e) {}

    return API.get('/repos/member').then(function (d) {
      if (pick((d && d.repos) || [])) return true;
      if (cachedHit) {
        
        try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
      }
      
      
      
      
      try {
        if (window.history && window.history.replaceState) {
          window.history.replaceState(window.history.state, '',
            (ctx.prefix || '') + '/' + (window.location.search || ''));
        }
      } catch (e) {}
      showToast(I18N.t('app.deeplink.repo_not_found') ||
                '无法通过该链接进入：仓库不存在、未托管或你没有权限', '', 6000);
      return false;
    }).catch(function () { return cachedHit; });
  }

  
  

  
  
  
  function _ensureViewFn(name, cb, tries) {
    tries = tries || 0
    if (typeof window[name] === 'function') { cb(); return; }
    if (tries >= 40) {
      const pc = document.getElementById('pageContent');
      if (pc) pc.innerHTML = '<div class="error">' + (I18N.t('common.load_failed') || '加载失败') +
        '（' + name + '）</div>';
      return;
    }
    setTimeout(function () { _ensureViewFn(name, cb, tries + 1); }, 100);
  }

  function _bootRestore() {
    
    
    
    _fetchOrgs().then(function () { _bootRestoreInner(); })
      .catch(function () { _bootRestoreInner(); });
  }

  function _bootRestoreInner() {
    var _ctx0 = _appPathCtx();
    
    
    
    if (!_hasVcsBinding()) {
      try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
      goToRepos();
      return;
    }
    _applyAppPathRepo().then(function (hit) {
      const h = window.location.hash || '';
      if (hit && h.length <= 1) { nav(_defaultView()); return; }
      
      
      
      if (_ctx0 && !hit && !currentRepo()) {
        setTimeout(function () {
          _applyAppPathRepo().then(function (hit2) {
            if (hit2) {
              const h2 = window.location.hash || '';
              if (h2.length <= 1) { nav(_defaultView()); return; }
            }
            _restoreNavAfterLogin();
            _resumeScenePollAfterLogin();
          });
        }, 400);
        return;
      }
      _restoreNavAfterLogin();
      _resumeScenePollAfterLogin();
    });
  }

  
  
  
  function _syncAppPath(owner, name) {
    try {
      const dl = window.GrapeDeepLink;
      if (!dl || !dl.buildAppPath) return;
      const cur = currentRepo();
      if (cur && cur.fullName) {
        const parts = String(cur.fullName).split('/');
        if (parts.length === 2 && parts[0] && parts[1]) {
          owner = parts[0];
          name = parts[1];
        }
      }
      const target = dl.buildAppPath(owner, name, _appPathPrefix());
      if ((window.location.pathname || '') === target) return;
      window.history.replaceState(window.history.state, '', target + (window.location.hash || ''));
    } catch (e) {}
  }

  function _appPathPrefix() {
    try { return /^\/en(\/|$)/.test(window.location.pathname || '') ? '/en' : ''; } catch (e) { return ''; }
  }

  
  
  function _syncAppPathToRoot() {
    try {
      if (!_appPathCtx()) return;
      const rootPath = _appPathPrefix() + '/';
      const next = rootPath + (window.location.hash || '');
      if ((window.location.pathname || '') === rootPath && !window.location.hash) return;
      window.history.replaceState(window.history.state, '', next);
    } catch (e) {}
  }

  
  
  
  
  function _clearSensitiveModals() {
    
    closeModal();
    closeConfirm();
    
    
    var panelIds = ['addDeviceCredArea', 'addDeviceDevArea', 'aiDevspacePanel'];
    for (var i = 0; i < panelIds.length; i++) {
      var panel = document.getElementById(panelIds[i]);
      if (panel) { panel.innerHTML = ''; panel.style.display = 'none'; }
    }
    
    
    var modalIds = ['sreAddDeviceOverlay', 'addDeviceOverlay'];
    for (var j = 0; j < modalIds.length; j++) {
      var modal = document.getElementById(modalIds[j]);
      if (modal) modal.remove();
    }
    var credModals = document.querySelectorAll('[id^="credModal_"]');
    for (var k = 0; k < credModals.length; k++) { credModals[k].remove(); }
    
    
    
    var overlays = document.querySelectorAll('body > div');
    for (var m = 0; m < overlays.length; m++) {
      var node = overlays[m];
      var pos = (node.style && node.style.position) || '';
      var z = parseInt((node.style && node.style.zIndex) || '', 10);
      if (pos === 'fixed' && !isNaN(z) && z >= 1000 && z < 9000) { node.remove(); }
    }
  }

  function showLogin() {
    
    
    _clearSensitiveModals();
    
    
    
    try { window.__grapeLoginShown = true; } catch (e) {}
    document.documentElement.removeAttribute('data-logged-in');
    $('loginView').classList.remove('hid');
    $('sidebar').style.display = 'none';
    $('mainView').style.display = 'none';
    
    
    
    
    
    
    if (_refreshTimer) { clearInterval(_refreshTimer); _refreshTimer = null; }
    
    if (typeof stopPipePolling === 'function') stopPipePolling();
    
    
    if (typeof _stopScenePoll === 'function') _stopScenePoll();
    
    window._currentView = '';
    renderOAuthButtons();
    
    setTimeout(function(){var el=$('loginUser');if(el)el.focus()},100);
  }

function loadAgentTypes() {
  fetch('/api/agents/types').then(r => r.json()).then(d => {
    (d.types || []).forEach(t => { _AGENT_TYPES[t.agent_type] = t; });
  }).catch(() => {});
}



function loadEngineMeta() {
  fetch('/api/engines/meta').then(r => r.json()).then(d => {
    const metas = d.engines || [];
    window._ENGINE_META = metas;
    window._ENGINE_DOT = {};
    metas.forEach(m => { window._ENGINE_DOT[m.canonical] = (m.display && m.display.dot_color) || ''; });
  }).catch(() => {});
}

  function showApp() {
    document.documentElement.setAttribute('data-logged-in', '1');
    
    
    try { window.__grapeLoginShown = false; } catch (e) {}
    $('loginView').classList.add('hid');
    
    
    
    
    $('sidebar').style.display = '';
    $('mainView').style.display = '';
    
    
    _fetchOrgs().then(function(orgs) {
      if (!localStorage.getItem('current_org_id') && orgs && orgs.length) {
        var _pid = _personalOrgId(orgs);
        if (_pid) localStorage.setItem('current_org_id', _pid);
      }
      _updateTbOrgName();
    }).catch(function() {});
    
    
    initSidebarRepos();
    
    
    
    
    window._currentView = '';
    $('pageContent').innerHTML = wbTinyLoadingHtml(I18N.t('common.loading'));
    loadAgentTypes();
    loadEngineMeta();
    
    Promise.all([loadProfile(), _loadVcsCatalog()]).then(() => {
      _bootRestore();
    }).catch(() => {
      _bootRestore();  
    });
  }

  function _loadVcsCatalog() {
    if (typeof window.platformSetCatalog !== 'function') return Promise.resolve([]);
    return API.get('/settings/vcs/platforms').then(function(d) {
      var platforms = (d && d.platforms) || [];
      window.platformSetCatalog(platforms);
      return platforms;
    }).catch(function(err) {
      
      if (typeof console !== 'undefined' && console.warn) console.warn('[vcs-catalog] load failed', err);
      return [];
    });
  }

  
  
  
  
  
  
  
  
  var _profileLoadedOk = false;
  
  
  var _linksLoadedAt = 0;

  function _hasVcsBinding() {
    
    
    
    var _links = window.__repoPlatformLinks;
    if (_links && (_links.source === 'table' || _links.source === 'identities')) {
      
      
      
      if (_links.has_any) return true;
      return ((_links.credential_broken || []).length
              || Object.keys(_links.credential_error || {}).length) > 0;
    }
    
    
    
    return false;
  }

  
  
  function _restoreNavAfterLogin() {
    
    if (window.__PERM_TAB) {
      nav('permissions', window.__PERM_TAB);
      try { window.history.replaceState(null, '', window.location.pathname + (window.location.search || '')); } catch (_) {}
      return;
    }
    
    
    
    if (window._currentView && window._currentView !== '') {
      var _pc0 = document.getElementById('pageContent');
      var _onlyLoading = _pc0 && _pc0.children.length === 1 && _pc0.children[0].classList &&
        _pc0.children[0].classList.contains('loading');
      if (!_onlyLoading) return;
      window._currentView = '';
    }

    const hash = window.location.hash;
    const user = JSON.parse(localStorage.getItem('user') || '{}');
    const bindings = user.bindings || [];
    const noRepoViews = NO_REPO_VIEWS;

    if (hash && hash.length > 1) {
      
      
      
      
      
      const parts = hash.substring(1).split('/');
      const view = parts[0];
      const param = parts[1] ? decodeURIComponent(parts[1]) : undefined;
      
      const hashSeq = parts[2] ? decodeURIComponent(parts[2]) : undefined;
      const hashOpts = hashSeq ? { seq: hashSeq } : undefined;
      
      
      
      
      if (!_hasVcsBinding() && !noRepoViews.includes(view) && _profileLoadedOk) {
        goToRepos();
      } else if (noRepoViews.includes(view) || currentRepo()) {
        
        
        
        
        
        
        
        if (_hasVcsBinding() && AUTO_DEFAULT_REPO_VIEWS.indexOf(view) >= 0 && !currentRepo()) {
          ensureCurrentRepo().then(function () { nav(view, param, hashOpts); })
            .catch(function () { nav(view, param, hashOpts); });
        } else {
          nav(view, param, hashOpts);
        }
      } else {
        
        
        nav(view, param, hashOpts);
      }
    } else if (_appPathCtx() && !currentRepo()) {
      
      nav(_defaultView());
    } else if (_hasVcsBinding()) {
      
      loadRepos();
    } else if (!_hasVcsBinding()) {
      
      
      try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
      goToRepos();
    } else if (currentRepo()) {
      
      nav(_defaultView());
    } else {
      
    }
  }

  
  
  
  function _resumeScenePollAfterLogin() {
    if (window._currentView === 'tasks' && typeof _startScenePoll === 'function') _startScenePoll();
  }

  
  
  function refreshRepoLinks() {
    return API.get('/auth/platform-links').then(function(d) {
      window.__repoPlatformLinks = d || null;
      _linksLoadedAt = Date.now();
      
      try {
        var u = JSON.parse(localStorage.getItem('user') || '{}');
        u.repo_platform_links = d || null;
        localStorage.setItem('user', JSON.stringify(u));
      } catch (e) {}
      return d || null;
    }).catch(function() { return null; });
  }

  

  function _showBindBannerIfNeeded() {
    
  }

  function loadProfile() {
    return API.get('/auth/profile').then(d => {
      const displayName = d.nickname || d.username || 'User';
      $('userName').textContent = displayName;
      $('userAvatar').textContent = (displayName || 'U')[0].toUpperCase();
      
      
      try { _syncUserRoleByCapability(currentRepo() || {}, 'Member'); } catch (e) {}
      
      var _tbAvatar = $('tbUserAvatar'); if (_tbAvatar) _tbAvatar.textContent = (displayName || 'U')[0].toUpperCase();
      var _tbName = $('tbUserName'); if (_tbName) _tbName.textContent = displayName;
      localStorage.setItem('user', JSON.stringify(d));
      _profileLoadedOk = true;
      
      
      window.__repoPlatformLinks = d.repo_platform_links || null;
      _linksLoadedAt = Date.now();
      
      const welcomeEl = document.getElementById('welcomeUser');
      if (welcomeEl) welcomeEl.textContent = displayName;
      
      _loadOrgSelect();
      
      _updateTbOrgName();
      
      _checkOAuthCompletion(d);
    }).catch(() => {});
  }

  
  
  function _syncUserRoleByCapability(repo, fallbackRole) {
    var el = $('userRole');
    if (!el) return;
    var apply = function (isAdmin) {
      el.textContent = isAdmin ? I18N.t('dashboard.admin') : I18N.t('dashboard.member');
    };
    var applyRole = function (role) {
      if (role === 'owner') el.textContent = I18N.t('dashboard.owner') || '组织所有者';
      else apply(role === 'admin');
    };
    var fallbackOrgRole = function () {
      API.get('/orgs').then(function (data) {
        var list = Array.isArray(data) ? data : ((data && data.items) || []);
        var org = list.find(function (o) { return String(o.id) === String(orgId); });
        if (!org && list.length === 1) org = list[0];
        if (org && org.role) applyRole(String(org.role));
        else apply(fallbackRole === 'Maintainer');
      }).catch(function () { apply(fallbackRole === 'Maintainer'); });
    };
    var r = repo || {};
    var orgId = '';
    try {
      var _oc = (typeof _orgContext === 'function') ? _orgContext() : null;
      if (_oc && _oc.id) orgId = String(_oc.id);
    } catch (e) {}
    if (!orgId) orgId = String(
      r.orgId || (window._managedRepoOrgMap && window._managedRepoOrgMap[r.fullName])
      || localStorage.getItem('current_org_id') || ''
    );
    if (!orgId) { el.textContent = I18N.t('dashboard.member'); return; }
    
    
    fallbackOrgRole();
  }

  function _loadOrgSelect() {
    var sel = document.getElementById('orgSelect');
    if (!sel) return;
    API.get('/orgs').then(function(orgs) {
      if (!orgs || orgs.length === 0) {
        sel.innerHTML = I18N.t("organizations.no_orgs");
        return;
      }
      var html = '';
      var currentId = localStorage.getItem('current_org_id') || '';
      var found = false;
      orgs.forEach(function(o) {
        var selAttr = '';
        if (String(o.id) === String(currentId)) { selAttr = ' selected'; found = true; }
        var label = o.name + (o.is_personal ? '（默认）' : '') + ' · ' + o.role;
        html += '<option value="' + o.id + '"' + selAttr + '>' + label + '</option>';
      });
      
      if (!found) {
        var personal = orgs.find(function(o) { return o.is_personal; });
        if (personal) {
          localStorage.setItem('current_org_id', personal.id);
          html = html.replace('value="' + personal.id + '"', 'value="' + personal.id + '" selected');
        }
      }
      sel.innerHTML = html;
    }).catch(function(e) {
      
      setTimeout(function() {
        API.get('/orgs').then(function(orgs) {
          if (!orgs || orgs.length === 0) {
            sel.innerHTML = '<option value="">无组织</option>';
            return;
          }
          var html2 = '';
          var currentId2 = localStorage.getItem('current_org_id') || '';
          var found2 = false;
          orgs.forEach(function(o) {
            var selAttr2 = '';
            if (String(o.id) === String(currentId2)) { selAttr2 = ' selected'; found2 = true; }
            html2 += '<option value="' + o.id + '"' + selAttr2 + '>' + o.name + (o.is_personal ? '（默认）' : '') + ' · ' + o.role + '</option>';
          });
          if (!found2) {
            var personal2 = orgs.find(function(o) { return o.is_personal; });
            if (personal2) {
              localStorage.setItem('current_org_id', personal2.id);
              html2 = html2.replace('value="' + personal2.id + '"', 'value="' + personal2.id + '" selected');
            }
          }
          sel.innerHTML = html2;
        }).catch(function() {
          sel.innerHTML = I18N.t("organizations.loading");
        });
      }, 500);
    });
  }

  
  
  
  function _openOrgManagement(orgId) {
    var id = String(orgId || '');
    if (!id) return;
    var prev = '';
    try { prev = localStorage.getItem('current_org_id') || ''; } catch (e) {}
    
    
    if (prev && prev !== id) {
      try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
    }
    try { localStorage.setItem('current_org_id', id); } catch (e) {}
    _updateTbOrgName();
    nav('organizations', id);
  }

  
  
  
  
  
  
  
  function _positionTbMenu(menu, btn) {
    if (!menu || !btn) return;
    var r = btn.getBoundingClientRect();
    var host = menu.closest('.tb') || menu.parentElement || document.body;
    var h = host.getBoundingClientRect();
    var vw = document.documentElement.clientWidth || window.innerWidth;
    var w = menu.offsetWidth || 320;
    var left = Math.max(8, Math.min(r.left, vw - w - 8));
    menu.style.right = 'auto';
    menu.style.left = (left - h.left) + 'px';
    menu.style.top = (r.bottom - h.top + 6) + 'px';
  }

  function _toggleOrgDropdown() {
    var menu = document.getElementById('tbOrgMenu');
    if (!menu) return;
    if (menu.style.display === 'none' || !menu.style.display) {
      _loadTbOrgs();
      menu.style.display = 'block';
      _positionTbMenu(menu, document.getElementById('tbOrgBtn'));
      $('tbOrgBtn').setAttribute('aria-expanded', 'true');
      document.addEventListener('keydown', _closeOrgDropdownOnEscape);
      setTimeout(function() {
        if (menu.style.display !== 'none') document.addEventListener('click', _closeOrgDropdownOnOutside);
      }, 0);
    } else {
      _closeOrgDropdown();
    }
  }
  window.addEventListener('resize', function() {
    var menu = document.getElementById('tbOrgMenu');
    if (menu && menu.style.display === 'block') {
      _positionTbMenu(menu, document.getElementById('tbOrgBtn'));
    }
  });
  function _closeOrgDropdown() {
    var btn = $('tbOrgBtn');
    var menu = $('tbOrgMenu');
    if (menu) menu.style.display = 'none';
    if (btn) btn.setAttribute('aria-expanded', 'false');
    document.removeEventListener('click', _closeOrgDropdownOnOutside);
    document.removeEventListener('keydown', _closeOrgDropdownOnEscape);
  }
  function _closeOrgDropdownOnEscape(e) {
    if (e.key !== 'Escape') return;
    _closeOrgDropdown();
    $('tbOrgBtn')?.focus();
  }
  function _closeOrgDropdownOnOutside(e) {
    var btn = document.getElementById('tbOrgBtn');
    var menu = document.getElementById('tbOrgMenu');
    if (btn && !btn.contains(e.target) && menu && !menu.contains(e.target)) {
      _closeOrgDropdown();
    }
  }
  
  function _orgCreateMenuItem(menuId, variant) {
    var close = menuId === 'tbOrgMenu' ? 'app._closeOrgDropdown()' : 'document.getElementById(\'' + menuId + '\').style.display=\'none\'';
    var action = '(window.openCreateOrgModal?window.openCreateOrgModal():app.nav(\'organizations\',\'__create__\'));' + close;
    
    var label = variant
      ? (I18N.t("organizations.switch_org.create") || "＋ 创建空间")
      : (I18N.t("organizations.create_org") || "＋ 创建组织");
    if (variant) {
      return '<div class="wb-space-foot"><div class="' + variant + '" onclick="' + action + '">' + label + '</div></div>';
    }
    
    return '<div style="border-top:1px solid var(--b);margin-top:4px;padding-top:4px">'
      + '<div onclick="' + action + '"'
      + ' style="cursor:pointer;padding:8px 12px;border-radius:8px;color:var(--a);font-size:12px;font-weight:600;display:flex;align-items:center;gap:7px"'
      + ' onmouseover="this.style.background=\'var(--bg)\'" onmouseout="this.style.background=\'transparent\'">'
      + '<span>' + label + '</span></div></div>';
  }

  function _cacheOrgs(orgs) {
    window._orgMetaById = window._orgMetaById || {};
    (orgs || []).forEach(function(o) {
      if (o && o.id != null) window._orgMetaById[String(o.id)] = o;
    });
  }

  
  
  
  
  var _orgsFetchPromise = null;
  function _fetchOrgs(force) {
    if (!force && window.__orgsList) {
      
      
      _orgsReady = true;
      return Promise.resolve(window.__orgsList);
    }
    if (_orgsFetchPromise) return _orgsFetchPromise;
    _orgsFetchPromise = API.get('/orgs').then(function(orgs) {
      window.__orgsList = orgs || [];
      _cacheOrgs(window.__orgsList);
      _orgsReady = true;
      return window.__orgsList;
    }).catch(function() {
      return window.__orgsList || [];
    }).then(function(list) {
      _orgsFetchPromise = null;
      
      
      if (_sidebarAwaitingOrgs) {
        _sidebarAwaitingOrgs = false;
        try { _paintSidebarRepoOptions(); } catch (_) {}
      }
      return list;
    });
    return _orgsFetchPromise;
  }

  function _validOrgId(orgs, id) {
    return !!(id && (orgs || []).some(function(o) { return String(o.id) === String(id); }));
  }

  function _personalOrgId(orgs) {
    var personal = (orgs || []).find(function(o) { return o.is_personal; });
    return personal ? String(personal.id) : '';
  }

  
  
  function _ensureOrgContext(orgs) {
    var list = orgs || window.__orgsList || [];
    var currentId = String(localStorage.getItem('current_org_id') || '');
    var next = '';
    
    
    
    if (_validOrgId(list, currentId)) next = currentId;
    else next = _personalOrgId(list);
    if (next && next !== currentId) localStorage.setItem('current_org_id', next);
    
    var repo = currentRepo() || {};
    if (repo.fullName && !repo.orgId && window._managedRepoOrgMap &&
        Object.prototype.hasOwnProperty.call(window._managedRepoOrgMap, repo.fullName)) {
      var repoOrg = String(window._managedRepoOrgMap[repo.fullName] || '');
      if (repoOrg) {
        repo.orgId = repoOrg;
        try { sessionStorage.setItem('currentRepo', JSON.stringify(repo)); } catch (e) {}
      }
    }
    return next;
  }

  function _orgContext() {
    var list = window.__orgsList || [];
    var id = _ensureOrgContext(list);
    var meta = (list || []).find(function(o) { return String(o.id) === String(id); }) || null;
    return { id: id, meta: meta, isPersonal: !!(meta && meta.is_personal) };
  }

  
  
  
  
  function _repoInOrgScope(r, ctx) {
    ctx = ctx || _orgContext();
    if (!ctx.id) return true;   
    var oid = String(
      (r && (r.org_id || r.orgId)) ||
      (window._managedRepoOrgMap && r && window._managedRepoOrgMap[r.full_name]) || ''
    );
    if (ctx.isPersonal) {
      var isOrgRepo = !!(r && (r.is_org_repo || r.isOrgRepo ||
        (window._managedRepoFlags && r.full_name && window._managedRepoFlags[r.full_name])));
      return !isOrgRepo;
    }
    return oid === String(ctx.id);
  }

  
  
  
  
  function _scopedRepoList(list, ctx) {
    if (!Array.isArray(list)) return [];
    if (!window.__orgsList || !window.__orgsList.length) return list.slice(); 
    ctx = ctx || _orgContext();
    return list.filter(function(r) { return _repoInOrgScope(r, ctx); });
  }

  function _repoInScope(r) {
    if (!r) return false;
    
    return _scopedRepoList([r]).length === 1;
  }

  
  
  function _orgScopeEmpty(list) {
    if (!window.__orgsList || !window.__orgsList.length) return false;
    var all = (list === undefined) ? _sidebarReposAll : list;
    if (!all || !all.length) return false;
    return _scopedRepoList(all).length === 0;
  }

  
  
  function _syncOrgFromRepo(repoOrgId) {
    var oid = String(repoOrgId || '');
    if (!oid) return false;
    var list = window.__orgsList || [];
    var metaById = window._orgMetaById || {};
    var _meta = function(id) {
      return metaById[id] || list.find(function(o) { return String(o.id) === id; }) || null;
    };
    var curId = String(localStorage.getItem('current_org_id') || '');
    var curMeta = _meta(curId);
    var repoMeta = _meta(oid);
    if (!curMeta) return false;
    
    if (curMeta.is_personal) return false;
    if (!repoMeta) return false;
    if (String(repoMeta.id) === curId) return false;
    
    
    localStorage.setItem('current_org_id', oid);
    return true;
  }

  
  
  
  function _repoEmptyPlaceholderHtml(opts) {
    var o = opts || {};
    var title = o.title || I18N.t('organizations.switch_org.no_repos');
    var hint = o.hint || '';
    return '<div class="wb-empty">' +
      '<div class="wb-empty-card">' +
      '<div class="wb-empty-ic" aria-hidden="true">📦</div>' +
      '<div class="wb-empty-t">' + title + '</div>' +
      (hint ? '<div class="wb-empty-d">' + hint + '</div>' : '') +
      '<button type="button" class="btn-p wb-empty-btn" onclick="app.goToRepos()">' +
      I18N.t('app.repo.back_to_select') + '</button>' +
      '</div>' +
      '</div>';
  }

  
  function _clearRepoContextForEmpty() {
    try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
    try { sessionStorage.removeItem('_bindReturnView'); } catch (e) {}
    window._currentParam = null;
  }

  
  function _orgEmptyPlaceholderHtml() {
    return _repoEmptyPlaceholderHtml({
      title: I18N.t('app.repo.org_scope_empty'),
      hint: I18N.t('app.repo.org_empty_hint')
    });
  }

  function _renderOrgEmptyWorkspace(view) {
    _clearRepoContextForEmpty();
    var sidebar = $('sidebar');
    var tb = $('tb');
    var mv = $('mainView');
    if (sidebar) sidebar.style.display = 'flex';
    if (tb) tb.style.display = 'flex';
    if (mv) {
      mv.style.display = 'flex';
      mv.style.position = '';
      mv.style.inset = '';
      mv.style.zIndex = '';
    }
    var pt = $('pageTitle');
    if (pt) pt.textContent = I18N.t('app.current_project');
    var rt = $('repoTitle');
    if (rt) rt.textContent = '';
    var pc = $('pageContent');
    if (pc) pc.innerHTML = _orgEmptyPlaceholderHtml();
    if (view) window._currentView = view;
    _updateRepoOrgBadge();
    _updateTbOrgName();
  }

  
  
  function _warmOrgNamespaces() {
    var now = Date.now();
    if (window.__orgNsPromise && now - (window.__orgNsAt || 0) < 60000) return;
    window.__orgNsAt = now;
    window.__orgNsPromise = API.get('/orgs/repo-namespaces').catch(function () {
      window.__orgNsPromise = null;
    });
  }

  function _loadTbOrgs() {
    var menu = document.getElementById('tbOrgMenu');
    if (!menu) return;
    _warmOrgNamespaces();
    menu.innerHTML = '<div class="wb-space-note">' + (I18N.t("organizations.loading") || "加载中...") + '</div>';
    _fetchOrgs(true).then(function(orgs) {
      if (!orgs || orgs.length === 0) {
        menu.innerHTML = '<div class="wb-space-note">' + (I18N.t("organizations.no_orgs") || "暂无组织") + '</div>'
          + _orgCreateMenuItem('tbOrgMenu', 'wb-space-create');
        return;
      }
      var currentId = _ensureOrgContext(orgs);
      var html = '<div class="wb-space-group">' + (I18N.t("organizations.switch_org.title") || "切换空间") + '</div>';
      orgs.forEach(function(o) {
        var isActive = String(o.id) === String(currentId);
        var current = isActive ? '<span class="wb-space-current">' + (I18N.t("organizations.switch_org.current") || "当前") + '</span>' : '';
        
        
        var manage = '';
if (!o.is_personal && (o.role === 'owner' || o.role === 'admin')) {
          manage = '<span role="button" class="wb-space-ov"'
            + ' title="' + (I18N.t("organizations.detail.open") || "打开组织管理") + '"'
            + ' onclick="event.stopPropagation();app._openOrgManagement(\'' + _escOpt(o.id) + '\');app._closeOrgDropdown()">'
            + (I18N.t("organizations.switch_org.view") || "查看空间") + '</span>';
        }
        html += '<div class="wb-space-item' + (isActive ? ' on' : '') + '"'
          + ' onclick="app.switchOrg(\'' + _escOpt(o.id) + '\');app._closeOrgDropdown()">'
          + '<span class="wb-space-avatar">' + _orgInitials(o) + '</span>'
          + '<span class="wb-space-t">'
          + '<b><span class="wb-space-name" title="' + _escOpt(o.name || '') + '">' + _escOpt(o.name || '') + '</span>' + current + '</b>'
          + '<small>' + (o.member_count || 1) + ' ' + (I18N.t("organizations.members") || "成员") + ' · ' + (o.role || 'member') + '</small>'
          + '</span>'
          + manage
          + '</div>';
      });
      html += _orgCreateMenuItem('tbOrgMenu', 'wb-space-create');
      menu.innerHTML = html;
    }).catch(function() {
      menu.innerHTML = '<div style="padding:8px 12px;color:var(--r);font-size:12px">' + (I18N.t("organizations.load_failed", {msg: ""}) || "加载失败") + '</div>';
    });
  }
  
  function _orgInitials(org) {
    var label = org.is_personal ? org.name : (org.slug || org.name);
    var words = String(label || '').trim().split(/[\s_-]+/).filter(Boolean);
    var prefix = words.length > 1
      ? words.slice(0, 2).map(function(word) { return Array.from(word)[0]; }).join('')
      : Array.from(words[0] || '').slice(0, 2).join('');
    return prefix.toUpperCase() || 'G';
  }
  function _updateTbOrgName() {
    
    var nameEl = document.getElementById('tbOrgName');
    if (!nameEl) return;
    
    
    _fetchOrgs().then(function(orgs) {
      if (!orgs || orgs.length === 0) return;
      
      
      
      var currentId = String(localStorage.getItem('current_org_id') || '');
      if (!_validOrgId(orgs, currentId)) return;
      var current = orgs.find(function(o) { return String(o.id) === String(currentId); });
      if (current && current.name) {
        nameEl.textContent = current.name;
        nameEl.title = current.name;
        var initials = $('tbOrgInitials');
        if (initials) initials.textContent = _orgInitials(current);
        nameEl.removeAttribute('data-i18n'); 
      }
    }).catch(function() {});
  }

  
  function _toggleLobbyOrgDropdown() {
    var menu = document.getElementById('lobbyOrgMenu');
    if (!menu) return;
    if (menu.style.display === 'none' || !menu.style.display) {
      _loadLobbyOrgs();
      menu.style.display = 'block';
      setTimeout(function() {
        document.addEventListener('click', _closeLobbyOrgDropdownOnOutside);
      }, 0);
    } else {
      menu.style.display = 'none';
      document.removeEventListener('click', _closeLobbyOrgDropdownOnOutside);
    }
  }
  function _closeLobbyOrgDropdownOnOutside(e) {
    var dropdown = document.getElementById('lobbyOrgDropdown');
    var menu = document.getElementById('lobbyOrgMenu');
    if (dropdown && !dropdown.contains(e.target)) {
      if (menu) menu.style.display = 'none';
      document.removeEventListener('click', _closeLobbyOrgDropdownOnOutside);
    }
  }
  function _loadLobbyOrgs() {
    var menu = document.getElementById('lobbyOrgMenu');
    if (!menu) return;
    _warmOrgNamespaces();
    menu.innerHTML = '<div style="padding:8px 12px;color:var(--t3);font-size:12px">' + (I18N.t("organizations.loading") || "加载中...") + '</div>';
    _fetchOrgs(true).then(function(orgs) {
      if (!orgs || orgs.length === 0) {
        menu.innerHTML = '<div style="padding:8px 12px;color:var(--t3);font-size:12px">' + (I18N.t("organizations.no_orgs") || "暂无组织") + '</div>'
          + _orgCreateMenuItem('lobbyOrgMenu');
        return;
      }
      var currentId = _ensureOrgContext(orgs);
      var html = '';
      orgs.forEach(function(o) {
        var isActive = String(o.id) === String(currentId);
        var bg = isActive ? 'var(--a)' : 'transparent';
        var fg = isActive ? '#fff' : 'var(--t1)';
        var badge = o.is_personal ? ' <span style="font-size:9px;padding:1px 4px;border-radius:3px;background:' + (isActive ? 'rgba(255,255,255,.2)' : 'var(--bg)') + ';color:' + (isActive ? '#fff' : 'var(--t3)') + '">' + (I18N.t("organizations.badge_personal") || "默认") + '</span>' : '';
        
        var manage = '';
        if (!o.is_personal && (o.role === 'owner' || o.role === 'admin')) {
          manage = '<span role="button" title="' + (I18N.t("organizations.detail.open") || "打开组织管理") + '"'
            + ' onclick="event.stopPropagation();app._openOrgManagement(\'' + _escOpt(o.id) + '\');var m=document.getElementById(\'lobbyOrgMenu\');if(m)m.style.display=\'none\'"'
            + ' style="flex-shrink:0;padding:3px 8px;border:1px solid ' + (isActive ? 'rgba(255,255,255,.35)' : 'var(--b)') + ';border-radius:6px;font-size:10px;font-weight:600;color:' + (isActive ? '#fff' : 'var(--a)') + ';background:' + (isActive ? 'rgba(255,255,255,.12)' : 'transparent') + ';cursor:pointer;margin-left:4px">'
            + (I18N.t("common.manage") || "管理") + '</span>';
        }
        html += '<div onclick="app.switchOrg(\'' + _escOpt(o.id) + '\');var m=document.getElementById(\'lobbyOrgMenu\');if(m)m.style.display=\'none\';app._updateLobbyOrgName()" style="cursor:pointer;padding:7px 12px;border-radius:8px;background:' + bg + ';color:' + fg + ';display:flex;align-items:center;gap:8px;margin:2px 0" onmouseover="if(!this.dataset.active){this.style.background=\'var(--bg)\'}" onmouseout="if(!this.dataset.active){this.style.background=\'transparent\'}" data-active="' + (isActive ? '1' : '') + '">'
          + '<span style="font-size:13px">🏢</span>'
          + '<div style="flex:1;min-width:0">'
          + '<div style="font-size:12px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">' + (o.name || '') + badge + '</div>'
          + '<div style="font-size:10px;opacity:.7">' + (o.member_count || 1) + ' ' + (I18N.t("organizations.members") || "成员") + ' · ' + (o.role || 'member') + '</div>'
          + '</div>'
          + manage
          + '</div>';
      });
      html += _orgCreateMenuItem('lobbyOrgMenu');
      menu.innerHTML = html;
    }).catch(function() {
      menu.innerHTML = '<div style="padding:8px 12px;color:var(--r);font-size:12px">' + (I18N.t("organizations.load_failed", {msg: ""}) || "加载失败") + '</div>';
    });
  }
  function _updateLobbyOrgName() {
    
    setTimeout(function() {
      _fetchOrgs().then(function(orgs) {
        if (!orgs || orgs.length === 0) return;
        _ensureOrgContext(orgs);
        try { window.dispatchEvent(new CustomEvent('grape:lobby-space')); } catch (e) {}
      }).catch(function() {});
    }, 200);
  }

  
  function _toggleLobbyUserMenu() {
    var menu = document.getElementById('lobbyUserMenu');
    if (!menu) return;
    if (menu.style.display === 'none' || !menu.style.display) {
      _loadLobbyUserMenu();
      menu.style.display = 'block';
      setTimeout(function() {
        document.addEventListener('click', _closeLobbyUserMenuOnOutside);
      }, 0);
    } else {
      menu.style.display = 'none';
      document.removeEventListener('click', _closeLobbyUserMenuOnOutside);
    }
  }

  
  function _toggleUserMenu() {
    var menu = document.getElementById('sbUserMenu');
    if (!menu) return;
    if (menu.style.display === 'none' || !menu.style.display) {
      _loadUserMenu();
      menu.style.display = 'block';
      setTimeout(function() {
        document.addEventListener('click', _closeUserMenuOnOutside);
      }, 0);
    } else {
      menu.style.display = 'none';
      document.removeEventListener('click', _closeUserMenuOnOutside);
    }
  }

  function _closeUserMenuOnOutside(e) {
    var footer = document.getElementById('sbFooter');
    var menu = document.getElementById('sbUserMenu');
    if (footer && !footer.contains(e.target)) {
      if (menu) menu.style.display = 'none';
      document.removeEventListener('click', _closeUserMenuOnOutside);
    }
  }

  
  function _checkBindSuccess() {
    var params = new URLSearchParams(window.location.search);
    var bindSuccess = params.get('bind_success');
    var bindError = params.get('bind_error');
    if (bindSuccess) {
      var label = (typeof window.platformLabel === 'function' && window.platformLabel(bindSuccess)) || bindSuccess;
      showToast(I18N.t('app.login.bind_success', {label: label}),
                I18N.t('app.login.bind_success_desc'));
      
      localStorage.removeItem(REPO_CACHE_KEY);
      localStorage.removeItem('repo_member_cache');
      
      try {
        var _u = JSON.parse(localStorage.getItem('user') || '{}');
        if (!_u.bindings) _u.bindings = [];
        if (_u.bindings.indexOf(bindSuccess) < 0) _u.bindings.push(bindSuccess);
        localStorage.setItem('user', JSON.stringify(_u));
      } catch(e) {}
      
      
      var _card = document.querySelector('.ob-bind-card.' + bindSuccess + '-card, .ob-bind-card[data-provider="' + bindSuccess + '"]');
      if (!_card) {
        
        document.querySelectorAll('.ob-bind-card').forEach(function(c) {
          if ((c.getAttribute('onclick') || '').indexOf(bindSuccess) >= 0) _card = c;
        });
      }
      if (!_card || !document.querySelector('.ob-hero')) {
        
        
        try { sessionStorage.setItem('ob_pending_bind_success', bindSuccess); } catch (e) {}
      }
      if (_card && document.querySelector('.ob-hero')) {
        try {
          document.querySelectorAll('.ob-bind-card').forEach(function(c) { c.classList.add('bound'); });
          var _h = document.querySelector('.ob-hero'); if (_h) _h.classList.add('ob-bound-done');
          _card.classList.add('just-bound');
          _card.insertAdjacentHTML('beforeend',
            '<div class="ob-bound-check" style="position:absolute;top:12px;right:12px;width:26px;height:26px;border-radius:50%;'
            + 'background:linear-gradient(135deg,#34c759,#30d158);display:flex;align-items:center;justify-content:center;'
            + 'box-shadow:0 2px 8px rgba(52,199,89,.4)">'
            + '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6L9 17l-5-5"/></svg></div>');
          setTimeout(function() { loadRepos(); }, 1600);
          var cleanUrl0 = window.location.pathname + window.location.hash;
          window.history.replaceState({}, '', cleanUrl0);
          return;
        } catch (e) {}
      }
      
      var cleanUrl = window.location.pathname + window.location.hash;
      window.history.replaceState({}, '', cleanUrl);
    }
    if (bindError) {
      
      var rawErr = _safeDecodeParam(bindError.replace(/\+/g, ' '));
      var friendlyMsg = _translateOAuthError(rawErr || '');
      showToast(I18N.t('app.login.bind_failed'), friendlyMsg);
      var cleanUrl2 = window.location.pathname + window.location.hash;
      window.history.replaceState({}, '', cleanUrl2);
    }
    
    
    
    var needTransfer = params.get('need_transfer');
    if (needTransfer) {
      
      setTimeout(function() {
        if (typeof window._accountFetchTransferContext === 'function') {
          window._accountFetchTransferContext(needTransfer);
        } else {
          showToast(I18N.t('app.login.bind_failed'),
                    I18N.t('app.account.transfer_context_expired'));
        }
      }, 500);
      var cleanUrl3 = window.location.pathname + window.location.hash;
      window.history.replaceState({}, '', cleanUrl3);
    }
  }

  
  function _translateOAuthError(msg) {
    if (!msg) return I18N.t('app.login.bind_failed_retry');
    
    var errorKey = 'app.login.oauth_error_' + msg;
    var translated = I18N.t(errorKey);
    if (translated && translated !== errorKey) return translated;
    
    var lower = msg.toLowerCase();
    if (lower.indexOf('access_denied') >= 0 || lower.indexOf('denied') >= 0)
      return I18N.t('app.login.oauth_cancelled');
    if (lower.indexOf('invalid_state') >= 0)
      return I18N.t('app.login.oauth_callback_error');
    if (lower.indexOf('already_bound') >= 0 || lower.indexOf('already') >= 0)
      return I18N.t('app.login.oauth_already_bound');
    return msg;
  }

  
  function _accountGoBack() {
    
    setTimeout(function() { _checkEngineBanner(); }, 100);
    var sb = $('sidebar'); if (sb) sb.style.display = 'flex';
    
    if (!_hasVcsBinding()) {
      goToRepos();
      return;
    }
    var repo = currentRepo();
    if (repo) {
      nav(_defaultView());
    } else {
      goToRepos();
    }
  }

  
  var _UM_ICONS = {
    profile: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="3"></circle><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M19.1 4.9L17 7M7 17l-2.1 2.1"></path></svg>',
    security: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="10" width="16" height="10" rx="2"></rect><path d="M8 10V7a4 4 0 018 0v3"></path></svg>',
    feedback: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 11.5a8 8 0 01-8 8c-1.2 0-2.4-.3-3.4-.8L4 20l1.3-5.6A8 8 0 1121 11.5z"></path></svg>',
    help: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"></circle><path d="M9.5 9a2.5 2.5 0 015 .5c0 1.5-2.5 2-2.5 3.5M12 17h.01"></path></svg>',
    logout: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4"></path><path d="M16 17l5-5-5-5M21 12H9"></path></svg>',
  };

  function _closeUserMenus() {
    ['sbUserMenu', 'tbUserMenu', 'lobbyUserMenu'].forEach(function (id) {
      var menu = document.getElementById(id);
      if (menu) menu.style.display = 'none';
    });
    document.removeEventListener('click', _closeUserMenuOnOutside);
    document.removeEventListener('click', _closeTbUserMenuOnOutside);
    document.removeEventListener('click', _closeLobbyUserMenuOnOutside);
  }

  function _buildUserMenuItems(includeSecurity) {
    
    
    
    var html = '';
    
    html += '<button type="button" class="um-item" onclick="app._closeUserMenus();app.nav(\'account\',\'profile\')">'
      + _UM_ICONS.profile + '<span>' + I18N.t('app.account.center_title') + '</span></button>';
    
    if (includeSecurity) {
      html += '<button type="button" class="um-item" onclick="app._closeUserMenus();app.nav(\'account\',\'security\')">'
        + _UM_ICONS.security + '<span>' + I18N.t('app.login.account_security_menu') + '</span></button>';
    }
    
    html += '<button type="button" class="um-item" onclick="app._closeUserMenus();openFeedbackDialog()">'
      + _UM_ICONS.feedback + '<span>' + (I18N.t('app.feedback.link_text') || '反馈') + '</span></button>';
    
    html += '<button type="button" class="um-item" onclick="app._closeUserMenus();app.openHelp()">'
      + _UM_ICONS.help + '<span>' + (I18N.t('app.help.link_text') || '帮助').replace('📖 ', '') + '</span></button>';
    
    html += '<button type="button" class="um-item danger" onclick="app._closeUserMenus();app.logout()">'
      + _UM_ICONS.logout + '<span>' + (I18N.t('app.logout') || '退出登录') + '</span></button>';
    return html;
  }

  function _umEsc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function _buildUserMenuHead() {
    var u = {};
    try { u = JSON.parse(localStorage.getItem('user') || '{}') || {}; } catch (e) {}
    var nameEl = $('userName');
    var roleEl = $('userRole');
    var name = u.nickname || u.username || (nameEl && nameEl.textContent) || 'User';
    var sub = u.email || (roleEl && roleEl.textContent) || '';
    var initial = String(name || 'U').charAt(0).toUpperCase();
    return '<div class="um-head"><span class="av">' + _umEsc(initial) + '</span>'
      + '<div><b>' + _umEsc(name) + '</b><span>' + _umEsc(sub) + '</span></div></div>';
  }

  function _loadUserMenu() {
    var menu = document.getElementById('sbUserMenu');
    if (!menu) return;
    menu.innerHTML = _buildUserMenuHead() + _buildUserMenuItems(true);
  }
  function _closeLobbyUserMenuOnOutside(e) {
    var dropdown = document.getElementById('lobbyUserDropdown');
    var menu = document.getElementById('lobbyUserMenu');
    if (dropdown && !dropdown.contains(e.target)) {
      if (menu) menu.style.display = 'none';
      document.removeEventListener('click', _closeLobbyUserMenuOnOutside);
    }
  }
  function _loadLobbyUserMenu() {
    var menu = document.getElementById('lobbyUserMenu');
    if (!menu) return;
    menu.innerHTML = _buildUserMenuItems(true);
  }

  
  function _toggleTbUserMenu() {
    var menu = document.getElementById('tbUserMenu');
    if (!menu) return;
    if (menu.style.display === 'none' || !menu.style.display) {
      _loadTbUserMenu();
      _positionTbMenu(menu, document.getElementById('tbUserBtn'));
      menu.style.display = 'block';
      setTimeout(function() {
        document.addEventListener('click', _closeTbUserMenuOnOutside);
      }, 0);
    } else {
      menu.style.display = 'none';
      document.removeEventListener('click', _closeTbUserMenuOnOutside);
    }
  }
  function _loadTbUserMenu() {
    var menu = document.getElementById('tbUserMenu');
    if (!menu) return;
    menu.innerHTML = _buildUserMenuItems(true);
  }
  function _closeTbUserMenuOnOutside(e) {
    var btn = document.getElementById('tbUserBtn');
    var menu = document.getElementById('tbUserMenu');
    if (btn && !btn.contains(e.target)) {
      if (menu) menu.style.display = 'none';
      document.removeEventListener('click', _closeTbUserMenuOnOutside);
    }
  }

  function switchOrg(orgId) {
    _resetSidebarRepoSearch();
    if (!orgId) return;
    var _prevOrgId = localStorage.getItem('current_org_id') || '';
    var _sameOrg = String(_prevOrgId) === String(orgId);
    var sel = document.getElementById('orgSelect');
    if (sel) { sel.disabled = true; }
    localStorage.setItem('current_org_id', orgId);
    
    localStorage.removeItem(REPO_CACHE_KEY);
    
    _cachedReposData = null;
    
    if (sel) {
      for (var i = 0; i < sel.options.length; i++) {
        sel.options[i].selected = (String(sel.options[i].value) === String(orgId));
      }
      sel.disabled = false;
    }
    
    function _applyOrgRepoSelection(managed) {
      if (managed.length > 0) {
        
        var first = managed[0];
        
        
        var _firstState = _defaultRepoState(first) || {
          fullName: first.full_name, owner: first.repo_owner, name: first.repo_name,
          repoKey: first.repo_key || '', isOrgRepo: !!first.is_org_repo, orgId: first.org_id || ''
        };
        sessionStorage.setItem('currentRepo', JSON.stringify(_firstState));
        
        initSidebarRepos();
        
        
        _syncAppPath();
        
        if (window._currentView === 'repos') {
          selectRepo(first.full_name, first.owner, first.name, first.repo_key || '');
        } else if (window._currentView === 'organizations' || window._currentView === 'org-pipeline') {
          
          nav('dash');
        } else if (window._currentView) {
          nav(window._currentView, _currentParam);
        }
      } else {
        
        
        
        
        _clearRepoContextForEmpty();
        
        _syncAppPathToRoot();
        _sidebarReposAll = [];
        initSidebarRepos();
        showToast(I18N.t("organizations.switch_org.no_repos"));
        
        nav('dash', null, { orgEmpty: true });
      }
      
      _updateTbOrgName();
      
      if (typeof _loadOrgSection === 'function') {
        _loadOrgSection();
      }
    }

    
    
    
    
    function _orgScopedRepos(md) {
      return ((md && md.repos) || []).map(function(r) {
        return {
          full_name: r.full_name,
          owner: r.repo_owner || (r.full_name || '').split('/')[0],
          name: r.repo_name || (r.full_name || '').split('/')[1],
          repo_key: r.repo_key || '',
          is_org_repo: !!r.is_org_repo,
          org_id: r.org_id || '',
          is_hosted: true,
          is_joined: true
        };
      });
    }

    function _switchToast() {
      showToast(_sameOrg
        ? (I18N.t("organizations.switch_org.already_current") || "已在当前空间")
        : I18N.t("organizations.switch_org.success"));
    }

    
    
    
    
    
    
    function _enterTeamOrgWorkbench() {
      sessionStorage.removeItem('currentRepo');
      sessionStorage.removeItem('_bindReturnView');
      _updateTbOrgName();
      API.get('/repos/managed').then(function(md) {
        var _teamCtx = { id: String(orgId), isPersonal: false };
        var list = _scopedRepoList((md && md.repos) || [], _teamCtx);
        var orgRepo = list.find(function(r) { return !!r.is_org_repo; });
        if (orgRepo && orgRepo.full_name) {
          var parts = String(orgRepo.full_name).split('/');
          var owner = orgRepo.repo_owner || parts[0] || '';
          var name = orgRepo.repo_name || parts[1] || '';
          if (owner && name) {
            sessionStorage.setItem('currentRepo', JSON.stringify({
              fullName: orgRepo.full_name, owner: owner, name: name,
              repoKey: orgRepo.repo_key || '', isOrgRepo: true, orgId: orgId
            }));
            _syncAppPath(owner, name);
            initSidebarRepos();
            _switchToast();
            nav('dash');
            return;
          }
        }
        
        
        initSidebarRepos();
        _updateRepoOrgBadge();
        if (typeof _loadOrgSection === 'function') _loadOrgSection();
        _switchToast();
        _syncAppPathToRoot();
        nav('dash', null, { orgEmpty: true });
      }).catch(function() {
        initSidebarRepos();
        _switchToast();
        _syncAppPathToRoot();
        nav('dash', null, { orgEmpty: true });
      });
    }

    function _loadOrgReposForSwitch(_isPersonal) {
      API.get('/repos/member').then(function(d) {
        var repos = (d && d.repos) || [];
        try { localStorage.setItem(REPO_CACHE_KEY, JSON.stringify({repos: repos, ts: Date.now()})); } catch(e) {}
        var _switchCtx = { id: String(orgId), isPersonal: !!_isPersonal };
        var memberScoped = _scopedRepoList(
          repos.filter(function(r) { return r.is_hosted || r.is_joined; }), _switchCtx);
        API.get('/repos/managed').then(function(md) {
          var orgRepos = _scopedRepoList(_orgScopedRepos(md), _switchCtx);
          if (_isPersonal) {
            
            
            var _pid = String(orgId);
            var _all = orgRepos.concat(memberScoped);
            var _seenFull = {};
            var _own = [];
            _all.forEach(function(r) {
              var _full = String((r && (r.full_name || ((r.repo_owner || r.owner || '') + '/' + (r.repo_name || r.name || '')))) || '');
              if (!_full || _seenFull[_full]) return;
              _seenFull[_full] = true;
              var _oid = String((r && (r.org_id || r.orgId)) || '');
              if (!_oid || _oid === _pid) _own.push(r);
            });
            if (_own.length) { _applyOrgRepoSelection(_own); return; }
            
            _clearRepoContextForEmpty();
            _syncAppPathToRoot();
            initSidebarRepos();
            nav('dash', null, { orgEmpty: true });
            return;
          }
          _applyOrgRepoSelection(orgRepos.length ? orgRepos : memberScoped);
        }).catch(function() {
          _applyOrgRepoSelection(memberScoped);
        });
      }).catch(function() {});
      _switchToast();
    }

    var _knownOrg = (window._orgMetaById || {})[String(orgId)];
    
    
    
    var _knownInList = (window.__orgsList || []).some(function(o) {
      return String(o && o.id) === String(orgId);
    });
    if (_knownOrg && _knownInList) {
      if (!_knownOrg.is_personal) { _enterTeamOrgWorkbench(); return; }
      _loadOrgReposForSwitch(true);
      return;
    }
    
    
    
    
    API.get('/orgs').then(function(orgs) {
      window.__orgsList = orgs || [];
      _cacheOrgs(window.__orgsList);
      _orgsReady = true;
      var target = (window.__orgsList).find(function(o) { return String(o.id) === String(orgId); });
      if (target && !target.is_personal) { _enterTeamOrgWorkbench(); return; }
      _loadOrgReposForSwitch(true);
    }).catch(function() { _loadOrgReposForSwitch(true); });
  }

  const REPO_CACHE_KEY = 'repo_member_cache';

  
  
  
  
  
  function _ensureRepoLinksFresh(maxAgeMs) {
    var age = Date.now() - (_linksLoadedAt || 0);
    if (window.__repoPlatformLinks && age < (maxAgeMs || 0)) {
      return Promise.resolve(window.__repoPlatformLinks);
    }
    return refreshRepoLinks().then(function(links) {
      return links || window.__repoPlatformLinks || null;
    });
  }

  function loadRepos(forceRefresh) {
    console.log("[loadRepos] start");
    
    
    _ensureRepoLinksFresh(0).then(function(links) {
      var _broken = (((links && links.credential_broken) || []).length
                     || Object.keys((links && links.credential_error) || {}).length) > 0;
      if (!(links && links.has_any) && !_broken) {
        goToRepos();
        return;
      }
      _loadReposInner(forceRefresh);
    }).catch(function() { _loadReposInner(forceRefresh); });
    return;
  }

  function _loadReposInner(forceRefresh) {
    
    let cachedRepos = null;
    try {
      const c = JSON.parse(localStorage.getItem(REPO_CACHE_KEY) || 'null');
      if (c && c.repos && Array.isArray(c.repos)) cachedRepos = c.repos;
    } catch (e) { cachedRepos = null; }

    if (cachedRepos && !forceRefresh) {
      
      
      if (window._currentView && window._currentView !== '') {
        initSidebarRepos();
      } else {
        renderReposFromData(cachedRepos);
      }
    }

    API.get('/repos/member').then(d => {
      const repos = d.repos || [];
      
      try {
        localStorage.setItem(REPO_CACHE_KEY, JSON.stringify({repos, ts: Date.now()}));
      } catch (e) {}
      if (cachedRepos && !forceRefresh) {
        
        initSidebarRepos();
      } else {
        
        
        
        if (window._currentView && window._currentView !== '') {
          initSidebarRepos();
        } else {
          renderReposFromData(repos);
        }
      }
    }).catch(e => {
      if (cachedRepos) return; 
      console.error('[loadRepos] FAILED:', e.name, e.message);
    });
  }

  function _forceSyncRepos() {
    
    API.post('/repos/sync').then(function(d) {
      var repos = d.repos || [];
      try {
        localStorage.setItem(REPO_CACHE_KEY, JSON.stringify({repos: repos, ts: Date.now()}));
      } catch(e) {}
      
      _cachedReposData = null;
      renderReposFromData(repos);
    }).catch(function(e) {
      
      loadRepos(true);
    });
  }

  function renderReposFromData(repos) {
    let managedRepos = repos.filter(r => r.is_joined || r.is_hosted);
    console.log("[loadRepos] repos", JSON.stringify({total: repos.length, managed: managedRepos.length}));
    initSidebarRepos();
    
    
    let current = currentRepo();
    if (current && !_repoInScope(current)) current = null;
    
    
    
    
    
    

    if (managedRepos.length === 0) {
      
      _clearRepoContextForEmpty();
      _pushHistory('repos', null);
      $('sidebar').style.display = 'none';
      $('tb').style.display = 'none';
      $('mainView').style.display = 'flex';
      $('mainView').style.position = 'fixed';
      $('mainView').style.inset = '0';
      $('mainView').style.zIndex = '100';
      $('pageTitle').textContent = I18N.t('app.current_project');
      
      renderRepoSelection(repos);
      return;
    }

    
    
    
    var _orgScoped = _scopedRepoList(managedRepos);
    if (_orgScoped.length === 0) {
      _renderOrgEmptyWorkspace(window._currentView || 'dash');
      return;
    }
    
    managedRepos = _orgScoped;
    if (managedRepos.length > 0) _checkEngineBanner();

    $('sidebar').style.display = 'flex';
    $('tb').style.display = 'flex';
    $('mainView').style.display = 'flex';
    $('mainView').style.position = '';
    $('mainView').style.inset = '';
    $('mainView').style.zIndex = '';
    $('pageTitle').textContent = I18N.t('app.current_project');

    
    
    if (!current) {
      
      
      
      if (!_applyDefaultRepo(_pickDefaultRepo(managedRepos))) sessionStorage.removeItem('currentRepo');
    }
    
    
    var _h = window.location.hash;
    var _restored = false;
    if (_h && _h.length > 1) {
      var _hp = _h.substring(1).split('/');
      var _hv = _hp[0];
      
      var _validHashViews = VIEWS.concat(['skill-sub', 'scene-detail-local', 'autopilot', 'autopilot-detail', 'organizations', 'org-pipeline']);
      if (_validHashViews.indexOf(_hv) !== -1) {
        nav(_hv, _hp[1] ? decodeURIComponent(_hp[1]) : undefined,
          _hp[2] ? { seq: decodeURIComponent(_hp[2]) } : undefined);
        _restored = true;
      }
    }
    if (!_restored) nav(_defaultView());
  }

  
  
  
  
  
  function _defaultRepoState(r) {
    if (!r) return null;
    var _full = stripRepoPrefix(String(r.full_name || r.fullName || ''));
    if (!_full || _full.indexOf('/') < 0) return null;
    var _seg = _full.split('/');
    var _owner = r.owner || (_seg.length === 2 ? _seg[0] : _seg.slice(0, -1).join('/'));
    var _name = r.name || _seg[_seg.length - 1];
    if (!_owner || !_name) return null;
    var _oid = String(r.org_id || r.orgId ||
      (window._managedRepoOrgMap && window._managedRepoOrgMap[_full]) || '');
    return {
      fullName: _full,
      owner: _owner,
      name: _name,
      repoKey: r.repo_key || r.repoKey || '',
      isOrgRepo: !!(r.is_org_repo || r.isOrgRepo ||
        (window._managedRepoFlags && window._managedRepoFlags[_full])),
      orgId: _oid
    };
  }

  
  
  
  function _pickDefaultRepo(list) {
    if (!Array.isArray(list) || !list.length) return null;
    var _keys = list.map(function(r) {
      return stripRepoPrefix(String((r && (r.full_name || r.fullName)) || ''));
    });
    var _order = list.map(function(_, i) { return i; });
    
    
    _order.sort(function(a, b) {
      var fa = list[a] && list[a].is_favorite ? 0 : 1;
      var fb = list[b] && list[b].is_favorite ? 0 : 1;
      if (fa !== fb) return fa - fb;
      var ka = _keys[a], kb = _keys[b];
      return ka < kb ? -1 : ka > kb ? 1 : 0;
    });
    for (var i = 0; i < _order.length; i++) {
      var candidate = list[_order[i]];
      if (_defaultRepoState(candidate)) return candidate;
    }
    return null;
  }

  function _applyDefaultRepo(r) {
    var state = _defaultRepoState(r);
    if (!state) return null;
    
    
    
    return _applyRepoState(state, { keepOrgContext: true });
  }

  
  
  function ensureCurrentRepo(repos) {
    var cur = currentRepo();
    
    
    if (cur && cur.fullName && _repoInScope(cur)) return Promise.resolve(cur);
    if (Array.isArray(repos)) {
      return Promise.resolve(_applyDefaultRepo(_pickDefaultRepo(_scopedRepoList(repos))));
    }
    return API.get('/repos/managed').then(function(d) {
      var list = (d && d.repos) || [];
      if (!_sidebarReposAll || !_sidebarReposAll.length) _sidebarReposAll = list;
      return _applyDefaultRepo(_pickDefaultRepo(_scopedRepoList(list)));
    }).catch(function(e) {
      console.warn('[ensureCurrentRepo] /repos/managed failed:', e);
      return null;
    });
  }

  function initSidebarRepos() {
    
    
    
    return _fetchOrgs().then(function(orgs) {
      
      
      if (!localStorage.getItem('current_org_id') && orgs && orgs.length) {
        var _pid = _personalOrgId(orgs);
        if (_pid) localStorage.setItem('current_org_id', _pid);
      }
      return API.get('/repos/managed').then(d => {
        const repos = d.repos || [];
        window._managedRepoMap = {};
        window._managedRepoFlags = {};
        window._managedRepoOrgMap = {};
        repos.forEach(r => {
          window._managedRepoMap[r.repo_key || r.full_name] = r.repo_key || '';
          window._managedRepoMap[r.full_name] = r.repo_key || window._managedRepoMap[r.full_name] || '';
          
          
          window._managedRepoFlags[r.full_name] = !!r.is_org_repo;
          window._managedRepoOrgMap[r.full_name] = r.org_id || '';
          if (r.repo_key) {
            window._managedRepoFlags[r.repo_key] = !!r.is_org_repo;
            window._managedRepoOrgMap[r.repo_key] = r.org_id || '';
          }
        });
        
        var _cur = currentRepo();
        if (_cur && _cur.fullName && !_cur.orgId) {
          var _curOrg = (_cur.repoKey && window._managedRepoOrgMap[_cur.repoKey]) ||
            window._managedRepoOrgMap[_cur.fullName] || '';
          if (_curOrg) {
            _cur.orgId = _curOrg;
            _cur.isOrgRepo = !!((_cur.repoKey && window._managedRepoFlags[_cur.repoKey]) ||
              window._managedRepoFlags[_cur.fullName] || _cur.isOrgRepo);
            sessionStorage.setItem('currentRepo', JSON.stringify(_cur));
          }
        }
        
        
        var _curAlign = currentRepo();
        if (_curAlign && _curAlign.orgId && _syncOrgFromRepo(_curAlign.orgId)) {
          _updateTbOrgName();
        }
        _ensureOrgContext(orgs);
        if (repos.length === 0) {
          try { _sidebarEmptyConfirmed = true; } catch (_) {}
        }
        if (repos.length === 0) {
          const sel = $('repoSelect');
          if (sel) {
            sel.innerHTML = '<option value="__add__">＋ ' + (I18N.t('app.repo.add_new') || '新增仓库托管') + '</option>';
            sel.onclick = function() { switchRepo('__add__'); };
            _renderRepoProviderChips();
            _renderRepoPickerList(sel);
            _syncRepoPickerTrigger();
          }
          _updateRepoOrgBadge();
          _updateTbOrgName();
          return;
        }
        _renderSidebarRepoOptions(repos);
        _updateTbOrgName();
      });
    }).catch(function () {
      
      
      setTimeout(function () {
        try {
          if (document.querySelectorAll('#repoSelect option').length <= 1) {
            API.get('/repos/managed').then(function (d) {
              var list = (d && d.repos) || [];
              if (list.length) _renderSidebarRepoOptions(list);
            }).catch(function () {});
          }
        } catch (_) {}
      }, _SB_FILL.firstDelayMs);
    });
  }

  function _updateSidebarRepos(repos) {
    window._managedRepoMap = window._managedRepoMap || {};
    window._managedRepoFlags = window._managedRepoFlags || {};
    window._managedRepoOrgMap = window._managedRepoOrgMap || {};
    (repos || []).forEach(function(r) {
      window._managedRepoMap[r.repo_key || r.full_name] = r.repo_key || '';
      window._managedRepoMap[r.full_name] = r.repo_key || window._managedRepoMap[r.full_name] || '';
      window._managedRepoFlags[r.full_name] = !!(r.is_org_repo || window._managedRepoFlags[r.full_name]);
      window._managedRepoOrgMap[r.full_name] = r.org_id || window._managedRepoOrgMap[r.full_name] || '';
      if (r.repo_key) {
        window._managedRepoFlags[r.repo_key] = !!r.is_org_repo;
        window._managedRepoOrgMap[r.repo_key] = r.org_id || '';
      }
    });
    _renderSidebarRepoOptions(repos || []);
  }

  function switchRepo(val) {
    if (!val) return;
    _resetSidebarRepoSearch();
    if (val === '__add__') {
      
      const cur = currentRepo();
      const sel = $('repoSelect');
      if (cur) _selectRepoOption(sel, cur.repoKey, cur.fullName);
      
      goToRepos();
      return;
    }
    const _val = stripRepoPrefix(val);
    const parts = _val.split('/');
    
    const _selEl = $('repoSelect');
    const _selOpt = _selEl && _selEl.selectedIndex >= 0 ? _selEl.options[_selEl.selectedIndex] : null;
    
    
    const _rk = (String(val).indexOf(':') > 0 ? String(val) : '')
      || (_selOpt && _selOpt.getAttribute && _selOpt.getAttribute('data-rk'))
      || (window._managedRepoMap && window._managedRepoMap[_val]) || '';
    const _isOrg = !!((_rk && window._managedRepoFlags && window._managedRepoFlags[_rk]) ||
      (window._managedRepoFlags && window._managedRepoFlags[_val]));
    const _repoOrgId = ((_rk && window._managedRepoOrgMap && window._managedRepoOrgMap[_rk]) ||
      (window._managedRepoOrgMap && window._managedRepoOrgMap[_val]) || '');
    sessionStorage.setItem('currentRepo', JSON.stringify({
      fullName: _val, owner: parts[0], name: parts[1], repoKey: _rk,
      isOrgRepo: _isOrg, orgId: _repoOrgId
    }));
    
    
    if (!localStorage.getItem('current_org_id') && _repoOrgId) {
      localStorage.setItem('current_org_id', _repoOrgId);
    } else if (_syncOrgFromRepo(_repoOrgId)) {
      
      
      initSidebarRepos();
    }
    _syncAppPath(parts[0], parts[1]);   
    
    const sel = $('repoSelect');
    if (sel) _selectRepoOption(sel, _rk, _val);
    _updateRepoOrgBadge();
    _updateTbOrgName();
    
    
    try {
      window.dispatchEvent(new CustomEvent('grape:repo-change', {
        detail: { repoKey: _rk, fullName: _val }
      }));
    } catch (e) {   }
    nav('dash');
  }

  
  
  
  function _checkOAuthCompletion(profile) {
    
    const params = new URLSearchParams(window.location.search);
    const isOAuthLogin = params.has('exchange_code') || params.has('token');
    
    const isEmailUnverified = profile.email_verified === 0 && !profile.email;

    if (!isOAuthLogin && !isEmailUnverified) return;  

    
    const user = JSON.parse(localStorage.getItem('user') || '{}');
    const skipKey = 'oauth_completion_skipped_' + (user.username || '');
    if (localStorage.getItem(skipKey)) return;

    
    const needsPassword = !user.has_password;
    const needsEmail = !user.email;
    const needsVerify = user.email_verified === 0;
    if (!needsPassword && !needsEmail && !needsVerify) return;  

    
    const existing = document.getElementById('oauthCompletionBanner');
    if (existing) return;  

    const banner = document.createElement('div');
    banner.id = 'oauthCompletionBanner';
    banner.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:9999;background:var(--warn-bg, rgba(255,204,0,0.12));border-bottom:1px solid var(--warn-border, rgba(255,204,0,0.3));padding:10px 20px;display:flex;align-items:center;justify-content:center;gap:12px;font-size:13px;color:var(--t)';
    var msg;
    if (needsEmail) {
      msg = I18N.t('app.login.oauth_completion_hint');
    } else if (needsVerify) {
      msg = I18N.t('app.login.email_unverified_hint') || I18N.t('app.login.oauth_completion_hint');
    } else {
      msg = I18N.t('app.login.oauth_completion_hint');
    }
    banner.innerHTML =
      '<span>' + msg + '</span>' +
      '<button class="bt bt-p" style="font-size:12px;padding:4px 12px" onclick="app.nav(\'account\',\'security\')">' + I18N.t('app.login.go_to_settings') + '</button>' +
      '<button class="bt bt-o" style="font-size:12px;padding:4px 12px" onclick="app._dismissOAuthCompletion()">' + I18N.t('app.login.skip') + '</button>';
    document.body.appendChild(banner);
    
    
    
    var _eb = document.getElementById('engineBanner');
    if (_eb) _eb.remove();
    document.body.style.paddingTop = '44px';
  }

  function _dismissOAuthCompletion() {
    const user = JSON.parse(localStorage.getItem('user') || '{}');
    const skipKey = 'oauth_completion_skipped_' + (user.username || '');
    localStorage.setItem(skipKey, '1');
    const banner = document.getElementById('oauthCompletionBanner');
    if (banner) banner.remove();
    
    
    if (!document.getElementById('engineBanner')) {
      document.body.style.paddingTop = '';
    }
    
    
    setTimeout(function() { _checkEngineBanner(); }, 100);
  }

  function _renderBindingGuide() {
    var isZh = I18N.getLang() === 'zh';
    var _u = JSON.parse(localStorage.getItem('user') || '{}');
    var name = (_u.nickname || _u.username || 'User').split('@')[0];
    var avatar = (name || 'U')[0].toUpperCase();

    
    
    
    
    Promise.all([
      API.get('/settings/vcs/platforms'),
      API.get('/auth/providers').catch(function() { return { providers: [] }; })
    ]).then(function(results) {
      var _oauthCfg = {};
      ((results[1] && results[1].providers) || []).forEach(function(p) {
        _oauthCfg[p.provider] = !!p.configured;
      });
      var providers = ((results[0] && results[0].platforms) || []).map(function(p) {
        return {provider: p.provider, name: p.name, brand_color: p.brand_color || '',
                pat_create_url: p.pat_create_url,
                configured: !!_oauthCfg[p.provider]};
      });
      
      
      
      if (typeof _accountProvidersData !== 'undefined') _accountProvidersData = d;
      _renderOnboardingShell(providers, isZh, name, avatar);
    }).catch(function() {
      
      
      _renderOnboardingShell([], isZh, name, avatar);
    });
  }

  function _renderOnboardingShell(providers, isZh, name, avatar) {
    var d = document.getElementById('pageContent');
    if (!d) return;

    
    var _sb = document.getElementById('sidebar');
    if (_sb) _sb.style.display = 'none';
    var _tbEl = document.getElementById('tb');
    if (_tbEl) _tbEl.style.display = 'none';
    var _mv = document.getElementById('mainView');
    if (_mv) { _mv.style.position = 'fixed'; _mv.style.inset = '0'; }

    
    
    
    d.classList.add('ob-mode');
    
    
    var _payload = {
      providers: providers || [],
      name: name || '',
      avatar: avatar || '',
      lang: I18N.getLang()
    };
    var _tries = 0;
    (function _mountOnboarding() {
      if (typeof window.renderOnboarding === 'function') {
        window.renderOnboarding(_payload);
        return;
      }
      if (_tries++ > 200) {   
        d.innerHTML = '<div style="padding:40px;text-align:center;color:var(--t2)">'
          + (I18N.t('app.login.ob_chunk_failed') || 'onboarding view failed to load')
          + '</div>';
        return;
      }
      setTimeout(_mountOnboarding, 50);
    })();
    _updateTbOrgName();
    _updateLobbyOrgName();
  }

  function _copyEngineCmd(btn) {
    var code = btn.parentElement && btn.parentElement.querySelector('code');
    var text = code ? code.textContent : '';
    if (navigator.clipboard && text) {
      navigator.clipboard.writeText(text).then(function() {
        var old = btn.textContent; btn.textContent = I18N.t('app.login.ob_engine_copied');
        setTimeout(function() { btn.textContent = old; }, 1500);
      });
    }
  }

  
  
  
  
  function _checkEngineBanner() {
    
    
    
    if (!_hasVcsBinding()) return;  
    if (!currentRepo()) return;                     
    
    
    
    
    
    var _skipUser = {};
    try { _skipUser = JSON.parse(localStorage.getItem('user') || '{}') || {}; } catch (e) {}
    if (localStorage.getItem('engine_banner_skipped_' + (_skipUser.username || ''))) return;
    API.get('/runtime/engine-onboarding').then(function(d) {
      if (!d || !d.needs_worker) return;
      
      
      
      
      if (NO_REPO_VIEWS.indexOf(window._currentView) >= 0) return;
      if (document.getElementById('engineBanner')) return;  
      
      
      
      
      var _ob = document.getElementById('oauthCompletionBanner');
      if (_ob) {
        
        
        
        if (!document.getElementById('engineBannerQueued')) {
          var _chip = document.createElement('span');
          _chip.id = 'engineBannerQueued';
          _chip.style.cssText = 'font-size:11px;color:var(--t3);opacity:.8;margin-left:8px;padding:2px 10px;border:1px solid var(--b);border-radius:999px;white-space:nowrap';
          _chip.textContent = I18N.t('app.login.engine_banner_queued_hint') || '+1';
          _ob.appendChild(_chip);
        }
        return;
      }
      var banner = document.createElement('div');
      banner.id = 'engineBanner';
      banner.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:9998;background:rgba(255,204,0,0.12);border-bottom:1px solid rgba(255,204,0,0.3);padding:10px 20px;display:flex;align-items:center;justify-content:center;gap:12px;font-size:13px;color:var(--t)';
      banner.innerHTML =
        '<span>' + I18N.t('app.login.ob_engine_banner_hint') + '</span>'
        + '<button class="bt bt-p" style="font-size:12px;padding:4px 12px" onclick="app._gotoEnginePage()">' + I18N.t('app.login.ob_engine_banner_btn') + '</button>'
        + '<button class="bt bt-o" style="font-size:12px;padding:4px 12px" onclick="app._dismissEngineBanner()">' + I18N.t('app.login.skip') + '</button>';
      document.body.appendChild(banner);
      document.body.style.paddingTop = '44px';
    }).catch(function() {   });
  }

  function _dismissEngineBanner() {
    var user = JSON.parse(localStorage.getItem('user') || '{}');
    localStorage.setItem('engine_banner_skipped_' + (user.username || ''), '1');
    var b = document.getElementById('engineBanner');
    if (b) b.remove();
    
    if (!document.getElementById('oauthCompletionBanner')) {
      document.body.style.paddingTop = '';
    }
  }

  
  
  
  
  
  function _hideEngineBannerOnly() {
    var b = document.getElementById('engineBanner');
    if (!b) return;
    b.remove();
    if (!document.getElementById('oauthCompletionBanner')) {
      document.body.style.paddingTop = '';
    }
  }

  function _gotoEnginePage() {
    
    
    
    _dismissEngineBanner();
    window._rtOpenPanelOnEnter = true;
    nav('runtimes');
  }

  
  function _obExitMode() {
    var d = document.getElementById('pageContent');
    if (d) d.classList.remove('ob-mode');
  }

  
  function _esc(s) {
    if (!s) return '';
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  
  
  function goToRepos() {
    var stale = Date.now() - (_linksLoadedAt || 0) > 30000;
    if (stale) {
      return refreshRepoLinks().then(function() { _goToReposInner(); })
        .catch(function() { _goToReposInner(); });
    }
    return _goToReposInner();
  }

  function _goToReposInner() {
    _obExitMode();
    
    
    try {
      var _rl = window.__repoPlatformLinks;
      if (_rl && _rl.needs_reauth && _rl.needs_reauth.length && _rl.hint) showToast(_rl.hint);
    } catch (e) {}
    _syncAppPathToRoot();
    _pushHistory('repos', null);
    
    
    (function() {
      var _pid = _personalOrgId(window.__orgsList || []);
      if (_pid) {
        try { localStorage.setItem('current_org_id', String(_pid)); } catch (e) {}
        return;
      }
      _fetchOrgs().then(function(orgs) {
        var p = _personalOrgId(orgs || []);
        if (p) {
          try { localStorage.setItem('current_org_id', String(p)); } catch (e) {}
        }
        _updateTbOrgName();
        _updateLobbyOrgName();
      }).catch(function() {});
    })();
    if (_refreshTimer) { clearInterval(_refreshTimer); _refreshTimer = null; }
    localStorage.setItem('sidebarTab', 'projects');
    window._currentView = 'repos';
    
    if (window.workbenchNavigation) window.workbenchNavigation.sync('repos');

    
    let ov = document.getElementById('gotoReposOverlay');
    if (!ov) {
      ov = document.createElement('div');
      ov.id = 'gotoReposOverlay';
      ov.style.cssText = 'position:fixed;inset:0;z-index:9998;background:rgba(255,255,255,.45);display:flex;align-items:center;justify-content:center;font-size:13px;color:var(--t2)';
      ov.textContent = I18N.t('common.loading');
      document.body.appendChild(ov);
    }

    
    
    if (!_hasVcsBinding()) {
      
      if (ov) ov.remove();
      $('sidebar').style.display = 'none';
      $('tb').style.display = 'none';
      const mv = $('mainView');
      mv.style.display = 'flex';
      mv.style.position = 'fixed';
      mv.style.inset = '0';
      mv.style.zIndex = '100';
      $('pageTitle').textContent = I18N.t('app.current_project');
      _renderBindingGuide();
      return;
    }

    
    API.get('/repos/member').then(d => {
      if (window._currentView !== 'repos') return;  
      
      _cachedReposData = d;
      
      if (ov) ov.remove();
      $('sidebar').style.display = 'none';
      $('tb').style.display = 'none';
      const mv = $('mainView');
      mv.style.display = 'flex';
      mv.style.position = 'fixed';
      mv.style.inset = '0';
      mv.style.zIndex = '100';
      $('pageTitle').textContent = I18N.t('app.current_project');
      renderRepoSelection(d.repos || []);
      
      _updateTbOrgName();
      _updateLobbyOrgName();
    }).catch(e => {
      if (window._currentView !== 'repos') return;  
      if (e.silent) return;  
      if (ov) ov.remove();
      $('sidebar').style.display = 'none';
      $('tb').style.display = 'none';
      const mv = $('mainView');
      mv.style.display = 'flex';
      mv.style.position = 'fixed';
      mv.style.inset = '0';
      mv.style.zIndex = '100';
      $('pageTitle').textContent = I18N.t('app.current_project');
      
      if (e.message && (e.message.indexOf('Token') >= 0 || e.message.indexOf('未配置') >= 0)) {
        _renderBindingGuide();
        return;
      }
      const pc = $('pageContent');
      if (pc) pc.innerHTML = '<div style="max-width:900px;margin:0 auto;padding:40px 0"><div class="error">' + I18N.t('common.load_failed') + ': ' + errMsg(e) + '</div></div>';
    });
  }

  
  let _refreshTimer = null;
  let _currentParam = null;
  let _hiddenSince = 0;
  
  let _cachedReposData = null;

  
  function _clearCachedReposData() {
    _cachedReposData = null;
  }

  
  
  function _rerenderReposView() {
    if (!_hasVcsBinding()) {
      
      _renderBindingGuide();
      return;
    }
    
    if (_cachedReposData) {
      $('pageTitle').textContent = I18N.t('app.current_project');
      renderRepoSelection(_cachedReposData.repos || []);
      _updateTbOrgName();
      _updateLobbyOrgName();
    } else {
      
      goToRepos();
    }
  }
  
  document.addEventListener('visibilitychange', function() {
    if (document.visibilityState === 'hidden') {
      _hiddenSince = Date.now();
    } else if (document.visibilityState === 'visible' && window._currentView && _hiddenSince) {
      
      API.scheduleProactiveRefresh();
      
      
      
      if (Date.now() - _hiddenSince > 60000 && !(window._dashboardEditing || window._chatEditing)) {
        var _v = window._currentView || '';
        var _baseView = _v.split(':')[0];
        setTimeout(function() { if (typeof app !== 'undefined' && app.nav) app.nav(_baseView, window._currentParam); }, 300);
      }
      _hiddenSince = 0;
    }
  });
  
  
  
  
  function _readCollapsed(key) {
    
    try {
      const v = localStorage.getItem(key);
      return v === null ? true : v === '1';
    } catch (e) { return true; }
  }
  function initGroupCollapse() {
    document.querySelectorAll('.grp-tog[data-key]').forEach(tog => {
      const key = tog.getAttribute('data-key');
      const collapsed = _readCollapsed(key);
      tog.classList.toggle('collapsed', collapsed);
      const items = tog.nextElementSibling;
      if (items && items.classList.contains('grp-items')) {
        items.classList.toggle('hid', collapsed);
      }
    });
  }
  function toggleGroup(tog) {
    const key = tog.getAttribute('data-key');
    const collapsed = !tog.classList.contains('collapsed');
    tog.classList.toggle('collapsed', collapsed);
    const items = tog.nextElementSibling;
    if (items && items.classList.contains('grp-items')) {
      items.classList.toggle('hid', collapsed);
    }
    try { localStorage.setItem(key, collapsed ? '1' : '0'); } catch (e) {}
  }

  
  
  
  
  
  const SB_COLLAPSE_KEY = 'grapeSidebarCollapsed';
  const SB_NARROW_MAX = 768;  

  function _isNarrowScreen() {
    return window.innerWidth <= SB_NARROW_MAX;
  }

  function initSidebarState() {
    const sb = $('sidebar');
    if (!sb) return;
    let collapsed = false;
    try { collapsed = localStorage.getItem(SB_COLLAPSE_KEY) === '1'; } catch (e) {}
    
    const shouldCollapse = !_isNarrowScreen() && collapsed;
    if (shouldCollapse) {
      
      sb.classList.add('no-transition');
    }
    sb.classList.toggle('collapsed', shouldCollapse);
    
    _updateToggleIcon(shouldCollapse);
    if (shouldCollapse) {
      
      const restore = () => sb.classList.remove('no-transition');
      if (window.requestAnimationFrame) {
        window.requestAnimationFrame(() => window.requestAnimationFrame(restore));
      } else {
        setTimeout(restore, 0);
      }
    }
  }

  function _updateToggleIcon(collapsed) {
    const btn = $('sbToggle');
    if (!btn) return;
    btn.classList.toggle('collapsed', collapsed);
    btn.setAttribute?.('aria-expanded', String(_isNarrowScreen() ? $('sidebar').classList.contains('sb-drawer-open') : !collapsed));
  }

  
  function toggleSidebar(forceClose) {
    const sb = $('sidebar');
    if (!sb) return;
    if (_isNarrowScreen()) {
      
      const open = sb.classList.contains('sb-drawer-open');
      if (forceClose && !open) return;
      sb.classList.toggle('sb-drawer-open', !open);
      _updateToggleIcon(false);
      const ov = $('sbOverlay');
      if (ov) ov.classList.toggle('show', !open);
      return;
    }
    
    const collapsed = !sb.classList.contains('collapsed');
    sb.classList.toggle('collapsed', collapsed);
    _updateToggleIcon(collapsed);
    try { localStorage.setItem(SB_COLLAPSE_KEY, collapsed ? '1' : '0'); } catch (e) {}
  }

  
  let _sbWasNarrow = _isNarrowScreen();
  window.addEventListener('resize', () => {
    const nowNarrow = _isNarrowScreen();
    if (_sbWasNarrow !== nowNarrow) {
      _sbWasNarrow = nowNarrow;
      const sb = $('sidebar');
      if (sb) {
        sb.classList.remove('sb-drawer-open');
        if (!nowNarrow) {
          
          let collapsed = false;
          try { collapsed = localStorage.getItem(SB_COLLAPSE_KEY) === '1'; } catch (e) {}
          sb.classList.toggle('collapsed', collapsed);
          _updateToggleIcon(collapsed);
        } else {
          sb.classList.remove('collapsed');
          _updateToggleIcon(false);
        }
      }
      const ov = $('sbOverlay');
      if (ov) ov.classList.remove('show');
    }
  });

  
  
  
  function _bailRepoForbidden() {
    try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
    showToast(I18N.t('app.repo.forbidden') || '没有该仓库的访问权限，已切回仓库大厅');
    goToRepos();
  }

  
  
  
  
  function _sameRepoKey(a, b) {
    const _a = String(a || '');
    const _b = String(b || '');
    if (!_a || !_b) return false;
    
    
    
    const _prefixedA = stripRepoPrefix(_a) !== _a;
    const _prefixedB = stripRepoPrefix(_b) !== _b;
    if (_prefixedA !== _prefixedB) return false;
    return _a.toLowerCase() === _b.toLowerCase();
  }
  function _findManagedRepo(target) {
    const pool = (_sidebarReposAll || []).concat(
      (_cachedReposData && Array.isArray(_cachedReposData.repos)) ? _cachedReposData.repos : []
    );
    for (let i = 0; i < pool.length; i++) {
      const r = pool[i] || {};
      if (_sameRepoKey(r.repo_key || r.repoKey, target) || _sameRepoKey(r.full_name || r.fullName, target)) {
        return r;
      }
    }
    return null;
  }
  function _ensureRepoForNav(targetRepoKey) {
    if (!targetRepoKey) return true;
    const cur = currentRepo();
    if (cur && (_sameRepoKey(cur.repoKey, targetRepoKey) || _sameRepoKey(cur.fullName, targetRepoKey))) {
      return true;
    }
    const bare = stripRepoPrefix(String(targetRepoKey));
    const seg = bare.split('/');
    if (!bare || seg.length < 2) {
      showToast(I18N.t('events.cross_repo_unresolved') || '无法定位事件所属仓库，已中止跳转');
      return false;
    }
    
    
    
    const match = _findManagedRepo(targetRepoKey);
    if (!match) {
      showToast(I18N.t('events.cross_repo_unresolved') || '无法定位事件所属仓库，已中止跳转');
      return false;
    }
    const state = _defaultRepoState(match);
    if (!state) {
      showToast(I18N.t('events.cross_repo_unresolved') || '无法定位事件所属仓库，已中止跳转');
      return false;
    }
    if (!state.repoKey) state.repoKey = String(targetRepoKey);
    _applyRepoState(state);
    return true;
  }

  function nav(view, param, opts) {
    
    if (window.__PERM_TAB && view !== 'permissions') {
      window.__PERM_TAB = '';
      try {
        var _pl = (typeof I18N !== 'undefined' && I18N.getLang && I18N.getLang() === 'en') ? '/en' : '';
        window.history.replaceState(null, '', _pl + '/app/');
      } catch (_) {}
    }
    
    if (view === 'plugins' && !PLUGINS_ENABLED) view = 'dash';
    
    if (view === 'org-pipeline') view = 'organizations';
    
    const _navOpts = opts || {};
    if (view === 'pipe' && _navOpts.repoKey && !_ensureRepoForNav(_navOpts.repoKey)) {
      return;
    }
    window._pipeFocusStage = (view === 'pipe' && _navOpts.stage) ? String(_navOpts.stage) : '';
    
    _obExitMode();
    
    
    
    
    if (view === 'runtimes') _dismissEngineBanner();
    
    if (view === 'knowledge' && window._currentView === 'knowledge' && typeof _knowledgeVueApp !== 'undefined' && _knowledgeVueApp) {
      return;
    }
    let repo = currentRepo();
    
    
    
    
    
    if (repo && !_repoInScope(repo)) {
      try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
      repo = null;
    }
    
    var _repoDependentViews = ['dash', 'pipe', 'vod', 'issue', 'coding', 'qa', 'sre', 'chat', 'im-channel', 'skills', 'skill', 'knowledge', 'scene-market', 'scene-detail', 'scene-detail-local'];
    var _nonRepoViews = NO_REPO_VIEWS;
    
    
    if (opts && opts.orgEmpty && _repoDependentViews.indexOf(view) >= 0) {
      window._currentParam = param;
      _pushHistory(view, param);
      _renderOrgEmptyWorkspace(view);
      return;
    }
    if (!repo && _repoDependentViews.indexOf(view) >= 0) {
      
      
      
      if (!_hasVcsBinding()) {
        
        var _isZh = I18N.getLang() === 'zh';
        showToast(I18N.t('app.login.link_platform_first'));
        goToRepos();
        return;
      }
      
      
      
      
      
      
      ensureCurrentRepo(_sidebarReposAll && _sidebarReposAll.length ? _sidebarReposAll : undefined)
        .then(function (picked) {
          if (picked && picked.fullName) { nav(view, param, opts); return; }
          
          if (_orgScopeEmpty()) { _renderOrgEmptyWorkspace(view); return; }
          showToast(I18N.t('app.repo.pick_first') || '请先在仓库下拉里选择一个仓库');
          loadRepos();
        });
      return;
    }
    if (!repo && _nonRepoViews.indexOf(view) < 0) {
      ensureCurrentRepo(_sidebarReposAll && _sidebarReposAll.length ? _sidebarReposAll : undefined)
        .then(function (picked) {
          if (picked && picked.fullName) { nav(view, param, opts); return; }
          
          if (_orgScopeEmpty()) { _renderOrgEmptyWorkspace(view); return; }
          showToast(I18N.t('app.repo.pick_first') || '请先在仓库下拉里选择一个仓库');
          loadRepos();
        });
      return;
    }

    
    if (view !== 'chat' && typeof _chatStreamAbort !== 'undefined' && _chatStreamAbort) {
      _chatStreamAbort.abort();
      _chatStreamAbort = null;
    }
    
    if (view !== 'event' && typeof _convStreamAbort !== 'undefined' && _convStreamAbort) {
      _convStreamAbort.abort();
      _convStreamAbort = null;
    }
    
    
    if (view !== 'event' && typeof _stopEventPoll === 'function') {
      _stopEventPoll();
    }

    
    
    
    if (view === 'skill' && _isMissingSkillParam(param)) {
      showToast(I18N.t('common.invalid_param') || '缺少或无效的技能 ID，已返回技能列表');
      nav('skills');
      return;
    }

    
    
    if (view === 'scene-detail' && _isMissingSceneParam(param)) {
      try {
        if (window.history && window.history.replaceState) {
          window.history.replaceState(
            { view: 'scene-market', param: null, repo: currentRepo() }, '', '#scene-market');
        }
      } catch (e) {
        if (window.console && console.warn) console.warn('[scene-detail] hash self-heal failed', e);
      }
      if (window.console && console.warn) {
        console.warn('[scene-detail] missing scene id, fallback to scene market', param);
      }
      showToast(I18N.t('common.invalid_scene_param') || 'Loop 参数缺失，已返回 Loop 列表');
      nav('scene-market');
      return;
    }

    
    if (view === 'skill') {
      const _prev = window.history.state;
      window._skillDetailFrom = (_prev && _prev.view) ? {view: _prev.view, param: _prev.param || null} : null;
    }

    window._currentParam = param;
    _pushHistory(view, param, opts);

    document.querySelectorAll('.sb-nav a').forEach(a => a.classList.remove('act'));
    const navEl = $('nav-' + view);
    if (navEl) navEl.classList.add('act');
    
    let marketTab = false;
    if (!navEl && (view === 'skills' || view === 'skill' || view === 'scene-detail' || view === 'plugins')) {
      const marketNav = $('nav-scene-market');
      if (marketNav) {
        marketNav.classList.add('act');
        marketTab = true;
      }
    }
    document.querySelectorAll('.sb-nav a').forEach(a => {
      const o = a.getAttribute('onclick') || '';
      
      
      if (marketTab) return;
      if (param && o.includes("'" + param + "'")) a.classList.add('act');
      else if (!param && o === "nav('" + view + "')") a.classList.add('act');
    });
    
    const _actNav = document.querySelector('.sb-nav a.act');
    if (_actNav) {
      const _items = _actNav.closest('.grp-items');
      if (_items && _items.classList.contains('hid')) {
        const _tog = _items.previousElementSibling;
        if (_tog && _tog.classList.contains('grp-tog') && _tog.classList.contains('collapsed')) {
          toggleGroup(_tog);
        }
      }
    }

    const title = $('pageTitle');
    const repoTitle = $('repoTitle');
    const pc = $('pageContent');

    
    if (view !== 'knowledge' && typeof _knowledgeVueApp !== 'undefined' && _knowledgeVueApp) {
      try { _knowledgeVueApp.unmount(); } catch(e) {}
      _knowledgeVueApp = null;
    }
    
    if (view !== 'sandbox' && typeof _sandboxVueApp !== 'undefined' && _sandboxVueApp) {
      try { _sandboxVueApp.unmount(); } catch(e) {}
      _sandboxVueApp = null;
    }

    
    if (!(view === 'knowledge' && typeof _knowledgeVueApp !== 'undefined' && _knowledgeVueApp)) {
      pc.innerHTML = wbTinyLoadingHtml(I18N.t('common.loading'));
    }

    if (_refreshTimer) { clearInterval(_refreshTimer); _refreshTimer = null; }
    
    if (window._navAbortController) window._navAbortController.abort();
    window._navAbortController = new AbortController();
    window._navSignal = window._navAbortController.signal;
    window._tabSignal = null;  
    window._currentView = view;
    if (window.workbenchNavigation) window.workbenchNavigation.sync(view);
    if ($('sidebar').classList.contains('sb-drawer-open')) toggleSidebar(true);
    
    _showBindBannerIfNeeded();
    
    
    
    
    if (view !== 'runtimes' && _nonRepoViews.indexOf(view) >= 0) {
      _hideEngineBannerOnly();
      
      
      
      window._rtOpenPanelOnEnter = false;
    }
    
    
    if (view !== 'repos') {
      var sb = $('sidebar'); if (sb) sb.style.display = 'flex';
      var tb = $('tb'); if (tb) tb.style.display = 'flex';
      var mv = $('mainView'); if (mv) { mv.style.position = ''; mv.style.inset = ''; mv.style.zIndex = ''; }
    }
    
    if (view !== 'tasks' && typeof _stopScenePoll === 'function') _stopScenePoll();
    
    if (view !== 'observability' && typeof stopObsAuto === 'function') stopObsAuto();
    
    if (view !== 'chat' && typeof _stopOnboardPoll === 'function') _stopOnboardPoll();
    
    window._dashboardEditing = false;
    
    
    
    
    window._isCreateMode = false;

    if (repo) {
      
      
      if (!$('repoSelect') || $('repoSelect').options.length <= 1) initSidebarRepos();
      _updateRepoOrgBadge();
      if (_isTeamOrgContext()) {
        var _orgLink = _orgProjectLink();
        if (_isOrgRepo(repo)) {
          
          repoTitle.innerHTML = _orgLink;
        } else {
          
          var _linkedLabel = I18N.t('organizations.detail.repo_linked') || '关联仓库';
          repoTitle.innerHTML = _orgLink
            + '<span style="margin:0 8px;color:var(--t3)">/</span>'
            + '<span style="color:var(--t3);font-weight:500;margin-right:5px">' + _linkedLabel + '</span>'
            + _platformRepoLink(repo);
        }
      } else if (_isOrgRepo(repo)) {
        repoTitle.innerHTML = _orgProjectLink();
      } else {
        repoTitle.innerHTML = _platformRepoLink(repo);
      }
      
      if (_isTeamOrgContext()) {
        var _pt = $('pageTitle');
        if (_pt) _pt.textContent = '';
      }
    } else {
      repoTitle.textContent = '';
      _updateRepoOrgBadge();
    }

    
    function _noRepoPlaceholder() {
      return _repoEmptyPlaceholderHtml({ title: I18N.t('organizations.switch_org.no_repos') });
    }

    if (view === 'dash') {
      title.textContent = I18N.t('app.current_project');
      window._dashboardEditing = false;
      if (!repo) { pc.innerHTML = _noRepoPlaceholder(); return; }
      
      
      if (window._sceneListRepo !== (repo.fullName || '')) {
        window._sceneListRepo = repo.fullName || '';
        window._sceneListPage = 1;
        window._sceneListQ = '';
        window._sceneListOwner = '';
      }
      
      
      const loadDash = () => {
        
        
        if (!repo.owner || !repo.name) {
          pc.innerHTML = _noRepoPlaceholder();
          return Promise.resolve();
        }
        const _q = (window._sceneListQ || '').trim();
        const _qParam = _q ? '&q=' + encodeURIComponent(_q) : '';
        const _owner = (window._sceneListOwner || '').trim();
        const _ownerParam = _owner ? '&created_by=' + encodeURIComponent(_owner) : '';
        const _sort = window._sceneListSort || 'id';
        const _sortParam = _sort !== 'id' ? '&sort=' + encodeURIComponent(_sort) : '';
        const _scenePs = window._sceneListPageSize || PAGE_SIZE_DEFAULT;
        const _scenePageQs = _scenePs
          ? '&page=' + (window._sceneListPage || 1) + '&page_size=' + _scenePs
          : '';
        return Promise.all([
        API.get('/dashboard/' + repo.owner + '/' + repo.name),
        
        
        API.get('/scenes/with-pipeline?repo=' + encodeURIComponent(repo.owner + '/' + repo.name) + _scenePageQs + _qParam + _ownerParam + _sortParam),
      ]).then(([dashData, scenesData]) => {
        if (window._currentView !== 'dash') return;  
        
        if (window._dashboardEditing) return;
        
        window._sceneReload = loadDash;
        
        window._tried403Repos = null;
        dashData._scenes = scenesData.scenes || [];
        
        dashData._scenesTotal = (typeof scenesData.total === 'number') ? scenesData.total : (scenesData.scenes || []).length;
        
        
        dashData._scenesMineTotal = (typeof scenesData.mine_total === 'number') ? scenesData.mine_total : null;
        dashData._scenesAllTotal = (typeof scenesData.all_total === 'number') ? scenesData.all_total : null;
        
        dashData._pipelines = {};
        (scenesData.scenes || []).forEach(s => { dashData._pipelines[s.id] = s.pipeline || {}; });
        dashData._owner = repo.owner;
        dashData._name = repo.name;
        renderDashboard(dashData);
        
        _syncUserRoleByCapability(repo, dashData.role || 'Member');
      }).catch(e => {
        if (e.name === 'AbortError' && e.silent) return;  
        if (window._currentView !== 'dash') return;  
        
        if (window._dashboardEditing) { app.showToast && app.showToast(I18N.t('common.load_failed') + ': ' + errMsg(e)); return; }
        
        if (e.status === 403) {
          sessionStorage.removeItem('currentRepo');
          
          if (!window._tried403Repos) window._tried403Repos = [];
          
          window._tried403Repos.push(repo.repoKey || repo.fullName);
          window._tried403Repos.push(repo.fullName);
          
          
          
          
          var _MAX_403_SWITCH = 1;
          var _sel = $('repoSelect');
          if (window._tried403Repos.length <= _MAX_403_SWITCH && _sel && _sel.options.length > 1) {
            
            for (var i = 0; i < _sel.options.length; i++) {
              var v = _sel.options[i].value;
              if (v && v !== '__add__' && v !== repo.fullName && v !== repo.repoKey &&
                  window._tried403Repos.indexOf(v) < 0) {
                _sel.value = v;
                switchRepo(v);
                return;
              }
            }
          }
          
          window._tried403Repos = null;
          app.showToast && app.showToast(I18N.t('common.load_failed'), I18N.t('app.error.forbidden') || 'No accessible repository');
          goToRepos();
          return;
        }
        pc.innerHTML = '<div class="error">' + I18N.t('common.load_failed') + ': ' + errMsg(e) + '</div>';
      });
      };
      loadDash();
      _refreshTimer = setInterval(loadDash, 30000);
    } else if (view === 'pipe') {
      title.textContent = I18N.t('app.current_project');
      if (!repo) { pc.innerHTML = _noRepoPlaceholder(); return; }
      
      
      var _rkQs = (repo.repoKey && String(repo.repoKey).indexOf(':') > 0)
        ? ('?repo_key=' + encodeURIComponent(repo.repoKey)) : '';
      var _focusStage = window._pipeFocusStage;
      API.get('/pipeline/' + repo.owner + '/' + repo.name + _rkQs).then(d => { if (window._currentView !== 'pipe') return; renderPipeline(d, param, _focusStage); }).catch(e => {
        if (e.name === 'AbortError' && e.silent) return;
        if (window._currentView !== 'pipe') return;
        
        
        if (e.status === 403 || e.status === 404) { _bailRepoForbidden(); return; }
        pc.innerHTML = '<div class="error">' + I18N.t('common.load_failed') + ': ' + errMsg(e) + '</div>';
      });
      
      if (typeof startPipePolling === 'function') startPipePolling();
    } else if (['vod','issue','coding','qa','sre'].includes(view)) {
      title.textContent = I18N.t('app.current_project');
      if (!repo) { pc.innerHTML = _noRepoPlaceholder(); return; }
      var _agentQs = param ? '?issue_number=' + encodeURIComponent(param) : '';
      
      if (opts && opts.seq) _agentQs += (_agentQs ? '&' : '?') + 'seq=' + encodeURIComponent(opts.seq);
      API.get('/agents/' + view + '/' + repo.owner + '/' + repo.name + _agentQs).then(d => { if (window._currentView !== view) return; renderAgent(view, d); }).catch(e => {
        if (e.name === 'AbortError' && e.silent) return;
        if (window._currentView !== view) return;
        if (e.status === 403 || e.status === 404) { _bailRepoForbidden(); return; }
        pc.innerHTML = '<div class="error">' + I18N.t('common.load_failed') + ': ' + errMsg(e) + '</div>';
      });
    } else if (view === 'event') {
      
      
      if (!window._eventNavFromTask) {
        window._eventFromTask = null;
      }
      
      window._eventNavFromTask = false;
      title.textContent = I18N.t('app.current_project');
      API.get('/events/detail/' + param).then(d => { if (window._currentView !== 'event') return; renderEventDetail(d); }).catch(e => { if (e.name === 'AbortError' && e.silent) return; if (window._currentView !== 'event') return; pc.innerHTML = '<div class="error">' + I18N.t('common.load_failed') + ': ' + errMsg(e) + '</div>'; });
      
      if (typeof resumeConvTask === 'function') setTimeout(resumeConvTask, 500);
    } else if (view === 'chat') {
      title.textContent = I18N.t('app.current_project');
      _ensureViewFn('renderChat', function () {
        if (window._currentView !== 'chat') return;   
        renderChat(param || null);
      });
      
      if (typeof resumeChatTask === 'function') setTimeout(resumeChatTask, 500);
    } else if (view === 'im-channel') {
      title.textContent = I18N.t('app.nav.im_channel');
      _ensureViewFn('renderImChannel', function () { renderImChannel(); });
    } else if (view === 'tasks') {
      title.textContent = I18N.t('app.current_project');
      
      
      _ensureViewFn('renderTasks', function () { renderTasks(param); });
    } else if (view === 'settings') {
      title.textContent = I18N.t('app.current_project');
      _ensureViewFn('renderSettings', function () { renderSettings(param || 'gitcode'); });
    } else if (view === 'account') {
      title.textContent = I18N.t('app.account.center_title');
      
      repoTitle.textContent = '';
      
      _ensureViewFn('renderAccount', function () { renderAccount(param || 'profile'); });
    } else if (view === 'permissions') {
      title.textContent = I18N.t('permissions.title');
      repoTitle.textContent = '';
      var _permSb = $('sidebar'); if (_permSb) _permSb.style.display = 'none';
      _ensureViewFn('renderPermissions', function () { renderPermissions(param || 'org'); });
    } else if (view === 'organizations') {
      title.textContent = param
        ? (I18N.t('organizations.workbench.title') || '空间详情')
        : (I18N.t('app.nav.organizations') || '组织管理');
      repoTitle.textContent = '';
      
      
      
      var _orgSb = $('sidebar'); if (_orgSb) _orgSb.style.display = 'none';
      var _orgCreateOnly = param === '__create__';
      var _orgDetailId = _orgCreateOnly ? '' : (param || localStorage.getItem('current_org_id') || '');
      _ensureViewFn('renderOrganizations', function () {
        renderOrganizations(_orgDetailId, _orgCreateOnly);
      });
    } else if (view === 'my-feedback') {
      title.textContent = '我的反馈';
      _ensureViewFn('renderMyFeedback', function () { renderMyFeedback(); });
    } else if (view === 'my-feedback-detail') {
      title.textContent = '反馈详情';
      renderMyFeedbackDetail(param);
    } else if (view === 'skills') {
      title.textContent = I18N.t('app.current_project');
      renderSkills();
    } else if (view === 'plugins') {
      
      
      title.textContent = I18N.t('app.current_project');
      _ensureViewFn('renderPlugins', function () {
        if (window._currentView !== 'plugins') return;
        renderPlugins(param);
      });
    } else if (view === 'knowledge') {
      title.textContent = I18N.t('app.current_project');
      if (typeof _knowledgeVueApp === 'undefined' || !_knowledgeVueApp) {
        renderKnowledge();
      }
    } else if (view === 'sandbox') {
      title.textContent = I18N.t('app.current_project');
      renderSandbox();  
    } else if (view === 'runtimes') {
      title.textContent = I18N.t('app.current_project');
      renderRuntimes();  
    } else if (view === 'observability') {
      title.textContent = I18N.t('app.current_project');
      
      renderObservability(param);
    } else if (view === 'repos') {
      title.textContent = I18N.t('app.current_project');
      goToRepos();
    } else if (view === 'skill') {
      title.textContent = I18N.t('app.current_project');
      const _cr = currentRepo();
      const _qs = _cr && _cr.fullName ? '?repo=' + encodeURIComponent(_cr.fullName) : '';
      API.get('/skills/by-id/' + encodeURIComponent(param) + _qs)
        .then(d => { if (window._currentView !== 'skill') return; renderSkillDetail(d); })
        .catch(e => {
          if (e.name === 'AbortError' && e.silent) return;
          if (window._currentView !== 'skill') return;
          
          if (e.status === 400) {
            pc.innerHTML = '<div class="error">' + (I18N.t('common.invalid_param') || '缺少或无效的技能 ID') + '</div>';
            return;
          }
          pc.innerHTML = '<div class="error">' + I18N.t('common.load_failed') + ': ' + errMsg(e) + '</div>';
        });
    } else if (view === 'skill-sub') {
      
      title.textContent = I18N.t('app.current_project');
      API.get('/skills/package-sub/' + param).then(d => { if (window._currentView !== 'skill-sub') return; renderSkillDetail(d); }).catch(e => { if (e.name === 'AbortError' && e.silent) return; if (window._currentView !== 'skill-sub') return; pc.innerHTML = '<div class="error">' + I18N.t('common.load_failed') + ': ' + errMsg(e) + '</div>'; });
    } else if (view === 'scene-market') {
      title.textContent = I18N.t('app.current_project');
      renderSceneMarket();
    } else if (view === 'scene-detail') {
      title.textContent = I18N.t('app.current_project');
      renderSceneDetail(param);
    } else if (view === 'scene-detail-local') {
      title.textContent = I18N.t('app.current_project');
      renderSceneDetailLocal(param);
    } else if (view === 'autopilot') {
      title.textContent = I18N.t('app.current_project');
      renderAutopilot();
    } else if (view === 'autopilot-detail') {
      title.textContent = I18N.t('app.current_project');
      renderAutopilotDetail(param);
    }

    
    
    if (repo && _isTeamOrgContext() &&
        ['organizations', 'org-pipeline', 'repos', 'account', 'settings'].indexOf(view) < 0) {
      title.textContent = '';
    }
  }

  
  window.addEventListener('popstate', (e) => {
    const s = e.state;
    _replaying = true;
    try {
      
      if (s && s.repo && s.repo.fullName) {
        const cur = currentRepo();
        if (!cur || cur.fullName !== s.repo.fullName) {
          _applyRepoState(s.repo, { keepOrgContext: true });
        }
      }
      if (s && s.view === 'repos') goToRepos();          
      else if (s && s.view) nav(s.view, s.param, { seq: s.seq });
      else {
        
        const hash = window.location.hash;
        if (hash && hash.length > 1) {
          const parts = hash.substring(1).split('/');
          const view = parts[0];
          const noRepoViews = NO_REPO_VIEWS;
          if (noRepoViews.includes(view) || currentRepo()) {
            nav(view, parts[1] ? decodeURIComponent(parts[1]) : undefined,
              parts[2] ? { seq: decodeURIComponent(parts[2]) } : undefined);
          } else if (currentRepo()) {
            nav(_defaultView());
          } else {
            goToRepos();
          }
        } else if (currentRepo()) {
          nav(_defaultView());
        } else {
          goToRepos();                                  
        }
      }
    } finally {
      _replaying = false;
    }
  });

  function oauthLogin(provider) {
    
    
    
    
    if (_oauthConfiguredMap && _oauthConfiguredMap[provider] === false) {
      var _nm0 = platformLabelOf(provider);
      var _lt0 = I18N.t('app.login.oauth_view_config_help', null, '查看配置帮助');
      showToast(
        I18N.t('app.login.oauth_not_configured', {name: _nm0}, _nm0 + ' OAuth 未配置，' + _nm0 + ' 登录暂不可用'),
        I18N.t('app.login.oauth_not_configured_hint', {name: _nm0}, '请使用用户名+密码注册登录'),
        6000,
        {text: _lt0, url: _oauthDocUrl(provider)}
      );
      return;
    }
    
    
    API.get('/auth/login/' + provider + '?lang=' + I18N.getLang() + '&mode=login').then(function(d) {
      if (d.redirect_url) window.location.href = d.redirect_url;
    }).catch(function(e) {
      
      
      
      var _isNotConfigured = e && e.status === 400 &&
        /未配置|not configured/i.test(String(e.message || (e.detail && e.detail.message) || ''));
      if (!_isNotConfigured) {
        showToast(I18N.t('app.login.oauth_request_failed', null, errMsg(e) || '请求失败，请稍后重试'), '', 4000);
        return;
      }
      
      var _nm = platformLabelOf(provider);
      var _doc = {
        gitcode: '/static/help.html#/developer/01-gitcode-integration',
        github: '/static/help.html#/developer/02-github-integration'
      }[provider] || '/static/help.html';
      var _linkText = I18N.t('app.login.oauth_view_config_help', null, '查看配置帮助');
      showToast(
        I18N.t('app.login.oauth_not_configured', {name: _nm}, _nm + ' OAuth 未配置，' + _nm + ' 登录暂不可用'),
        I18N.t('app.login.oauth_not_configured_hint', {name: _nm}, '请使用用户名+密码注册登录'),
        6000,
        {text: _linkText, url: _doc}
      );
    });
  }

  
  
  var _oauthConfiguredMap = null;

  
  
  
  
  
  
  
  (function _applyInjectedOAuthState() {
    try {
      var inj = window.__OAUTH_CONFIGURED__;
      if (!inj || typeof inj !== 'object') return;
      var container = document.getElementById('oauthBtns');
      if (!container) return;
      var anyUnconfigured = false;
      Object.keys(inj).forEach(function(provider) {
        var key = "app.oauthLogin('" + provider + "')";
        var btns = container.querySelectorAll('.oauth-btn');
        for (var i = 0; i < btns.length; i++) {
          if ((btns[i].getAttribute('onclick') || '').indexOf(key) >= 0) {
            if (inj[provider]) btns[i].removeAttribute('aria-disabled');
            else { btns[i].setAttribute('aria-disabled', 'true'); anyUnconfigured = true; }
            break;
          }
        }
      });
      if (anyUnconfigured) {
        var providers = Object.keys(inj).map(function(k) {
          return { provider: k, name: platformLabelOf(k), configured: !!inj[k] };
        });
        _renderOAuthUnconfiguredHint(container, providers);
      }
    } catch (e) {   }
  })();

  function _oauthDocUrl(provider) {
    return {
      gitcode: '/static/help.html#/developer/01-gitcode-integration',
      github: '/static/help.html#/developer/02-github-integration'
    }[provider] || '/static/help.html';
  }

  
  var _OAUTH_ICONS = {
    gitcode: '<svg width="16" height="16" viewBox="0 0 1024 1024" fill="currentColor"><path d="M472.746667 896.853333c-72.533333-8.106667-151.466667-39.253333-200.106667-78.08-27.306667-21.76-72.533333-71.253333-89.6-97.706666-51.626667-80.213333-72.533333-179.626667-57.173333-269.653334 15.36-86.613333 50.773333-154.453333 113.92-216.32 109.653333-107.52 285.44-141.653333 425.813333-82.346666 46.08 19.626667 90.453333 46.933333 108.8 66.986666 35.84 39.68 22.613333 104.106667-25.173333 128-20.48 9.813333-58.453333 10.24-72.96 0.853334-14.933333-9.386667-28.16-35.84-32-62.293334-1.706667-12.8-3.84-23.04-4.266667-23.04-0.853333 0-11.946667 5.973333-23.893333 13.226667-40.106667 23.466667-51.626667 26.88-113.066667 30.72-32.426667 1.706667-67.84 4.693333-78.933333 6.4-20.053333 2.56-44.373333-0.853333-83.2-13.226667l-20.48-6.4 0.853333 42.24c0.426667 40.96 0 43.093333-17.493333 79.36-22.613333 46.933333-30.72 75.52-34.56 117.333334-8.106667 100.693333 46.506667 175.36 150.613333 205.226666 67.413333 19.2 179.2 15.36 239.36-8.533333 58.026667-23.04 108.8-76.8 108.8-114.773333 0-15.786667-20.053333-35.84-41.813333-40.96-8.96-2.56-43.946667-5.546667-77.226667-6.826667-69.973333-2.986667-119.04-9.386667-132.266667-18.346667-13.653333-8.533333-20.48-33.28-14.506666-51.2 5.973333-19.2 15.786667-27.306667 43.946666-37.973333 19.2-7.253333 33.28-8.533333 88.746667-8.533333 118.613333 0 174.08 14.933333 217.6 58.453333 49.92 50.346667 55.466667 127.146667 13.226667 194.986667-62.293333 99.84-135.68 156.586667-235.52 182.613333-33.706667 8.96-122.453333 14.933333-158.72 10.666667z"/></svg>',
    github: '<svg width="16" height="16" viewBox="0 0 1024 1024" fill="currentColor"><path d="M512 42.666667A464.64 464.64 0 0 0 42.666667 502.186667 460.373333 460.373333 0 0 0 363.52 938.666667c23.466667 4.266667 32-9.813333 32-22.186667v-78.08c-130.56 27.733333-158.293333-61.44-158.293333-61.44a122.026667 122.026667 0 0 0-52.053334-67.413333c-42.666667-28.16 3.413333-27.733333 3.413334-27.733334a98.56 98.56 0 0 1 71.68 47.36 101.12 101.12 0 0 0 136.533333 37.973334 99.413333 99.413333 0 0 1 29.866667-61.44c-104.106667-11.52-213.333333-50.773333-213.333334-226.986667a177.066667 177.066667 0 0 1 47.36-124.16 161.28 161.28 0 0 1 4.693334-121.173333s39.68-12.373333 128 46.933333a455.68 455.68 0 0 1 234.666666 0c89.6-59.306667 128-46.933333 128-46.933333a161.28 161.28 0 0 1 4.693334 121.173333A177.066667 177.066667 0 0 1 810.666667 477.866667c0 176.64-110.08 215.466667-213.333334 226.986666a106.666667 106.666667 0 0 1 32 85.333334v125.866666c0 14.933333 8.533333 26.88 32 22.186667A460.8 460.8 0 0 0 981.333333 502.186667 464.64 464.64 0 0 0 512 42.666667"/></svg>'
  };

  function _oauthIcon(provider, name) {
    
    if (_OAUTH_ICONS[provider]) return _OAUTH_ICONS[provider];
    var letter = (name || provider || '?')[0].toUpperCase();
    return '<span style="display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;font-size:11px;font-weight:700;line-height:1">' + _esc(letter) + '</span>';
  }

  function renderOAuthButtons() {
    var container = document.getElementById('oauthBtns');
    var section = document.getElementById('oauthSection');
    if (!container) return;
    API.get('/auth/providers').then(function(d) {
      var providers = d.providers || [];
      
      if (providers.length === 0) {
        if (section) section.style.display = '';  
        return;
      }
      
      _oauthConfiguredMap = {};
      providers.forEach(function(p) {
        _oauthConfiguredMap[p.provider] = !!p.configured;
      });
      
      
      
      
      
      var _de = document.documentElement;
      providers.forEach(function(p) {
        var _cls = 'oauth-' + p.provider + '-not-configured';
        if (p.configured) _de.classList.remove(_cls);
        else _de.classList.add(_cls);
      });
      
      _de.classList.toggle('oauth-configured', providers.every(function(p) { return !!p.configured; }));
      
      
      
      
      if (document.getElementById('loginVueHost')) {
        try {
          window.dispatchEvent(new CustomEvent('grape:oauth-providers', { detail: { providers: providers } }));
        } catch (e) {   }
        return;
      }
      
      var existingBtns = container.querySelectorAll('.oauth-btn');
      var existingNames = Array.prototype.map.call(existingBtns, function(b) {
        return b.getAttribute('onclick') || '';
      });
      var needsRender = providers.length !== existingBtns.length;
      if (!needsRender) {
        for (var i = 0; i < providers.length; i++) {
          var key = "app.oauthLogin('" + providers[i].provider + "')";
          if (existingNames[i].indexOf(key) === -1) { needsRender = true; break; }
        }
      }
      if (needsRender) {
        container.innerHTML = providers.map(function(p) {
          var icon = _oauthIcon(p.provider, p.name);
          var i18nKey = 'app.login.' + p.provider + '_login';
          
          
          var _brandColor = (typeof window.platformColor === 'function' && window.platformColor(p.provider))
            || p.brand_color || '';
          var brandVar = _brandColor ? ' style="--brand:' + _brandColor + '"' : '';
          var ariaVar = p.configured ? '' : ' aria-disabled="true"';
          return '<button class="oauth-btn" onclick="app.oauthLogin(\'' + p.provider + '\')"' + ariaVar + brandVar + '>'
            + icon + '<span data-i18n="' + i18nKey + '">' + p.name + '</span></button>';
        }).join('');
        if (typeof I18N !== 'undefined' && I18N.apply) I18N.apply();
      } else {
        
        providers.forEach(function(p) {
          var key = "app.oauthLogin('" + p.provider + "')";
          for (var j = 0; j < existingBtns.length; j++) {
            if ((existingBtns[j].getAttribute('onclick') || '').indexOf(key) >= 0) {
              if (p.configured) existingBtns[j].removeAttribute('aria-disabled');
              else existingBtns[j].setAttribute('aria-disabled', 'true');
              break;
            }
          }
        });
      }
      _renderOAuthUnconfiguredHint(container, providers);
    }).catch(function() {   });
  }

  
  
  
  
  
  function _renderOAuthUnconfiguredHint(container, providers) {
    var el = document.getElementById('oauthUnconfiguredHint');
    if (!el) return;
    var unconfigured = providers.filter(function(p) { return !p.configured; });
    if (unconfigured.length === 0) {
      el.style.display = 'none';
      return;
    }
    var names = unconfigured.map(function(p) {
      return (p.name || platformLabelOf(p.provider));
    }).join(' / ');
    var linkText = I18N.t('app.login.oauth_view_config_help', null, '查看配置帮助');
    var hint = I18N.t('app.login.oauth_needs_config', {name: names},
      names + ' 登录需要管理员先配置 OAuth 后才能使用');
    
    var span = el.querySelector('span[data-i18n="app.login.oauth_needs_config"], span[data-i18n="app.login.oauth_needs_config_generic"]');
    if (span) {
      
      
      span.setAttribute('data-i18n', 'app.login.oauth_needs_config');
      span.setAttribute('data-i18n-vars', JSON.stringify({name: names}));
      span.textContent = hint;
    }
    var a = el.querySelector('a');
    if (a) {
      a.setAttribute('href', _oauthDocUrl(unconfigured[0].provider));
      var ls = a.querySelector('span[data-i18n="app.login.oauth_view_config_help"]');
      if (ls) ls.textContent = linkText;
    }
    el.style.display = '';
  }

  
  
  function _betaPlatformOptionsHtml() {
    
    
    var list = (Array.isArray(window.__OAUTH_PROVIDERS__) && window.__OAUTH_PROVIDERS__.length)
      ? window.__OAUTH_PROVIDERS__
      : [];
    
    return list.filter(function(p) { return p && p.provider && p.configured !== false; }).map(function(p) {
      return '<option value="' + _esc(p.provider) + '">' + _esc(p.name || p.provider) + '</option>';
    }).join('');
  }

  
function openBetaApply() {
    var isZh = I18N.getLang() === 'zh';
    var overlay = document.createElement('div');
    overlay.id = 'betaApplyModal';
    overlay.style.cssText = 'position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.25);backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);display:flex;align-items:center;justify-content:center;overflow-y:auto;padding:20px';
    var z = isZh;
    overlay.innerHTML = `
      <div style="background:var(--c,#fff);border-radius:16px;padding:32px;width:480px;max-width:90vw;box-shadow:0 12px 48px rgba(0,0,0,0.15);max-height:90vh;overflow-y:auto">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:20px">
          <h2 style="font-size:20px;font-weight:600">${I18N.t('app.login.beta_form_title')}</h2>
          <span onclick="app.closeBetaApply()" style="cursor:pointer;font-size:20px;color:var(--t3,#86868b);line-height:1">×</span>
        </div>
        <div style="font-size:13px;font-weight:600;color:var(--t2,#5b667b);margin-bottom:10px;padding-bottom:6px;border-bottom:1px solid var(--b,#f0f1f5)">${I18N.t('app.login.beta_form_basic_info')}</div>
        <div style="display:flex;flex-direction:column;gap:12px">
          <div>
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_platform')}</label>
            <select id="betaPlatform" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
              ${_betaPlatformOptionsHtml()}
            </select>
          </div>
          <div>
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_username')}</label>
            <div style="display:flex;gap:8px;align-items:stretch">
              <input id="betaAccountName" type="text" placeholder="${I18N.t('app.login.beta_form_username_placeholder')}" style="flex:1;min-width:0;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
              <button id="betaVerifyBtn" type="button" onclick="app.baVerifyAccount()" style="flex-shrink:0;white-space:nowrap;padding:0 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;background:var(--bg2,#f5f6f8);color:var(--a,#3168e0);font-size:12px;font-weight:600;cursor:pointer">${I18N.t('app.login.beta_verify_short', '自动回填')}</button>
            </div>
            <div id="betaAccountHint" style="font-size:11px;margin-top:4px"></div>
          </div>
          <div>
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_email')}</label>
            <input id="betaEmail" type="email" placeholder="user@example.com" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
          </div>
          <div id="betaCodeWrap" style="display:none">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_email_code')}</label>
            <div style="display:flex;gap:8px">
              <input id="betaCode" type="text" inputmode="numeric" maxlength="6" autocomplete="one-time-code" placeholder="${I18N.t('app.login.beta_form_email_code_placeholder')}" style="flex:1;min-width:0;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
              <button id="betaSendCodeBtn" type="button" onclick="app.sendBetaApplyCode()" style="flex-shrink:0;white-space:nowrap;padding:0 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;background:var(--c,#fff);color:#3168e0;font-size:12px;font-weight:600;cursor:pointer">${I18N.t('app.login.beta_form_send_code')}</button>
            </div>
            <div id="betaCodeMsg" style="display:none;font-size:11px;color:var(--r,#dc2828);margin-top:4px"></div>
            <div style="font-size:11px;color:var(--t3,#86868b);margin-top:4px">${I18N.t('app.login.beta_form_email_code_hint')}</div>
          </div>
          <div id="betaCodeSkipped" style="display:none;font-size:11px;color:var(--t3,#86868b)">${I18N.t('app.login.beta_form_email_code_skipped')}</div>
          <div>
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_phone')} <span style="font-size:10px;color:var(--t3,#a0a0a0)">(${I18N.t('app.login.beta_form_optional_lower')})</span></label>
            <input id="betaPhone" type="text" placeholder="${I18N.t('app.login.beta_form_optional')}" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
          </div>
        </div>
        <div style="font-size:13px;font-weight:600;color:var(--t2,#5b667b);margin:16px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--b,#f0f1f5)">${I18N.t('app.login.beta_form_identity')}</div>
        <div>
          <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:8px">${I18N.t('app.login.beta_form_identity_question')}</label>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <div class="ba-id-card" onclick="app.baSelectIdentity('student')" data-id="student" style="display:flex;align-items:center;gap:8px;padding:10px;border:2px solid var(--b,#e3e6ee);border-radius:10px;cursor:pointer;transition:all .15s"><span style="font-size:18px">🎓</span><div><div style="font-size:12px;font-weight:600;color:var(--t,#1d1d1f)">${I18N.t('app.login.beta_form_student')}</div><div style="font-size:10px;color:var(--t3,#86868b)">${I18N.t('app.login.beta_form_student_desc')}</div></div></div>
            <div class="ba-id-card" onclick="app.baSelectIdentity('enterprise')" data-id="enterprise" style="display:flex;align-items:center;gap:8px;padding:10px;border:2px solid var(--b,#e3e6ee);border-radius:10px;cursor:pointer;transition:all .15s"><span style="font-size:18px">🏢</span><div><div style="font-size:12px;font-weight:600;color:var(--t,#1d1d1f)">${I18N.t('app.login.beta_form_enterprise')}</div><div style="font-size:10px;color:var(--t3,#86868b)">${I18N.t('app.login.beta_form_enterprise_desc')}</div></div></div>
            <div class="ba-id-card" onclick="app.baSelectIdentity('opc')" data-id="opc" style="display:flex;align-items:center;gap:8px;padding:10px;border:2px solid var(--b,#e3e6ee);border-radius:10px;cursor:pointer;transition:all .15s"><span style="font-size:18px">💼</span><div><div style="font-size:12px;font-weight:600;color:var(--t,#1d1d1f)">OPC</div><div style="font-size:10px;color:var(--t3,#86868b)">${I18N.t('app.login.beta_form_opc_desc')}</div></div></div>
            <div class="ba-id-card" onclick="app.baSelectIdentity('other')" data-id="other" style="display:flex;align-items:center;gap:8px;padding:10px;border:2px solid var(--b,#e3e6ee);border-radius:10px;cursor:pointer;transition:all .15s"><span style="font-size:18px">📋</span><div><div style="font-size:12px;font-weight:600;color:var(--t,#1d1d1f)">${I18N.t('app.login.beta_form_other')}</div><div style="font-size:10px;color:var(--t3,#86868b)">${I18N.t('app.login.beta_form_other_identity_desc')}</div></div></div>
          </div>
        </div>
        <div id="baBranchStudent" style="overflow:hidden;max-height:0;opacity:0;transition:all .3s">
          <div style="margin-top:12px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_education')}</label>
            <div id="baEdu" style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${I18N.t('app.login.beta_form_edu_undergraduate')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_edu_undergraduate')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${I18N.t('app.login.beta_form_edu_master')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_edu_master')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${I18N.t('app.login.beta_form_edu_phd')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_edu_phd')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${I18N.t('app.login.beta_form_edu_teacher')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_edu_teacher')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${I18N.t('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${I18N.t('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_major')}</label>
            <div style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baMajor" value="${I18N.t('app.login.beta_form_major_cs')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_major_cs')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${I18N.t('app.login.beta_form_major_ai')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_major_ai')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${I18N.t('app.login.beta_form_major_data_science')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_major_data_science')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${I18N.t('app.login.beta_form_major_ee')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_major_ee_short')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${I18N.t('app.login.beta_form_major_other_stem')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_major_other_stem')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${I18N.t('app.login.beta_form_major_business')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_major_business')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${I18N.t('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${I18N.t('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
        </div>
        <div id="baBranchEnterprise" style="overflow:hidden;max-height:0;opacity:0;transition:all .3s">
          <div style="margin-top:12px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_company_size')}</label>
            <div id="baSize" style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="1-10人" onchange="app.baToggleOther(this)"> 1-10人</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="11-50人" onchange="app.baToggleOther(this)"> 11-50人</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="51-200人" onchange="app.baToggleOther(this)"> 51-200人</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="201-1000人" onchange="app.baToggleOther(this)"> 201-1000人</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="1000人以上" onchange="app.baToggleOther(this)"> 1000人+</label>
            </div>
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_role')}</label>
            <div id="baRole" style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${I18N.t('app.login.beta_form_role_developer')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_role_developer')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${I18N.t('app.login.beta_form_role_tech_lead')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_role_tech_lead')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${I18N.t('app.login.beta_form_role_pm')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_role_pm')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${I18N.t('app.login.beta_form_role_project_manager')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_role_project_manager')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${I18N.t('app.login.beta_form_role_manager')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_role_manager')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${I18N.t('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${I18N.t('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_use_cases_multi')}</label>
            <div style="display:flex;flex-wrap:wrap;gap:6px">
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${I18N.t('app.login.beta_form_case_software_dev')}"> ${I18N.t('app.login.beta_form_case_software_dev')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${I18N.t('app.login.beta_form_case_ai_agent')}"> ${I18N.t('app.login.beta_form_case_ai_agent')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${I18N.t('app.login.beta_form_case_automation_office')}"> ${I18N.t('app.login.beta_form_case_automation_office')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${I18N.t('app.login.beta_form_case_internal_tools')}"> ${I18N.t('app.login.beta_form_case_internal_tools')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${I18N.t('app.login.beta_form_case_data_analysis')}"> ${I18N.t('app.login.beta_form_case_data_analysis')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${I18N.t('app.login.beta_form_case_devops')}"> ${I18N.t('app.login.beta_form_case_devops')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${I18N.t('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${I18N.t('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
        </div>
        <div id="baBranchOpc" style="overflow:hidden;max-height:0;opacity:0;transition:all .3s">
          <div style="margin-top:12px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_occupation')}</label>
            <div id="baOcc" style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${I18N.t('app.login.beta_form_occ_software_it')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_occ_software_it')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="AI/Agent" onchange="app.baToggleOther(this)"> AI/Agent</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${I18N.t('app.login.beta_form_occ_ecommerce')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_occ_ecommerce')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${I18N.t('app.login.beta_form_occ_content_creation')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_occ_content')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="SaaS" onchange="app.baToggleOther(this)"> SaaS</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${I18N.t('app.login.beta_form_occ_consulting')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_occ_consulting')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${I18N.t('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${I18N.t('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_solve_cases_multi')}</label>
            <div style="display:flex;flex-wrap:wrap;gap:6px">
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${I18N.t('app.login.beta_form_case_product_dev')}"> ${I18N.t('app.login.beta_form_case_product_dev')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${I18N.t('app.login.beta_form_case_coding')}"> ${I18N.t('app.login.beta_form_case_coding')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${I18N.t('app.login.beta_form_case_agent_dev')}"> ${I18N.t('app.login.beta_form_case_agent_dev')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${I18N.t('app.login.beta_form_case_automation')}"> ${I18N.t('app.login.beta_form_case_automation')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${I18N.t('app.login.beta_form_case_content_prod')}"> ${I18N.t('app.login.beta_form_case_content_prod')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${I18N.t('app.login.beta_form_case_data')}"> ${I18N.t('app.login.beta_form_case_data')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${I18N.t('app.login.beta_form_case_operations')}"> ${I18N.t('app.login.beta_form_case_operations')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${I18N.t('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${I18N.t('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
        </div>
        <div id="baBranchOther" style="overflow:hidden;max-height:0;opacity:0;transition:all .3s">
          <div style="margin-top:12px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_desc')}</label>
            <input id="baOtherDesc" type="text" placeholder="${I18N.t('app.login.beta_form_desc_placeholder')}" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${I18N.t('app.login.beta_form_use_cases_multi')}</label>
            <div style="display:flex;flex-wrap:wrap;gap:6px">
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${I18N.t('app.login.beta_form_case_learning')}"> ${I18N.t('app.login.beta_form_case_learning')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${I18N.t('app.login.beta_form_case_work')}"> ${I18N.t('app.login.beta_form_case_work')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${I18N.t('app.login.beta_form_case_programming')}"> ${I18N.t('app.login.beta_form_case_programming')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${I18N.t('app.login.beta_form_case_startup')}"> ${I18N.t('app.login.beta_form_case_startup')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${I18N.t('app.login.beta_form_occ_content')}"> ${I18N.t('app.login.beta_form_occ_content')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${I18N.t('app.login.beta_form_case_data_short')}"> ${I18N.t('app.login.beta_form_case_data_short')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${I18N.t('app.login.beta_form_case_automation')}"> ${I18N.t('app.login.beta_form_case_automation')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${I18N.t('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${I18N.t('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${I18N.t('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
        </div>
        <div style="font-size:13px;font-weight:600;color:var(--t2,#5b667b);margin:16px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--b,#f0f1f5)">${I18N.t('app.login.beta_form_reason')} <span style="color:var(--r,#dc2828)">*</span></div>
        <textarea id="betaReason" rows="2" placeholder="${I18N.t('app.login.beta_form_reason_placeholder')}" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none;resize:vertical;font-family:inherit"></textarea>
        <button id="betaSubmitBtn" onclick="app.submitBetaApply()" style="width:100%;padding:12px;border:none;border-radius:10px;background:linear-gradient(135deg,#3168e0,#4f46e5);color:#fff;font-size:14px;font-weight:600;cursor:pointer;margin-top:8px">${I18N.t('app.login.beta_form_submit')}</button>
      </div>`;
    document.body.appendChild(overlay);
    
    _baConsumeVerifyParams();
    _baRestoreVerifyInModal();
    _baHookVerifyMessage();
    
    if (!(Array.isArray(window.__OAUTH_PROVIDERS__) && window.__OAUTH_PROVIDERS__.length)) {
      API.get('/auth/providers').then(function(d) {
        var list = (d && d.providers) || [];
        var sel = document.getElementById('betaPlatform');
        if (!sel || !list.length) return;
        var cur = sel.value;
        window.__OAUTH_PROVIDERS__ = list;
        sel.innerHTML = _betaPlatformOptionsHtml();
        if (list.some(function(p) { return p.provider === cur; })) sel.value = cur;
        _baScheduleAccountCheck();
      }).catch(function() {   });
    }
    
    _baRestoreForm();
    
    _baAccountCheckStatus = '';
    _baRenderAccountHint();
    _baScheduleAccountCheck();
    
    _betaInitEmailCode();
    overlay.addEventListener('input', function(ev) {
      _baSaveForm();
      if (ev.target && (ev.target.id === 'betaAccountName' || ev.target.id === 'betaPlatform')) _baScheduleAccountCheck();
    });
    overlay.addEventListener('change', function(ev) {
      _baSaveForm();
      if (ev.target && (ev.target.id === 'betaAccountName' || ev.target.id === 'betaPlatform')) _baScheduleAccountCheck();
    });
  }  var _baIdentity = '';
  var _BA_FORM_KEY = 'beta_apply_form';
  
  var _baEmailConfigured = null;
  var _baCodeCooldown = null;
  
  
  var _baAccountCheckStatus = '';
  var _baAccountCheckTimer = null;
  var _baAccountCheckWatchdog = null;
  var _baAccountCheckSeq = 0;
  
  var _baSubmitting = false;

  
  function closeBetaApply() {
    if (_baAccountCheckTimer) { clearTimeout(_baAccountCheckTimer); _baAccountCheckTimer = null; }
    if (_baAccountCheckWatchdog) { clearTimeout(_baAccountCheckWatchdog); _baAccountCheckWatchdog = null; }
    _baAccountCheckSeq++;
    _baAccountCheckStatus = '';
    _baSubmitting = false;
    var modal = document.getElementById('betaApplyModal');
    if (modal) modal.remove();
  }

  function _baPlatformName(provider) {
    var list = (Array.isArray(window.__OAUTH_PROVIDERS__) && window.__OAUTH_PROVIDERS__.length)
      ? window.__OAUTH_PROVIDERS__
      : [];
    for (var i = 0; i < list.length; i++) {
      if (list[i] && list[i].provider === provider) return list[i].name || provider;
    }
    return provider;
  }

  function _baRenderAccountHint() {
    var hint = document.getElementById('betaAccountHint');
    if (hint) {
      var platEl = document.getElementById('betaPlatform');
      var st = _baAccountCheckStatus;
      if (st === 'not_found') {
        hint.style.color = 'var(--r,#dc2828)';
        hint.textContent = I18N.t('app.login.beta_account_not_found',
          { platform: _baPlatformName(platEl ? platEl.value : '') });
      } else if (st === 'checking') {
        hint.style.color = 'var(--t3,#86868b)';
        hint.textContent = I18N.t('app.login.beta_account_checking');
      } else if (st === 'unknown') {
        hint.style.color = 'var(--t3,#86868b)';
        hint.textContent = I18N.t('app.login.beta_account_check_unknown');
      } else {
        hint.textContent = '';
      }
    }
    var btn = document.getElementById('betaSubmitBtn');
    if (btn) {
      var busy = _baSubmitting || _baAccountCheckStatus === 'checking' || _baAccountCheckStatus === 'not_found';
      btn.disabled = busy;
      btn.style.opacity = busy ? '0.6' : '';
      btn.style.cursor = busy ? 'not-allowed' : 'pointer';
    }
  }

  
  var _BA_ACCOUNT_CHECK_DEBOUNCE_MS = 600;
  var _BA_ACCOUNT_CHECK_TIMEOUT_MS = 5000;
  var _BA_ACCOUNT_CHECK_PATH = '/settings/beta-apply/check-account';

  
  function _baScheduleAccountCheck() {
    if (_baAccountCheckTimer) clearTimeout(_baAccountCheckTimer);
    if (_baAccountCheckWatchdog) clearTimeout(_baAccountCheckWatchdog);
    var platEl = document.getElementById('betaPlatform');
    var nameEl = document.getElementById('betaAccountName');
    var type = platEl ? platEl.value : '';
    var name = nameEl ? nameEl.value.trim() : '';
    var seq = ++_baAccountCheckSeq;
    if (!type || !name) {
      _baAccountCheckStatus = '';
      _baRenderAccountHint();
      return;
    }
    _baAccountCheckStatus = 'checking';
    _baRenderAccountHint();
    _baAccountCheckTimer = setTimeout(function() {
      
      
      
      
      var wd = setTimeout(function() {
        if (seq !== _baAccountCheckSeq) return;
        if (_baAccountCheckWatchdog === wd) _baAccountCheckWatchdog = null;
        _baAccountCheckSeq++;
        _baAccountCheckStatus = 'unknown';
        _baRenderAccountHint();
      }, _BA_ACCOUNT_CHECK_TIMEOUT_MS);
      _baAccountCheckWatchdog = wd;
      API.post(_BA_ACCOUNT_CHECK_PATH, { accountType: type, accountName: name })
        .then(function(d) {
          if (_baAccountCheckWatchdog === wd) { clearTimeout(wd); _baAccountCheckWatchdog = null; }
          if (seq !== _baAccountCheckSeq) return;
          var st = d && d.status ? d.status : 'unknown';
          _baAccountCheckStatus = (st === 'found' || st === 'not_found') ? st : 'unknown';
          _baRenderAccountHint();
        })
        .catch(function() {
          if (_baAccountCheckWatchdog === wd) { clearTimeout(wd); _baAccountCheckWatchdog = null; }
          if (seq !== _baAccountCheckSeq) return;
          _baAccountCheckStatus = 'unknown';
          _baRenderAccountHint();
        });
    }, _BA_ACCOUNT_CHECK_DEBOUNCE_MS);
  }

  function _baShowCodeWrap(show) {
    var wrap = document.getElementById('betaCodeWrap');
    var skipped = document.getElementById('betaCodeSkipped');
    if (wrap) wrap.style.display = show ? '' : 'none';
    if (skipped) skipped.style.display = show ? 'none' : '';
  }

  function _betaInitEmailCode() {
    _baEmailConfigured = null;
    
    
    _baShowCodeWrap(true);
    API.get('/auth/providers').then(function(d) {
      if (!d || typeof d.email_configured !== 'boolean') return;
      _baEmailConfigured = d.email_configured;
      _baShowCodeWrap(d.email_configured);
    }).catch(function() {   });
  }

  function _baStartCodeCooldown(btn) {
    var left = 60;
    if (_baCodeCooldown) clearInterval(_baCodeCooldown);
    btn.disabled = true;
    btn.textContent = I18N.t('app.login.beta_form_resend_code').replace('{n}', left);
    _baCodeCooldown = setInterval(function() {
      left--;
      if (left <= 0) {
        clearInterval(_baCodeCooldown);
        _baCodeCooldown = null;
        btn.disabled = false;
        btn.textContent = I18N.t('app.login.beta_form_send_code');
        return;
      }
      btn.textContent = I18N.t('app.login.beta_form_resend_code').replace('{n}', left);
    }, 1000);
  }

  
  function _baShowCodeMsg(msg) {
    var el = document.getElementById('betaCodeMsg');
    if (!el) return;
    el.textContent = msg || '';
    el.style.display = msg ? '' : 'none';
  }

  
  
  function sendBetaApplyCode() {
    var emailEl = document.getElementById('betaEmail');
    var btn = document.getElementById('betaSendCodeBtn');
    var email = emailEl ? emailEl.value.trim() : '';
    var idleLabel = btn ? I18N.t('app.login.beta_form_send_code') : '';
    _baShowCodeMsg('');
    if (!email) {
      _baShowCodeMsg(I18N.t('app.login.beta_email_required'));
      showToast(I18N.t('app.login.beta_email_required'));
      if (emailEl) emailEl.focus();
      return;
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      _baShowCodeMsg(I18N.t('app.login.beta_email_invalid'));
      showToast(I18N.t('app.login.beta_email_invalid'));
      if (emailEl) emailEl.focus();
      return;
    }
    if (btn) {
      btn.disabled = true;
      btn.textContent = I18N.t('app.login.beta_form_sending', null, '发送中…');
    }
    API.post('/settings/beta-apply/send-code', { email: email }).then(function(d) {
      if (d && d.email_configured === false) {
        _baEmailConfigured = false;
        _baShowCodeWrap(false);
        if (btn) { btn.disabled = false; btn.textContent = idleLabel; }
        showToast(d.message || I18N.t('app.login.beta_form_email_code_skipped'));
        return;
      }
      _baEmailConfigured = true;
      _baShowCodeWrap(true);
      if (btn) _baStartCodeCooldown(btn);
      showToast((d && d.message) || I18N.t('app.login.beta_form_code_sent'));
    }).catch(function(e) {
      var msg = I18N.t('app.login.beta_form_send_code_failed') + (errMsg(e) || e);
      if (btn) { btn.disabled = false; btn.textContent = idleLabel; }
      _baShowCodeMsg(msg);
      showToast(msg);
    });
  }

  function _baCollectFormData() {
    var modal = document.getElementById('betaApplyModal');
    if (!modal) return null;
    var data = {};
    
    
    ['betaPlatform','betaAccountName','betaEmail','betaPhone','betaReason'].forEach(function(id){
      var el = document.getElementById(id);
      if (el) data[id] = el.value;
    });
    data.identity = _baIdentity;
    ['baEdu','baMajor','baSize','baRole','baOcc'].forEach(function(name){
      var r = modal.querySelector('input[name="' + name + '"]:checked');
      if (r) data['r_' + name] = r.value;
    });
    ['baEdu','baMajor','baRole','baOcc'].forEach(function(name){
      var r = modal.querySelector('input[name="' + name + '"]:checked');
      if (r && (r.value === '其他' || r.value === 'Other')) {
        var t = r.parentElement.querySelector('.ba-other-text');
        if (t) data['ro_' + name] = t.value;
      }
    });
    ['baEntCase','baOpcCase','baOtherCase'].forEach(function(cls){
      var vals = [];
      modal.querySelectorAll('.' + cls + ':checked').forEach(function(cb){
        var item = { v: cb.value };
        if (cb.value === '其他' || cb.value === 'Other') {
          var t = cb.parentElement.querySelector('.ba-other-text');
          item.o = t ? t.value : '';
        }
        vals.push(item);
      });
      data['c_' + cls] = vals;
    });
    var desc = document.getElementById('baOtherDesc');
    if (desc) data.baOtherDesc = desc.value;
    return data;
  }
  function _baSaveForm() {
    var data = _baCollectFormData();
    if (data) { try { sessionStorage.setItem(_BA_FORM_KEY, JSON.stringify(data)); } catch(e) {} }
  }
  function _baRestoreForm() {
    var modal = document.getElementById('betaApplyModal');
    if (!modal) return;
    var raw;
    try { raw = sessionStorage.getItem(_BA_FORM_KEY); } catch(e) { return; }
    if (!raw) return;
    var data;
    try { data = JSON.parse(raw); } catch(e) { return; }
    ['betaPlatform','betaAccountName','betaEmail','betaPhone','betaReason'].forEach(function(id){
      var el = document.getElementById(id);
      if (el && data[id] !== undefined && data[id] !== '') el.value = data[id];
    });
    ['baEdu','baMajor','baSize','baRole','baOcc'].forEach(function(name){
      var val = data['r_' + name];
      if (val === undefined) return;
      var radios = modal.querySelectorAll('input[name="' + name + '"]');
      for (var i = 0; i < radios.length; i++) {
        if (radios[i].value === val) {
          radios[i].checked = true;
          if (radios[i].value === '其他' || radios[i].value === 'Other') {
            var t = radios[i].parentElement.querySelector('.ba-other-text');
            if (t) { t.style.display = 'inline-block'; if (data['ro_' + name] !== undefined) t.value = data['ro_' + name]; }
          }
          break;
        }
      }
    });
    ['baEntCase','baOpcCase','baOtherCase'].forEach(function(cls){
      var vals = data['c_' + cls];
      if (!Array.isArray(vals)) return;
      vals.forEach(function(item){
        var cbs = modal.querySelectorAll('.' + cls);
        for (var i = 0; i < cbs.length; i++) {
          if (cbs[i].value === item.v) {
            cbs[i].checked = true;
            if (cbs[i].value === '其他' || cbs[i].value === 'Other') {
              var t = cbs[i].parentElement.querySelector('.ba-other-text');
              if (t) { t.style.display = 'inline-block'; if (item.o) t.value = item.o; }
            }
            break;
          }
        }
      });
    });
    var desc = document.getElementById('baOtherDesc');
    if (desc && data.baOtherDesc !== undefined) desc.value = data.baOtherDesc;
    if (data.identity) { _baIdentity = data.identity; baSelectIdentity(data.identity); }
  }
  function _baClearForm() {
    try { sessionStorage.removeItem(_BA_FORM_KEY); } catch(e) {}
  }
  function baToggleOther(el) {
    if (el.type === 'radio') {
      var group = document.querySelectorAll('input[name="' + el.name + '"]');
      group.forEach(function(r) {
        var t = r.parentElement.querySelector('.ba-other-text');
        if (t) { t.style.display = 'none'; if (r.value !== '其他' && r.value !== 'Other') t.value = ''; }
      });
      if (el.checked && (el.value === '其他' || el.value === 'Other')) {
        var txt = el.parentElement.querySelector('.ba-other-text');
        if (txt) txt.style.display = 'inline-block';
      }
    } else {
      var txt = el.parentElement.querySelector('.ba-other-text');
      if (!txt) return;
      txt.style.display = el.checked ? 'inline-block' : 'none';
      if (!el.checked) txt.value = '';
    }
  }
  function baSelectIdentity(type) {
    _baIdentity = type;
    var modal = document.getElementById('betaApplyModal');
    if (!modal) return;
    modal.querySelectorAll('.ba-id-card').forEach(function(c) {
      c.style.borderColor = c.dataset.id === type ? '#3168e0' : 'var(--b,#e3e6ee)';
      c.style.background = c.dataset.id === type ? 'rgba(49,104,224,0.04)' : 'transparent';
    });
    ['Student','Enterprise','Opc','Other'].forEach(function(s) {
      var el = document.getElementById('baBranch' + s);
      if (el) { el.style.maxHeight = '0'; el.style.opacity = '0'; }
    });
    var key = type.charAt(0).toUpperCase() + type.slice(1);
    var branch = document.getElementById('baBranch' + key);
    if (branch) { branch.style.maxHeight = '1000px'; branch.style.opacity = '1'; }
    _baSaveForm();
  }
  function _baRadio(name) {
    var c = document.querySelector('input[name="' + name + '"]:checked');
    return c ? c.value : '';
  }
  function _baChecks(cls) {
    var vals = [];
    document.querySelectorAll('.' + cls + ':checked').forEach(function(cb) {
      if (cb.value === '其他' || cb.value === 'Other') {
        var t = cb.parentElement.querySelector('.ba-other-text');
        vals.push(t && t.value.trim() ? t.value.trim() : cb.value);
      } else { vals.push(cb.value); }
    });
    return vals;
  }
  


var _baVerifyToken = '';

var _baVerifyMsgHooked = false;
function _baHookVerifyMessage() {
  
  
  if (_baVerifyMsgHooked) return;
  _baVerifyMsgHooked = true;
  window.addEventListener('message', function(ev) {
    if (!ev.origin || ev.origin !== window.location.origin) return;
    var d = ev.data;
    if (!d || d.type !== 'oauth_result' || d.action !== 'verify') return;
    if (!d.success || !d.verify_token) return;
    try {
      sessionStorage.setItem('ba_verify_token', d.verify_token);
      if (d.provider) sessionStorage.setItem('ba_verify_provider', d.provider);
      if (d.external_login) sessionStorage.setItem('ba_verify_login', d.external_login);
    } catch (e) {}
    _baRestoreVerifyInModal();
  });
}

function baVerifyAccount() {
  var type = document.getElementById('betaPlatform').value;
  if (!type) { showToast(I18N.t('app.login.beta_verify_need_platform', '请先选择平台')); return; }
  _baHookVerifyMessage();
  try { sessionStorage.setItem('ba_verify_pending', type); } catch (e) {}
  
  API.get('/auth/login/' + encodeURIComponent(type) + '?mode=verify&popup=true').then(function(d) {
    
    
    
    if (d && d.redirect_url) window.open(d.redirect_url, 'baVerifyOAuth',
      'width=520,height=640');
    else showToast(I18N.t('app.login.beta_verify_start_failed', '无法发起验证，请手动填写'));
  }).catch(function() {
    showToast(I18N.t('app.login.beta_verify_start_failed', '无法发起验证，请手动填写'));
  });
}

function _baConsumeVerifyParams() {
  
  
  
  
  
  var sp = new URLSearchParams(window.location.search);
  var tok = sp.get('verify_token');
  if (!tok) return;
  try {
    sessionStorage.setItem('ba_verify_token', tok);
    var prov = sp.get('verify_provider');
    if (prov) sessionStorage.setItem('ba_verify_provider', prov);
    var login = sp.get('verify_login');
    if (login) sessionStorage.setItem('ba_verify_login', login);
  } catch (e) {}
  try { window.history.replaceState(null, '', window.location.pathname); } catch (e) {}
}

function _baRestoreVerifyInModal() {
  
  var tok = null, prov = null, login = null;
  try {
    tok = sessionStorage.getItem('ba_verify_token');
    prov = sessionStorage.getItem('ba_verify_provider');
    login = sessionStorage.getItem('ba_verify_login');
  } catch (e) {}
  if (!tok) return;
  _baVerifyToken = tok;
  var sel = document.getElementById('betaPlatform');
  var inp = document.getElementById('betaAccountName');
  if (!sel || !inp) return;  
  if (prov && sel) { for (var i = 0; i < sel.options.length; i++) { if (sel.options[i].value === prov) { sel.selectedIndex = i; break; } } }
  if (inp && login) inp.value = login;
  if (inp) inp.disabled = true;
  if (sel) sel.disabled = true;
  var btn = document.getElementById('betaVerifyBtn');
  if (btn) btn.style.display = 'none';
  var hint = document.getElementById('betaAccountHint');
  if (hint) hint.innerHTML = I18N.t('app.login.beta_verify_locked', '已核验：账号已锁定') + (login ? '（' + _esc(login) + '）' : '');
  try {
    sessionStorage.removeItem('ba_verify_token');
    sessionStorage.removeItem('ba_verify_provider');
    sessionStorage.removeItem('ba_verify_login');
  } catch (e) {}
}

function submitBetaApply() {
    var isZh = I18N.getLang() === 'zh';
    var accountType = document.getElementById('betaPlatform').value;
    var accountName = document.getElementById('betaAccountName').value.trim();
    var email = document.getElementById('betaEmail').value.trim();
    var phone = (document.getElementById('betaPhone')||{}).value ? document.getElementById('betaPhone').value.trim() : '';
    var reason = document.getElementById('betaReason').value.trim();
    if (!accountName) { showToast(I18N.t('app.login.beta_username_required')); return; }
    
    if (_baAccountCheckStatus === 'not_found') { showToast(I18N.t('app.login.beta_username_not_found')); return; }
    if (_baAccountCheckStatus === 'checking') { showToast(I18N.t('app.login.beta_account_checking')); return; }
    if (!email) { showToast(I18N.t('app.login.beta_email_required')); return; }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) { showToast(I18N.t('app.login.beta_email_invalid')); return; }
    
    
    var codeEl = document.getElementById('betaCode');
    var emailCode = codeEl ? codeEl.value.trim() : '';
    if (_baEmailConfigured === true && !emailCode) { showToast(I18N.t('app.login.beta_email_code_required')); return; }
    if (!_baIdentity) { showToast(I18N.t('app.login.beta_select_identity')); return; }
    var survey = null;
    if (_baIdentity === 'student') {
      var edu = _baRadio('baEdu'), major = _baRadio('baMajor');
      if (edu === '其他' || edu === 'Other') { var _t = document.querySelector('input[name="baEdu"]:checked'); if (_t) { var _tt = _t.parentElement.querySelector('.ba-other-text'); edu = _tt && _tt.value.trim() ? _tt.value.trim() : ''; } if (!edu) { showToast(I18N.t('app.login.beta_enter_education')); return; } }
      if (!edu || !major) { showToast(I18N.t('app.login.beta_complete_education')); return; }
      if (major === '其他' || major === 'Other') { var _t2 = document.querySelector('input[name="baMajor"]:checked'); if (_t2) { var _tt2 = _t2.parentElement.querySelector('.ba-other-text'); major = _tt2 && _tt2.value.trim() ? _tt2.value.trim() : ''; } if (!major) { showToast(I18N.t('app.login.beta_enter_major')); return; } }
      survey = { identity: 'student', education: edu, major: major };
    } else if (_baIdentity === 'enterprise') {
      var size = _baRadio('baSize'), role = _baRadio('baRole'), cases = _baChecks('baEntCase');
      if (role === '其他' || role === 'Other') { var _t = document.querySelector('input[name="baRole"]:checked'); if (_t) { var _tt = _t.parentElement.querySelector('.ba-other-text'); role = _tt && _tt.value.trim() ? _tt.value.trim() : ''; } if (!role) { showToast(I18N.t('app.login.beta_enter_role')); return; } }
      if (!size || !role || cases.length === 0) { showToast(I18N.t('app.login.beta_complete_company')); return; }
      survey = { identity: 'enterprise', companySize: size, role: role, useCases: cases };
    } else if (_baIdentity === 'opc') {
      var occ = _baRadio('baOcc'), cases2 = _baChecks('baOpcCase');
      if (occ === '其他' || occ === 'Other') { var _t = document.querySelector('input[name="baOcc"]:checked'); if (_t) { var _tt = _t.parentElement.querySelector('.ba-other-text'); occ = _tt && _tt.value.trim() ? _tt.value.trim() : ''; } if (!occ) { showToast(I18N.t('app.login.beta_enter_occupation')); return; } }
      if (!occ || cases2.length === 0) { showToast(I18N.t('app.login.beta_complete_opc')); return; }
      survey = { identity: 'opc', occupation: occ, useCases: cases2 };
    } else if (_baIdentity === 'other') {
      var desc = (document.getElementById('baOtherDesc')||{}).value ? document.getElementById('baOtherDesc').value.trim() : '';
      var cases3 = _baChecks('baOtherCase');
      if (!desc || cases3.length === 0) { showToast(I18N.t('app.login.beta_complete_desc')); return; }
      survey = { identity: 'other', description: desc, useCases: cases3 };
    }
    
    
    if (!reason) { showToast(I18N.t('app.login.beta_form_reason_required')); return; }
    var btn = document.getElementById('betaSubmitBtn');
    _baSubmitting = true;
    btn.disabled = true; btn.textContent = I18N.t('app.login.beta_submitting');
    API.post('/settings/beta-apply/submit', {
      accountType: accountType, accountName: accountName, email: email,
      code: _baEmailConfigured === false ? '' : emailCode,
      identityType: _baIdentity, phone: phone, reason: reason, surveyData: survey,
      verifyToken: _baVerifyToken || ''
    }).then(function(d) {
      if (d.success) {
        _baSubmitting = false;
        showToast(d.message || I18N.t('app.login.beta_submitted'));
        _baClearForm();
        closeBetaApply();
      } else if (d.error) {
        _baSubmitting = false;
        showToast(d.error);
        btn.textContent = I18N.t('app.login.beta_submit');
        _baRenderAccountHint();
      } else {
        _baSubmitting = false;
        showToast(d.message || I18N.t('app.login.beta_submitted'));
        _baClearForm();
        closeBetaApply();
      }
    }).catch(function(e) {
      _baSubmitting = false;
      
      
      if (e && e.error_code === 'REASON_REQUIRED') {
        showToast(I18N.t('app.login.beta_form_reason_required'));
      } else if (e && e.error_code === 'BETA_APPLY_USERNAME_NOT_FOUND') {
        showToast(I18N.t('app.login.beta_username_not_found'));
      } else {
        showToast(I18N.t('app.login.beta_submit_failed_prefix') + (errMsg(e) || e));
      }
      btn.textContent = I18N.t('app.login.beta_submit');
      if (e && e.error_code === 'BETA_APPLY_USERNAME_NOT_FOUND') {
        _baAccountCheckStatus = 'not_found';
      }
      _baRenderAccountHint();
    });
  }

  
  
  

  

  
  

  
  function _setLoginBtnLoading(btn, loading) {
    if (!btn) return;
    if (loading) {
      btn.disabled = true;
      btn.dataset.originalHtml = btn.innerHTML;
      btn.innerHTML = '<div class="spinner"></div>';
    } else {
      btn.disabled = false;
      if (btn.dataset.originalHtml) btn.innerHTML = btn.dataset.originalHtml;
    }
  }

  
  var _loginEyeOpen = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
  var _loginEyeClosed = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';
  function _toggleLoginPwd(btn) {
    var el = $('loginPass');
    if (el.type === 'password') {
      el.type = 'text';
      btn.innerHTML = _loginEyeClosed;
      btn.setAttribute('aria-label', I18N.t('app.login.hide_password'));
    } else {
      el.type = 'password';
      btn.innerHTML = _loginEyeOpen;
      btn.setAttribute('aria-label', I18N.t('app.login.show_password'));
    }
  }

  
  function _clearLoginError(fieldId) {
    var el = $(fieldId);
    if (!el) return;
    if (el.getAttribute('aria-invalid') === 'true') {
      var errEl = $(fieldId + 'Err');
      if (errEl) { errEl.textContent = ''; errEl.style.display = 'none'; }
      el.removeAttribute('aria-invalid');
    }
  }

  
  function _blurValidateLogin(fieldId) {
    var el = $(fieldId);
    if (!el) return true;
    var val = el.value.trim();
    if (!val) return true; 
    _clearLoginError(fieldId);
    return true;
  }

  
  function _submitValidateLogin(fieldId) {
    var el = $(fieldId);
    var errEl = $(fieldId + 'Err');
    if (!el || !errEl) return true;
    var val = el.value.trim();
    var isZh = I18N.getLang() === 'zh';
    errEl.textContent = '';
    errEl.style.display = 'none';
    el.removeAttribute('aria-invalid');
    if (!val) {
      var label = fieldId === 'loginUser'
        ? I18N.t('app.login.login_user_required')
        : I18N.t('app.login.login_pass_required');
      errEl.textContent = label;
      errEl.style.display = 'block';
      el.setAttribute('aria-invalid', 'true');
      return false;
    }
    return true;
  }

  function pwdLogin() {
    
    var hasErr = false;
    if (!_submitValidateLogin('loginUser')) hasErr = true;
    if (!_submitValidateLogin('loginPass')) hasErr = true;
    if (hasErr) return;
    var u = $('loginUser').value.trim();
    var p = $('loginPass').value.trim();
    
    localStorage.removeItem('token');
    localStorage.removeItem('user');
    localStorage.removeItem('current_org_id');
    
    sessionStorage.removeItem('currentRepo');
    
    var btn = $('loginBtn');
    _setLoginBtnLoading(btn, true);
    API.post('/auth/login', {identifier: u, password: p, lang: I18N.getLang()}).then(d => {
      localStorage.setItem('token', d.token);
      localStorage.setItem('user', JSON.stringify(d.user));
      _setLoginBtnLoading(btn, false);
      API.scheduleProactiveRefresh();
      showApp();
    }).catch(e => {
      _setLoginBtnLoading(btn, false);
      var msg = e.message || 'Failed';
      var code = e.error_code || '';
      
      if (code === 'ACCOUNT_LOCKED' || msg.includes('锁定') || msg.includes('lock')) {
        showToast(_loginErrMsg(e));
      } else if (code === 'TOO_MANY_ATTEMPTS' || msg.includes('IP') || msg.includes('频繁')) {
        showToast(_loginErrMsg(e));
      } else if (msg.includes('验证码') || msg.includes('captcha') || msg.includes('人机')) {
        showToast(msg);
      } else if (msg.includes('白名单')) {
        _showWhitelistGuidance('gitcode', u);
      } else {
        showToast(_loginErrMsg(e));   
      }
    });
  }

  
  function saveProfile() {
    var nick = $('accNickname') ? $('accNickname').value.trim() : '';
    API.put('/auth/profile', {nickname: nick}).then(function() {
      showToast(I18N.t('app.login.save_success'));
    }).catch(function(e) { showToast(errMsg(e) || I18N.t('app.account.error_failed')); });
  }

  function showChangePassword() {
    var isZh = I18N.getLang()==='zh';
    var html = '<div style="display:flex;flex-direction:column;gap:8px">'
      + '<input class="obtn" id="cpCurr" type="password" placeholder="' + I18N.t('app.login.current_password') + '">'
      + '<input class="obtn" id="cpNew" type="password" placeholder="' + I18N.t('app.login.new_password') + '">'
      + '<input class="obtn" id="cpConfirm" type="password" placeholder="' + I18N.t('app.login.confirm_new_password') + '">'
      + '<button class="bt bt-p" onclick="app.doChangePassword()">' + I18N.t('app.login.confirm_change') + '</button>'
      + '</div>';
    showConfirm(html, null, {hideActions: true});
  }

  function doChangePassword() {
    var curr = $('cpCurr').value.trim();
    var np = $('cpNew').value.trim();
    var cp = $('cpConfirm').value.trim();
    if (!curr || !np || !cp) return showToast(I18N.t('app.login.fill_all_fields'));
    if (np !== cp) return showToast(I18N.t('app.login.password_mismatch'));
    
    
    if (window.isWeakPassword(np)) {
      return showToast(I18N.t('app.login.err_password_blocklist'));
    }
    API.post('/auth/change-password', {current_password: curr, new_password: np}).then(function(d) {
      if (d.token) { localStorage.setItem('token', d.token); API.setToken(d.token); }
      closeConfirm();
      showToast(I18N.t('app.login.password_changed'));
    }).catch(function(e) { showToast(errMsg(e) || I18N.t('app.account.error_failed')); });
  }

  function showSetPassword() {
    var isZh = I18N.getLang()==='zh';
    var html = '<div style="display:flex;flex-direction:column;gap:8px">'
      + '<p style="font-size:12px;color:var(--t2)">' + I18N.t('app.login.code_sent_to_email') + '</p>'
      + '<button class="bt bt-p" id="spSendBtn" onclick="app.sendSetPasswordCode()">' + I18N.t('app.login.send_code') + '</button>'
      + '<div id="spStep2" style="display:none;flex-direction:column;gap:8px">'
      + '<input class="obtn" id="spCode" type="text" placeholder="' + I18N.t('app.login.verification_code_short') + '">'
      + '<input class="obtn" id="spPwd" type="password" placeholder="' + I18N.t('app.login.new_password') + '">'
      + '<button class="bt bt-p" onclick="app.doSetPassword()">' + I18N.t('app.login.confirm_set') + '</button>'
      + '</div>'
      + '</div>';
    showConfirm(html, null, {hideActions: true});
  }

  function sendSetPasswordCode() {
    API.post('/auth/set-password/send-code').then(function() {
      showToast(I18N.t('app.login.code_sent'));
      var step2 = document.getElementById('spStep2');
      if (step2) step2.style.display = 'flex';
      var sendBtn = document.getElementById('spSendBtn');
      if (sendBtn) sendBtn.disabled = true;
    }).catch(function(e) { showToast(errMsg(e) || I18N.t('app.account.error_failed')); });
  }

  function doSetPassword() {
    var code = $('spCode').value.trim();
    var pwd = $('spPwd').value.trim();
    if (!code || !pwd) return showToast(I18N.t('app.login.fill_all_fields'));
    
    if (window.isWeakPassword(pwd)) {
      return showToast(I18N.t('app.login.err_password_blocklist'));
    }
    API.post('/auth/set-password', {code: code, new_password: pwd}).then(function() {
      closeConfirm();
      showToast(I18N.t('app.login.password_set'));
      renderSettings('account');
    }).catch(function(e) { showToast(errMsg(e) || I18N.t('app.account.error_failed')); });
  }

  
  
  
  
  var CE_ERR_KEY = {
    EMAIL_FORMAT: 'err_email_format',
    EMAIL_SAME: 'err_email_same',
    EMAIL_TAKEN: 'err_email_taken',
    CODE_INVALID: 'err_code_invalid',
    CODE_EXPIRED: 'err_code_expired',
    NEED_SECOND_FACTOR: 'err_need_second_factor',
    PASSWORD_INVALID: 'err_password_invalid'
  };

  function changeEmailErrMsg(e) {
    var code = (e && e.error_code) || '';
    var key = CE_ERR_KEY[code];
    if (key) {
      var full = 'app.login.' + key;
      var localized = I18N.t(full);
      if (localized && localized !== full) return localized;
    }
    return errMsg(e) || I18N.t('app.account.error_failed');
  }

  
  
  
  
  
  
  function _ceRenderFactor(factor) {
    var host = document.getElementById('ceFactor');
    if (!host) return;
    factor = factor || 'none';
    if (host.getAttribute('data-factor') === factor) return;
    host.setAttribute('data-factor', factor);
    if (factor === 'password') {
      host.innerHTML = '<input class="obtn" id="ceCurPwd" type="password" autocomplete="current-password" placeholder="'
        + I18N.t('app.login.current_password') + '">';
    } else if (factor === 'old_email_code') {
      host.innerHTML = '<input class="obtn" id="ceOldCode" type="text" maxlength="6"'
        + ' placeholder="' + I18N.t('app.login.old_email_code') + '">';
    } else {
      host.innerHTML = '';
    }
  }

  function showChangeEmail() {
    var isZh = I18N.getLang()==='zh';
    var html = '<div style="display:flex;flex-direction:column;gap:8px">'
      + '<div id="ceStep1" style="display:flex;flex-direction:column;gap:8px">'
      + '<input class="obtn" id="ceEmail" type="text" placeholder="' + I18N.t('app.login.new_email') + '">'
      + '<button class="bt bt-p" id="ceSendBtn" onclick="app.sendChangeEmailCode()">' + I18N.t('app.login.send_code') + '</button>'
      + '</div>'
      + '<div id="ceStep2" style="display:none;flex-direction:column;gap:8px">'
      + '<p style="font-size:12px;color:var(--t2)" id="ceHint">' + I18N.t('app.login.code_sent_new_email') + '</p>'
      + '<input class="obtn" id="ceCode" type="text" placeholder="' + I18N.t('app.login.verification_code_short') + '" maxlength="6">'
      
      + '<div id="ceFactor" style="display:flex;flex-direction:column;gap:8px"></div>'
      + '<button class="bt bt-p" onclick="app.doChangeEmail()">' + I18N.t('app.login.confirm_change_email') + '</button>'
      + '</div>'
      + '</div>';
    showConfirm(html, null, {hideActions: true});
  }

  function sendChangeEmailCode() {
    var email = $('ceEmail').value.trim();
    if (!email) return showToast(I18N.t('app.login.enter_email'));
    API.post('/auth/change-email/send-code', {new_email: email}).then(function(d) {
      showToast(I18N.t('app.login.code_sent'));
      var step1 = document.getElementById('ceStep1');
      var step2 = document.getElementById('ceStep2');
      if (step1) step1.style.display = 'none';
      if (step2) step2.style.display = 'flex';
      
      _ceRenderFactor(d && d.require_factor);
    }).catch(function(e) { showToast(changeEmailErrMsg(e)); });
  }

  function doChangeEmail() {
    var email = $('ceEmail').value.trim();
    var code = $('ceCode').value.trim();
    if (!email || !code) return showToast(I18N.t('app.login.fill_all_fields'));
    var body = {new_email: email, code: code};
    
    var pwdEl = document.getElementById('ceCurPwd');
    if (pwdEl) {
      var curPwd = pwdEl.value.trim();
      if (!curPwd) return showToast(I18N.t('app.login.fill_all_fields'));
      body.password = curPwd;
    }
    var oldCodeEl = document.getElementById('ceOldCode');
    if (oldCodeEl) {
      var oldCode = oldCodeEl.value.trim();
      if (!oldCode) return showToast(I18N.t('app.login.fill_all_fields'));
      body.old_email_code = oldCode;
    }
    API.post('/auth/change-email', body).then(function() {
      closeConfirm();
      showToast(I18N.t('app.login.email_changed'));
      renderSettings('account');
    }).catch(function(e) {
      
      
      if (e && e.error_code === 'NEED_SECOND_FACTOR') {
        _ceRenderFactor((e.detail && e.detail.require_factor) || e.require_factor);
      }
      showToast(changeEmailErrMsg(e));
    });
  }

  
  
  
  function _openBindModal(provider, allowPat) {
    if (typeof window.__grapeOnboardingOpenBind === 'function') {
      window.__grapeOnboardingOpenBind(provider);
      return;
    }
    if (typeof window.openBindDialog === 'function') {
      window.openBindDialog({ provider: provider, allowPat: allowPat !== false });
    }
  }

  function bindProvider(provider) {
    
    try {
      document.querySelectorAll('.ob-bind-card').forEach(function(c) { c.classList.add('bound'); });
      var _h = document.querySelector('.ob-hero');
      if (_h) _h.classList.add('ob-bound-done');
    } catch (e) {}
    
    _openBindModal(provider, true);
  }


  function _shellEmailDeliverable() {
    
    
    
    var p = (window.__grapeProfile || (window.G && G.user) || null);
    if (!p) {
      try { p = JSON.parse(localStorage.getItem('user') || 'null'); } catch (e) { p = null; }
    }
    if (p && typeof p.email_deliverable === 'boolean') return p.email_deliverable;
    var e = (p && p.email) || '';
    if (!e) return false;
    
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(String(e).toLowerCase())) return false;
    var d = String(e).toLowerCase().split('@')[1] || '';
    var priv = ['noreply.gitcode.com','no-reply.gitcode.com','noreply.github.com','noreply.gitee.com','noreply.gitlab.com','noreply.gitee.io','privaterelay.appleid.com'];
    for (var i = 0; i < priv.length; i++) {
      if (d === priv[i] || d.slice(-(priv[i].length + 1)) === '.' + priv[i] || d.slice(-priv[i].length) === priv[i]) return false;
    }
    return true;
  }

  function deleteAccount() {
    var isZh = I18N.getLang()==='zh';
    var html = '<div style="display:flex;flex-direction:column;gap:8px">'
      + '<p style="color:var(--r);font-size:12px">' + I18N.t('app.login.delete_account_warning') + '</p>'
      + '<div id="daStep1" style="display:flex;flex-direction:column;gap:8px">'
      + '<p style="font-size:12px;color:var(--t2)">' + I18N.t('app.login.choose_verify_method') + '</p>'
      + '<button class="bt bt-p" onclick="app._daChoosePwd()">' + I18N.t('app.login.verify_with_password') + '</button>'
      
      + ((_shellEmailDeliverable())
          ? '<button class="bt bt-s" onclick="app._daChooseCode()">' + I18N.t('app.login.verify_with_code') + '</button>'
          : '')
      + '</div>'
      + '<div id="daStepPwd" style="display:none;flex-direction:column;gap:8px">'
      + '<input class="obtn" id="daPwd" type="password" placeholder="' + I18N.t('app.login.enter_password') + '">'
      + '<button class="bt bt-p" style="background:var(--r)" onclick="app.doDeleteAccount()">' + I18N.t('app.login.confirm_delete_account') + '</button>'
      + '</div>'
      + '<div id="daStepCode" style="display:none;flex-direction:column;gap:8px">'
      + '<div style="display:flex;gap:8px"><button class="bt bt-s" onclick="app.sendDeleteAccountCode()">' + I18N.t('app.login.send_code') + '</button></div>'
      + '<input class="obtn" id="daCode" type="text" placeholder="' + I18N.t('app.login.verification_code_short') + '" maxlength="6">'
      + '<button class="bt bt-p" style="background:var(--r)" onclick="app.doDeleteAccount()">' + I18N.t('app.login.confirm_delete_account') + '</button>'
      + '</div>'
      + '</div>';
    showConfirm(html, null, {hideActions: true, danger: true});
  }

  function _daChoosePwd() {
    document.getElementById('daStep1').style.display = 'none';
    document.getElementById('daStepPwd').style.display = 'flex';
  }

  function _daChooseCode() {
    document.getElementById('daStep1').style.display = 'none';
    document.getElementById('daStepCode').style.display = 'flex';
  }

  function sendDeleteAccountCode() {
    API.post('/auth/delete-account/send-code').then(function() {
      showToast(I18N.t('app.login.code_sent'));
    }).catch(function(e) { showToast(errMsg(e) || I18N.t('app.account.error_failed')); });
  }

  function doDeleteAccount() {
    var pwd = $('daPwd').value.trim();
    var code = $('daCode').value.trim();
    if (!pwd && !code) return showToast(I18N.t('app.login.enter_password_or_code'));
    API.post('/auth/delete-account', {password: pwd, code: code}).then(function() {
      localStorage.removeItem('token');
      localStorage.removeItem('user');
      closeConfirm();
      showLogin();
      showToast(I18N.t('app.login.account_deleted'));
    }).catch(function(e) { showToast(errMsg(e) || I18N.t('app.account.error_failed')); });
  }

  
  
  
  var _STATIC_OAUTH_PROVIDERS = ['gitcode', 'github', 'gitee', 'gitlab', 'huawei', 'codearts'];
  
  var _OAUTH_PROVIDER_KEY_RE = /^[a-z][a-z0-9_-]{0,31}$/;
  function _isKnownOAuthProvider(p) {
    if (!p || !_OAUTH_PROVIDER_KEY_RE.test(p)) return false;
    var list = (typeof window !== 'undefined' && Array.isArray(window.__OAUTH_PROVIDERS__))
      ? window.__OAUTH_PROVIDERS__ : [];
    for (var i = 0; i < list.length; i++) {
      var k = list[i] && (list[i].provider || list[i]);
      if (k === p) return true;
    }
    return _STATIC_OAUTH_PROVIDERS.indexOf(p) >= 0;
  }

  
  
  
  function _safeDecodeParam(v) {
    if (v === null || v === undefined) return null;
    try {
      return decodeURIComponent(v);
    } catch (e) {
      return null;
    }
  }

  
  
  
  
  function _handleOAuthErrorParam(params) {
    var oauthError = params && typeof params.get === 'function' ? params.get('oauth_error') : null;
    if (!oauthError) return;
    var decoded = _safeDecodeParam(oauthError);
    if (decoded === null) {
      showToast(I18N.t('app.login.oauth_error_invalid_param', null, '授权回调参数无效'), 6000);
      return;
    }
    if (decoded.indexOf('WHITELIST:') === 0) {
      var parts = decoded.split(':');
      _showWhitelistGuidance(parts[1] || 'gitcode', parts[2] || '');
      return;
    }
    
    
    if (decoded === 'signup_closed') {
      _showSignupClosedGuidance();
      return;
    }
    var errorKey = 'app.login.oauth_error_' + decoded;
    var translated = I18N.t(errorKey);
    showToast(translated && translated !== errorKey ? translated : decoded, 6000);
  }

  function _showWhitelistGuidance(platform, prefillTicket) {
    
    if (!_isKnownOAuthProvider(platform)) return;
    var overlay = document.createElement('div');
    overlay.id = 'whitelistModal';
    overlay.style.cssText = 'position:fixed;inset:0;z-index:10001;background:rgba(0,0,0,0.35);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);display:flex;align-items:center;justify-content:center';
    var platName = (typeof window.platformLabel === 'function' && window.platformLabel(platform)) || platform;
    
    var _platQ = encodeURIComponent(platform).replace(/'/g, '%27');
    
    
    
    var _ticketQ = prefillTicket ? ('&prefill_ticket=' + encodeURIComponent(prefillTicket).replace(/'/g, '%27')) : '';
    overlay.innerHTML =
      '<div style="background:var(--c,#fff);border-radius:20px;padding:40px;text-align:center;width:400px;max-width:90vw;box-shadow:0 16px 64px rgba(0,0,0,0.25)">'
        + '<div style="font-size:48px;margin-bottom:16px">🔒</div>'
        + '<h2 style="font-size:18px;font-weight:700;color:var(--t,#1d1d1f);margin-bottom:8px">' + I18N.t('app.login.whitelist_title') + '</h2>'
        + '<p style="font-size:14px;color:var(--t2,#86868b);margin-bottom:6px">' + I18N.t('app.login.whitelist_desc', {platform: _esc(platName), username: ' '}) + '</p>'
        + '<p style="font-size:14px;color:var(--t2,#86868b);margin-bottom:24px">' + I18N.t('app.login.whitelist_apply_hint') + '</p>'
        + '<div style="display:flex;gap:8px;justify-content:center">'
          + '<button onclick="window.location.href=\'/static/beta-apply.html?platform=' + _platQ + _ticketQ + '\'" style="padding:12px 32px;border:none;border-radius:12px;background:linear-gradient(135deg,#3168e0,#4f46e5);color:#fff;font-size:14px;font-weight:600;cursor:pointer">' + I18N.t('app.login.whitelist_apply_btn') + '</button>'
          + '<button onclick="document.getElementById(\'whitelistModal\').remove()" style="padding:12px 24px;border:1px solid var(--b,#e3e6ee);border-radius:12px;background:transparent;color:var(--t,#1d1d1f);font-size:14px;font-weight:500;cursor:pointer">' + I18N.t('common.close') + '</button>'
        + '</div>'
      + '</div>';
    document.body.appendChild(overlay);
    overlay.addEventListener('click', function(e) { if (e.target === overlay) overlay.remove(); });
  }

  
  
  
  
  
  function _showSignupClosedGuidance() {
    var overlay = document.createElement('div');
    overlay.id = 'signupClosedModal';
    overlay.style.cssText = 'position:fixed;inset:0;z-index:10001;background:rgba(0,0,0,0.35);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);display:flex;align-items:center;justify-content:center';
    overlay.innerHTML =
      '<div style="background:var(--c,#fff);border-radius:20px;padding:40px;text-align:center;width:400px;max-width:90vw;box-shadow:0 16px 64px rgba(0,0,0,0.25)">'
        + '<div style="font-size:48px;margin-bottom:16px">🔒</div>'
        + '<h2 style="font-size:18px;font-weight:700;color:var(--t,#1d1d1f);margin-bottom:8px">' + I18N.t('app.login.signup_closed_title') + '</h2>'
        + '<p style="font-size:14px;color:var(--t2,#86868b);margin-bottom:6px">' + I18N.t('app.login.oauth_error_signup_closed') + '</p>'
        + '<p style="font-size:14px;color:var(--t2,#86868b);margin-bottom:24px">' + I18N.t('app.login.signup_closed_hint') + '</p>'
        + '<div style="display:flex;justify-content:center">'
          + '<button onclick="document.getElementById(\'signupClosedModal\').remove()" style="padding:12px 32px;border:1px solid var(--b,#e3e6ee);border-radius:12px;background:var(--c,#fff);color:var(--t,#1d1d1f);font-size:14px;font-weight:500;cursor:pointer">' + I18N.t('common.close') + '</button>'
        + '</div>'
      + '</div>';
    document.body.appendChild(overlay);
    overlay.addEventListener('click', function(e) { if (e.target === overlay) overlay.remove(); });
  }

  function logout() {
    
    const _token = localStorage.getItem('token');
    if (_token) {
      fetch('/api/auth/logout', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + _token},
        credentials: 'same-origin',
      }).catch(() => {});
    }
    
    localStorage.removeItem('token');
    localStorage.removeItem('user');
    localStorage.removeItem('currentRepo');
    localStorage.removeItem('current_org_id');
    sessionStorage.removeItem('currentRepo');
    localStorage.removeItem(REPO_CACHE_KEY);
    
    if (window.location.hash && window.location.hash.length > 1) {
      if (window.history.replaceState) {
        window.history.replaceState(null, '', window.location.pathname);
      }
    }
    API.scheduleProactiveRefresh();  
    
    showLogin();
  }

  
  
  function _loginErrMsg(e) {
    var code = (e && e.error_code) || '';
    
    var key;
    if (code === 'ACCOUNT_LOCKED') {
      var emailOk = (e && e.detail && e.detail.email_configured) || (e && e.email_configured);
      key = emailOk ? 'app.login.account_locked' : 'app.login.account_locked_no_email';
    } else {
      key = {
        'CREDENTIAL_INCORRECT': 'app.login.credential_incorrect',
        'ACCOUNT_DEACTIVATED': 'app.login.account_deactivated',
        'ACCOUNT_DEACTIVATING': 'app.login.account_deactivating',
        'ACCOUNT_DELETED': 'app.login.account_deleted',
        'TOO_MANY_ATTEMPTS': 'app.login.too_many_attempts',
      }[code];
    }
    if (key) {
      var msg = I18N.t(key);
      if (msg.indexOf('{{minutes}}') >= 0) {
        var minutes = _extractMinutes(e.message || '');
        msg = msg.replace('{{minutes}}', minutes);
      }
      return msg;
    }
    return errMsg(e);  
  }

  
  function _extractMinutes(msg) {
    var m = msg.match(/(\d+)\s*分钟/);
    return m ? m[1] : '15';  
  }


  function errMsg(e) {
    var code = (e && e.error_code) || '';
    if (code) {
      var localized = I18N.t('app.error.' + code);
      if (localized && localized !== ('app.error.' + code)) return localized;
    }
    if (e && e.message) {
      console.error('[app] raw error:', e.message, 'code:', code || 'NONE');
      return e.message;
    }
    return I18N.t('common.request_failed', {status: (e && e.status) || 0}) || 'Request failed';
  }

  function showToast(msg, desc, duration, link) {
    
    var permissionNotice = /权限不足|无权|无权限|没有权限|permission denied|no permission|not authorized/i.test(String(msg || ''));
    
    var existing = document.querySelector('.app-toast');
    if (existing) existing.remove();
    
    if (typeof desc === 'number') { duration = desc; desc = ''; }
    var ms = typeof duration === 'number'
      ? (permissionNotice ? Math.max(duration, 8000) : duration)
      : (permissionNotice ? 8000 : 3000);
    var t = document.createElement('div');
    t.style.cssText = permissionNotice
      ? 'position:fixed;top:72px;left:50%;transform:translateX(-50%) translateY(-10px);background:#b42318;color:#fff;padding:14px 24px;border-radius:12px;font-size:14px;font-weight:600;line-height:1.6;z-index:10001;box-shadow:0 12px 44px rgba(0,0,0,.32);border:1px solid rgba(255,255,255,.35);white-space:pre-line;max-width:min(760px,86vw);opacity:0;transition:opacity .2s ease,transform .2s cubic-bezier(.25,.1,.25,1)'
      : 'position:fixed;bottom:24px;left:50%;transform:translateX(-50%) translateY(10px);background:#101724;color:#fff;padding:10px 20px;border-radius:10px;font-size:13px;z-index:10000;box-shadow:0 8px 32px rgba(0,0,0,.18);white-space:pre-line;max-width:80vw;opacity:0;transition:opacity .25s ease,transform .25s cubic-bezier(.25,.1,.25,1)';
    t.setAttribute('role', permissionNotice ? 'alert' : 'status');
    if (permissionNotice) t.setAttribute('aria-live', 'assertive');
    t.classList.add('app-toast');
    
    if (desc) {
      var _linkHtml = '';
      if (link && link.url) {
        
        _linkHtml = ' <a href="' + _esc(link.url) + '" target="_blank" rel="noopener" '
          + 'style="color:#7ab8ff;text-decoration:underline;cursor:pointer" onclick="event.stopPropagation()">'
          + _esc(link.text || link.url) + '</a>';
      }
      t.innerHTML = '<div style="font-weight:600">' + _esc(msg) + '</div>'
        + '<div style="font-size:11px;opacity:.8;margin-top:2px">' + _esc(desc) + _linkHtml + '</div>';
    } else {
      t.textContent = msg;
    }
    document.body.appendChild(t);
    
    requestAnimationFrame(function() {
      t.style.opacity = '1';
      t.style.transform = 'translateX(-50%) translateY(0)';
    });
    
    var removeTimer = setTimeout(function() {
      t.style.opacity = '0';
      t.style.transform = 'translateX(-50%) translateY(10px)';
      setTimeout(function() { t.remove(); }, 300);
    }, ms - 300);
    
    t.addEventListener('click', function() {
      clearTimeout(removeTimer);
      t.style.opacity = '0';
      t.style.transform = 'translateX(-50%) translateY(10px)';
      setTimeout(function() { t.remove(); }, 300);
    });
  }

  
  
  function showConfirm(message, onConfirm, opts) {
    closeConfirm();
    var o = opts || {};
    var danger = !!o.danger;
    var hideActions = !!o.hideActions;
    var confirmText = o.confirmText || (I18N.t('common.confirm') || '确认');
    var cancelText = o.cancelText || (I18N.t('common.cancel') || '取消');
    var overlay = document.createElement('div');
    overlay.id = 'grapeConfirmOverlay';
    overlay.className = 'create-repo-overlay';
    var actionsHtml = hideActions ? '' :
      '<div class="confirm-modal-actions">' +
        '<button class="cr-btn cr-btn-ghost" id="grapeConfirmCancel">' + cancelText + '</button>' +
        '<button class="cr-btn ' + (danger ? 'cr-btn-danger' : 'cr-btn-primary') + '" id="grapeConfirmOk">' + confirmText + '</button>' +
      '</div>';
    overlay.innerHTML = '<div class="confirm-modal">' +
      '<div class="confirm-modal-msg">' + message + '</div>' +
      actionsHtml +
    '</div>';
    document.body.appendChild(overlay);
    document.body.style.overflow = 'hidden';
    function _close() { overlay.remove(); document.body.style.overflow = ''; }
    overlay.onclick = function(e) { if (e.target === overlay) _close(); };
    if (!hideActions) {
      document.getElementById('grapeConfirmOk').onclick = function() { _close(); if (onConfirm) onConfirm(); };
      document.getElementById('grapeConfirmCancel').onclick = _close;
    }
  }
  function closeConfirm() {
    var ex = document.getElementById('grapeConfirmOverlay');
    if (ex) { ex.remove(); document.body.style.overflow = ''; }
  }
  
  
  
  
  if (typeof window._grapeConfirm !== 'function') {
    window._grapeConfirm = function (opts, event) {
      var o = opts || {};
      showConfirm(o.message || o.title || '', function () {
        if (typeof o.onConfirm === 'function') o.onConfirm();
      }, { danger: !!o.danger, confirmText: o.confirmText, cancelText: o.cancelText });
    };
  }

  
  var _modalEl = null;
  function showModal(html, opts) {
    closeModal();
    var o = opts || {};
    var overlay = document.createElement('div');
    overlay.id = 'grapeModalOverlay';
    overlay.className = 'wb-app-modal-ov';
    if (o.bg) overlay.style.background = o.bg;
    if (o.blur) { overlay.style.backdropFilter = o.blur; overlay.style.webkitBackdropFilter = o.blur; }
    var box = document.createElement('div');
    box.className = 'wb-app-modal';
    box.innerHTML = html;
    overlay.appendChild(box);
    var closeOnOutside = o.closeOnOutside !== false;
    if (closeOnOutside) {
      overlay.onclick = function(e) {
        if (e.target === overlay) {
          if (o.onClickOutside) { o.onClickOutside(); } else { closeModal(); }
        }
      };
    }
    document.body.appendChild(overlay);
    document.body.style.overflow = 'hidden';
    _modalEl = overlay;
    return box;
  }
  function closeModal() {
    if (_modalEl) { _modalEl.remove(); _modalEl = null; document.body.style.overflow = ''; }
  }

  
  function showPrompt(opts) {
    var o = opts || {};
    var box = showModal(
      '<div class="wb-app-prompt-head"><h3>' + _esc(o.title || '') + '</h3></div>' +
      '<div class="wb-app-prompt-body"><input type="text" id="grapePromptInput" class="kb-input wb-app-prompt-input" placeholder="' +
      _esc(o.placeholder || '') + '" value="' + _esc(o.value || '') + '"></div>' +
      '<div class="wb-app-prompt-foot">' +
      '<button type="button" class="bt bt-o" id="grapePromptCancel">' + _esc(o.cancelText || I18N.t('common.cancel') || '取消') + '</button>' +
      '<button type="button" class="bt bt-p" id="grapePromptOk">' + _esc(o.confirmText || I18N.t('common.confirm') || '确认') + '</button>' +
      '</div>',
      { closeOnOutside: true }
    );
    var input = box.querySelector('#grapePromptInput');
    if (input) { input.focus(); input.select(); }
    box.querySelector('#grapePromptCancel').onclick = closeModal;
    box.querySelector('#grapePromptOk').onclick = function() {
      var val = input ? input.value.trim() : '';
      if (o.validate && !o.validate(val)) return;
      closeModal();
      if (o.onConfirm) o.onConfirm(val);
    };
    if (input) {
      input.addEventListener('keydown', function(e) {
        if (e.key === 'Enter') { box.querySelector('#grapePromptOk').click(); }
      });
    }
  }

  
  
  const HELP_DOC_URL = 'https://www.grapedev.cn/docs/01-get-started/intro.html';
  function openHelp() {
    window.open(HELP_DOC_URL, '_blank', 'noopener');
  }
  
  function toggleHelpFullscreen() {
    const drawer = document.getElementById('helpDrawer');
    if (!drawer) return;
    const on = drawer.classList.toggle('fullscreen');
    const btn = document.getElementById('helpFullscreenBtn');
    if (btn) {
      btn.textContent = on ? '⇲' : '⛶';
      btn.title = I18N.t(on ? 'app.help.exit_fullscreen' : 'app.help.fullscreen') || (on ? '退出全屏' : '全屏');
      btn.setAttribute('aria-label', btn.title);
    }
  }
  
  function openHelpNewTab() {
    window.open(HELP_DOC_URL, '_blank', 'noopener');
  }
  function closeHelp() {
    const overlay = document.getElementById('helpOverlay');
    const drawer = document.getElementById('helpDrawer');
    
    if (drawer) drawer.classList.remove('fullscreen');
    const fsBtn = document.getElementById('helpFullscreenBtn');
    if (fsBtn) {
      fsBtn.textContent = '⛶';
      fsBtn.title = I18N.t('app.help.fullscreen') || '全屏';
    }
    if (overlay) overlay.classList.remove('show');
    if (drawer) drawer.classList.remove('show');
  }

  
  
  
  
  
  
  
  
  
  function _onOAuthPopupMessage(event) {
    
    
    if (event.origin !== window.location.origin) return;
    if (!window.__oauthPopupWin || event.source !== window.__oauthPopupWin) return;
    var d = event.data;
    if (!d || d.type !== 'oauth_result' || d.action !== 'login') return;
    if (d.success && d.exchange_code) {
      fetch('/api/auth/exchange', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({code: d.exchange_code}),
      }).then(function(r) {
        if (!r.ok) {
          return r.json().catch(function() { return null; }).then(function(b) {
            var det = (b && b.detail) || {};
            throw new Error(det.message || det.error_code || 'exchange_failed');
          });
        }
        return r.json();
      }).then(function(t) {
        localStorage.setItem('token', t.token);
        localStorage.setItem('app_cache_ver', '49');
        localStorage.removeItem('repo_member_cache');
        localStorage.removeItem('currentRepo');
        localStorage.removeItem('current_org_id');
        sessionStorage.removeItem('currentRepo');
        
        
        var _lg = (typeof I18N !== 'undefined') ? I18N.getLang() : (localStorage.getItem('grapeLang') || 'zh');
        location.replace((_lg === 'en' ? '/en' : '') + '/');
      }).catch(function(e) {
        showToast((e && e.message) || I18N.t('app.login.oauth_exchange_failed') || 'OAuth login failed, please retry', 6000);
      });
    } else if (d.error) {
      showToast(_safeDecodeParam((d.error + '').replace(/\+/g, ' ')) || I18N.t('app.login.oauth_exchange_failed') || 'OAuth login failed, please retry', 6000);
    }
  }

  
  
  
  
  function _watchSidebarFill() {
    var _tries = 0;
    function _step() {
      _tries++;
      var _n = 0;
      try { _n = document.querySelectorAll('#repoSelect option').length; } catch (_) {}
      if (_n > 1) return;
      
      if (_sidebarEmptyConfirmed) return;
      try { initSidebarRepos(); } catch (_) {}
      if (_tries < _SB_FILL.maxTries) setTimeout(_step, _SB_FILL.intervalMs);
    }
    setTimeout(_step, _SB_FILL.firstDelayMs);
  }

  function init() {
    try { _watchSidebarFill(); } catch (_) {}
    
    try {
      var _pm = (window.location.pathname || '').match(/^\/(?:en\/)?app\/permissions\/(org|personal)(?:\/(roles|members))?\/?$/);
      if (_pm) {
        window.__PERM_TAB = _pm[1];
        sessionStorage.removeItem('currentRepo');
      }
    } catch (_) {}
    
    
    _migrateCurrentRepo();
    console.log("[init] start", JSON.stringify({
      hasToken: !!localStorage.getItem('token'),
      cacheVer: localStorage.getItem('app_cache_ver'),
      currentRepo: sessionStorage.getItem('currentRepo'),
      url: window.location.href
    }));
    
    initGroupCollapse();
    
    initSidebarState();
    
    const p = new URLSearchParams(window.location.search);
    
    if (p.get('oauth_error')) {
      _handleOAuthErrorParam(p);
      if (window.history.replaceState) {
        window.history.replaceState(null, '', window.location.pathname);
      }
    }

    
    _checkBindSuccess();

    
    
    
    
    
    
    if (!window.__oauthPopupLoginListener) {
      window.__oauthPopupLoginListener = true;
      window.addEventListener('message', _onOAuthPopupMessage);
    }

    
    const exchangeCode = p.get('exchange_code');
    
    
    
    
    if (!exchangeCode && sessionStorage.getItem('__oauth_inline_pending__')) {
      var _pf = null;
      var _pfDone = false;  
      var _pfReenter = function () {
        if (_pfDone) return;
        _pfDone = true;
        if (_pf) clearInterval(_pf);
        init();
      };
      try { _pf = setInterval(function () {
        if (sessionStorage.getItem('__oauth_inline_login__') ||
            sessionStorage.getItem('__oauth_exchange_failed__') ||
            !sessionStorage.getItem('__oauth_inline_pending__')) {
          _pfReenter();
        }
      }, 100); } catch (e) {}
      setTimeout(_pfReenter, 5000);
      return;
    }
    
    
    
    if (!exchangeCode && sessionStorage.getItem('__oauth_inline_login__')) {
      sessionStorage.removeItem('__oauth_inline_login__');
      const inlineFirstLogin = sessionStorage.getItem('__oauth_inline_first_login__');
      if (inlineFirstLogin) {
        sessionStorage.removeItem('__oauth_inline_first_login__');
        sessionStorage.removeItem('currentRepo');
        $('sidebar').style.display = 'none';
        $('tb').style.display = 'none';
        $('mainView').style.display = 'flex';
        $('mainView').style.position = 'fixed';
        $('mainView').style.inset = '0';
        $('mainView').style.zIndex = '100';
        $('pageTitle').textContent = I18N.t('app.current_project');
      }
      showApp();
      API.scheduleProactiveRefresh();
      return;
    }
    
    
    
    if (!exchangeCode && sessionStorage.getItem('__oauth_exchange_failed__')) {
      sessionStorage.removeItem('__oauth_exchange_failed__');
      var _exMsg = sessionStorage.getItem('__oauth_exchange_failed_msg__') || '';
      if (_exMsg) sessionStorage.removeItem('__oauth_exchange_failed_msg__');
      showToast(_exMsg || I18N.t('app.login.oauth_exchange_failed') || 'OAuth login failed, please retry', 6000);
      if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
      return;
    }
    if (exchangeCode) {
      
      if (window.history.replaceState) {
        const lang0 = (typeof I18N !== 'undefined') ? I18N.getLang() : (localStorage.getItem('grapeLang') || 'zh');
        const prefix0 = lang0 === 'en' ? '/en' : '';
        window.history.replaceState(null, '', prefix0 + '/');
      }
      
      
      fetch('/api/auth/exchange', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({code: exchangeCode}),
      }).then(r => {
        if (!r.ok) {
          
          return r.json().catch(() => null).then(errBody => {
            var detail = (errBody && errBody.detail) || {};
            var msg = detail.message || detail.error_code || (I18N.t('app.login.oauth_exchange_failed') || 'OAuth login failed, please retry');
            var e = new Error(msg);
            e.error_code = detail.error_code || '';
            e.status = r.status;
            throw e;
          });
        }
        return r.json();
      }).then(d => {
        localStorage.setItem('token', d.token);
        localStorage.setItem('app_cache_ver', '49');
        localStorage.removeItem(REPO_CACHE_KEY);
        localStorage.removeItem('currentRepo');
        localStorage.removeItem('current_org_id');
        sessionStorage.removeItem('currentRepo');
        if (d.first_login) {
          sessionStorage.removeItem('currentRepo');
          $('sidebar').style.display = 'none';
          $('tb').style.display = 'none';
          $('mainView').style.display = 'flex';
          $('mainView').style.position = 'fixed';
          $('mainView').style.inset = '0';
          $('mainView').style.zIndex = '100';
          $('pageTitle').textContent = I18N.t('app.current_project');
        }
        showApp();
        API.scheduleProactiveRefresh();
      }).catch(e => {
        showToast(I18N.t('app.login.oauth_exchange_failed') || 'OAuth login failed, please retry', 6000);
        if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
      });
      return;
    }

    
    const urlToken = p.get('token');
    if (urlToken) {
      localStorage.setItem('token', urlToken);
      localStorage.setItem('app_cache_ver', '49');
      
      localStorage.removeItem(REPO_CACHE_KEY);
      localStorage.removeItem('currentRepo');
      localStorage.removeItem('current_org_id');
      sessionStorage.removeItem('currentRepo');
      if (p.get('first_login') === '1') {
        sessionStorage.removeItem('currentRepo');
        
        $('sidebar').style.display = 'none';
        $('tb').style.display = 'none';
        $('mainView').style.display = 'flex';
        $('mainView').style.position = 'fixed';
        $('mainView').style.inset = '0';
        $('mainView').style.zIndex = '100';
        $('pageTitle').textContent = I18N.t('app.current_project');
      }
      showApp();
      API.scheduleProactiveRefresh();  
      
      if (window.history.replaceState) {
        const lang = (typeof I18N !== 'undefined') ? I18N.getLang() : (localStorage.getItem('grapeLang') || 'zh');
        const prefix = lang === 'en' ? '/en' : '';
        window.history.replaceState(null, '', prefix + '/');
      }
      return;
    }

    
    
    if (localStorage.getItem('app_cache_ver') !== '49') {
      const oldToken = localStorage.getItem('token');
      const oldUser = localStorage.getItem('user');
      localStorage.clear();
      if (oldToken) localStorage.setItem('token', oldToken);
      if (oldUser) localStorage.setItem('user', oldUser);
      localStorage.setItem('app_cache_ver', '49');
    }

    const token = localStorage.getItem('token');
    if (token) {
      showApp();
      API.scheduleProactiveRefresh();  
      
      
    } else {
      
      
      sessionStorage.removeItem('currentRepo');
      if (window.location.hash && window.location.hash.length > 1) {
        if (window.history.replaceState) {
          window.history.replaceState(null, '', window.location.pathname);
        }
      }
      showLogin();
    }
  }

  
  
  
  function getTheme() {
    if (localStorage.getItem('grapeTheme') !== 'apple') {
      localStorage.setItem('grapeTheme', 'apple');
      document.documentElement.setAttribute('data-theme', 'apple');
      setThemeMode(localStorage.getItem('grapeThemeMode') || 'light');
    }
    return 'apple';
  }
  function getThemeMode() { return localStorage.getItem('grapeThemeMode') || 'light'; }

  function setTheme(theme) {
    
    theme = 'apple';
    localStorage.setItem('grapeTheme', theme);
    const html = document.documentElement;
    html.setAttribute('data-theme', 'apple');
    
    setThemeMode(getThemeMode());
    
    window.dispatchEvent(new CustomEvent('themechange', {detail: {theme}}));
  }

  function setThemeMode(mode) {
    localStorage.setItem('grapeThemeMode', mode);
    const html = document.documentElement;
    if (getTheme() === 'apple') {
      html.setAttribute('data-theme-mode', mode);
    }
  }

  
  
  _baConsumeVerifyParams();
  return {nav, baVerifyAccount, clearSidebarRepoSearch, clearRepoProviders, toggleRepoProvider, toggleRepoPin, pickSidebarRepo, closeRepoPicker, toggleRepoPicker, sendBetaApplyCode, _openOrgManagement, refreshRepoLinks, syncAppPath: _syncAppPath, oauthLogin, renderOAuthButtons, openBetaApply, closeBetaApply, submitBetaApply, baSelectIdentity, baToggleOther, logout, showToast, errMsg, openHelp, closeHelp, toggleHelpFullscreen, openHelpNewTab, switchRepo, filterSidebarRepos, setRepoContext: _applyRepoState, switchOrg, goToRepos, currentRepo, showLogin, init, loadRepos, ensureCurrentRepo, _restoreNavAfterLogin, _openOrgDemandCenter, _forceSyncRepos, _renderBindingGuide, _rerenderReposView, _clearCachedReposData, _clearSensitiveModals, initSidebarRepos, _updateSidebarRepos, loadProfile, getTheme, getThemeMode, setTheme, setThemeMode, toggleGroup, toggleSidebar, showConfirm, closeConfirm, showModal, closeModal, showPrompt, _toggleOrgDropdown, _closeOrgDropdown, _updateTbOrgName, _toggleLobbyOrgDropdown, _updateLobbyOrgName, _closeUserMenus, _toggleUserMenu, _toggleLobbyUserMenu, _toggleTbUserMenu, _loadTbUserMenu, _accountGoBack, pwdLogin, _toggleLoginPwd, _blurValidateLogin, _clearLoginError, _submitValidateLogin, saveProfile, showChangePassword, doChangePassword, showSetPassword, sendSetPasswordCode, doSetPassword, showChangeEmail, sendChangeEmailCode, doChangeEmail, bindProvider, _openBindModal, deleteAccount, _daChoosePwd, _daChooseCode, sendDeleteAccountCode, doDeleteAccount, _checkOAuthCompletion, _dismissOAuthCompletion, _copyEngineCmd, _dismissEngineBanner, _gotoEnginePage, _checkEngineBanner, _syncRepoPickerTrigger, _renderSidebarRepoOptions, _repoInScope, _scopedRepoList, _orgContext, _orgScopeEmpty, _syncOrgFromRepo};
})();

 
function _vcsUrl(repoKey, path) {
  var rk = repoKey || '';
  var i = rk.indexOf(':');
  var prov = i > 0 ? rk.slice(0, i) : '';
  var repoPath = i > 0 ? rk.slice(i + 1) : rk;
  if (!repoPath) return '';
  if (typeof window.platformVcsUrl === 'function') {
    return window.platformVcsUrl(prov, repoPath, path || '');
  }
  var url = (typeof window.platformRepoUrl === 'function' && window.platformRepoUrl(prov, repoPath)) || '';
  return url ? url + (path || '') : '';
}
document.addEventListener('DOMContentLoaded', function() {
  
  if (typeof I18N !== 'undefined' && !I18N.isLangLoaded(I18N.getLang())) {
    
    var _waitI18n = function(attempts) {
      if (I18N.isLangLoaded(I18N.getLang()) || attempts <= 0) {
        app.init();
      } else {
        setTimeout(function() { _waitI18n(attempts - 1); }, 50);
      }
    };
    _waitI18n(60); 
  } else {
    app.init();
  }
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') app.closeHelp(); });


function _showAppleConfirm(message, onConfirm, onCancel) {
  var modal = document.createElement('div');
  modal.id = 'appleConfirmModal';
  modal.style.cssText = 'position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.25);backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);display:flex;align-items:center;justify-content:center';
  modal.innerHTML = '<div class="cd" style="width:360px;padding:24px;border-radius:14px;text-align:center">' +
    '<p style="font-size:14px;color:var(--t);margin-bottom:20px;line-height:1.5">' + message + '</p>' +
    '<div style="display:flex;gap:10px">' +
    '<button id="appleConfirmCancel" style="flex:1;padding:10px 16px;font-size:13px;border:1px solid #d1d1d6;border-radius:10px;background:transparent;color:#1d1d1f;cursor:pointer">' + (I18N.t('common.cancel') || '取消') + '</button>' +
    '<button id="appleConfirmOk" style="flex:1;padding:10px 16px;font-size:13px;border:none;border-radius:10px;background:#ff3b30;color:#fff;cursor:pointer">' + (I18N.t('common.confirm') || '确认') + '</button>' +
    '</div></div>';
  document.body.appendChild(modal);
  modal.onclick = function(e) { if (e.target === modal) { modal.remove(); if (onCancel) onCancel(); } };
  document.getElementById('appleConfirmOk').onclick = function() { modal.remove(); if (onConfirm) onConfirm(); };
  document.getElementById('appleConfirmCancel').onclick = function() { modal.remove(); if (onCancel) onCancel(); };
}

window.app = app; 
window.fmtLocalTime = fmtLocalTime; window._vcsUrl = _vcsUrl; 
