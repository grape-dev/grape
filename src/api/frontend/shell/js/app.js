// ═══════════════════════════════════════════════════════════════
// repo_key 前缀统一剥离（对应后端 src/repo_key.py 的 from_repo_key）
// 外部/前端约定一律无前缀；dashboard 响应可能带 gitcode:/github: 前缀，需剥离
// ═══════════════════════════════════════════════════════════════
function stripRepoPrefix(s) {
  // 前缀集合以运行时平台目录为准（服务端注入 __REPO_PLATFORMS__），缺目录时回退已知四家
  // 仓库全称里不会出现 ':'，所以「开头是 [a-z0-9_-]+ 后接 : 且后面还有 / 」就是前缀段；
  // 这样不必再枚举平台（原实现写死 gitcode|github|gitlab，gitee 前缀漏剥）。
  var str = String(s || '');
  var i = str.indexOf(':');
  if (i > 0 && /^[a-z][a-z0-9_-]*$/.test(str.slice(0, i)) && str.slice(i + 1).indexOf('/') > 0) {
    return str.slice(i + 1);
  }
  return str;
}
// 平台显示名统一走 platform-icons.js（平台目录驱动，含 Gitee/GitLab）；缺则回退 key
function platformLabelOf(k) {
  return (typeof window.platformLabel === 'function' && window.platformLabel(k)) || k;
}
window.stripRepoPrefix = stripRepoPrefix;

// 壳层在 Vue 视图挂载前的静态加载占位，DOM 与样式对齐 OpenTiny TinyLoading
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

// ═══════════════════════════════════════════════════════════════
// 场景自定义环境变量（custom_fields）前端共享校验规则（Issue #236）
// 供 dashboard.js / scene-market.js 复用：大写校验 + 保留冲突校验 + 密钥识别
// ═══════════════════════════════════════════════════════════════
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
// scope checkbox 互斥联动：勾选 all → 取消其它；勾选具体 agent → 取消 all
// （不做 disabled 置灰，其它选项始终可选）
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
// 渲染 scope 多选 checkbox 组，返回 HTML；scope 为数组（默认 ['all']）
function _cfScopeHtml(scope) {
  const sel = Array.isArray(scope) ? scope : [scope || 'all'];
  const hasAll = sel.indexOf('all') >= 0;
  return _CF_SCOPE_AGENTS.map(a => {
    const checked = (a === 'all') ? hasAll : (sel.indexOf(a) >= 0 && !hasAll);
    return '<label class="adv-kv-scope-lbl" style="font-size:11px;color:#86868b;display:inline-flex;align-items:center;gap:2px;white-space:nowrap">' +
      '<input type="checkbox" class="adv-kv-scope" value="' + a + '"' + (checked ? ' checked' : '') + ' onchange="_cfScopeToggle(this)">' + a + '</label>';
  }).join('');
}
// 从 .adv-kv 行容器收集 custom_fields：{name, value, is_secret, scope}
// 密钥标记由 value 输入框类型承载：type=password（隐藏/👁）→ 密钥；type=text（明文/🙈）→ 非密钥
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
    // Issue #885：密钥占位行（data-keep-value）值未变更 → 提交 keep_value，服务端保留旧值
    const keepValue = vEl.getAttribute('data-keep-value') === '1';
    // scope：互斥后选中即入池；什么都不选 → ["all"]（全量）
    const checked = Array.prototype.slice.call(row.querySelectorAll('.adv-kv-scope:checked'))
      .map(cb => cb.value);
    const scope = checked.length ? checked : ['all'];
    const item = { name: n, value: (vEl.value || '').trim(), is_secret: isSec, scope: scope, preset: isPreset };
    if (keepValue) item.keep_value = true;
    fields.push(item);
  }
  return { fields: fields };
}

// ═══════════════════════════════════════════════════════════════
// Issue #885：场景密钥类自定义变量明文按需取回（对齐 #474 credentials reveal）
// GET advanced-options 对 is_secret 字段已占位返回（value:"" + has_value），
// 前端对已配置未改动的密钥行标记 data-keep-value；点击眼睛按钮时走本流程：
// 二次确认（重输 Grape 密码）→ POST reveal → 明文当次回填并清除 keep 标记。
// 上下文 window._cfAdvCtx = { sceneId, repoParam } 由加载高级选项时设置。
// ═══════════════════════════════════════════════════════════════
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
  // Issue #3395：插件市场前端入口开关——唯一数据源 = 服务端 shell 注入的
  // window.__FEATURES__（默认开；见 src/api/frontend_flags.py）。
  const PLUGINS_ENABLED = !(window.__FEATURES__ && window.__FEATURES__.plugins === false);
  // B2 待定数值：唯一来源 = 服务端注入的 window.__FEATURES__.ui（src/api/frontend_flags.py）。
  // 未配置时服务端下发 <undecided: ...> 占位，前端不写入默认值/钳制边界；
  // 登记见 docs/10-design/grape-context/pending-values.md。
  const _UI_CFG = (window.__FEATURES__ && window.__FEATURES__.ui) || {};
  function _uiNum(v) {
    return typeof v === 'number' && isFinite(v) ? v : null;
  }
  const UI_DRAG_THRESHOLD_PX = _uiNum(_UI_CFG.drag_threshold_px);
  const PAGE_SIZE_DEFAULT = Array.isArray(_UI_CFG.page_sizes) ? _uiNum(_UI_CFG.page_size_default) : null;
  // flag=0：从路由表过滤 'plugins'，刷新/hash 恢复不再进入插件市场。
  const VIEWS = ['dash','pipe','vod','issue','coding','qa','sre','chat','im-channel','settings','skills','knowledge','runtimes','event','repos','skill','tasks','observability','scene-market','scene-detail','my-feedback','my-feedback-detail','account','permissions','plugins','sandbox'].filter(function (view) {
    return view !== 'plugins' || PLUGINS_ENABLED;
  });

  // ── 非仓库视图清单（单一事实源）──
  // 历史上 app.js 内有 4 份内容不一致的拷贝（restore 198 / check 1125 / nav 1458 /
  // popstate 1785），漏改任意一份就是"视图守卫漂移"类 bug（如用户设置页弹引擎横幅）。
  // 收敛为一份并集常量：合法 VIEWS 之外的历史遗留视图（scene-detail-local /
  // autopilot / autopilot-detail / organizations）一并纳入，多排无害（它们都不
  // 依赖仓库上下文，横幅/守卫跳过它们语义正确）。
const NO_REPO_VIEWS = ['repos', 'settings', 'tasks', 'runtimes', 'event', 'scene-market', 'scene-detail', 'scene-detail-local', 'my-feedback', 'my-feedback-detail', 'autopilot', 'autopilot-detail', 'observability', 'organizations', 'org-pipeline', 'account', 'permissions', 'plugins', 'sandbox'];

// Issue #4931：仅这些入口需要「无 currentRepo 时补一个默认仓库」。
// NO_REPO_VIEWS 是「不依赖仓库即可渲染」的全集（含 #repos 大厅、settings/tasks 等），
// 直接拿它触发自动选中会越界改变大厅/设置页的初始状态；这里收敛到报告症状入口
// （#autopilot/#scene-market）以及 nav() 仓库守卫会拦截的仓库维度场景视图。
const AUTO_DEFAULT_REPO_VIEWS = ['autopilot', 'scene-market', 'scene-detail', 'scene-detail-local'];

  // 无 hash 进入工作台默认落对话页；需要显式落项目场景的入口
  // （组织仓库 provisioning、仓库切换）各自 nav('dash')，不取默认视图。
  function _defaultView() { return 'chat'; }

  // ── 浏览器前进/后退支持 ──
  // nav()/goToRepos() 把视图写入 history（#view/param），popstate 回放渲染。
  // _replaying: popstate 回放时禁止再次入栈；_histReady: 首个视图用 replaceState，
  // 避免登录后第一次导航多出一个无意义的入口。
  let _replaying = false;
  let _histReady = false

  // 只切换仓库上下文，不触发 nav（用于「跳到目标仓的某个需求详情」：
  // 由调用方紧接着 nav('tasks', issue)，保证 history 只多一条，浏览器返回
  // 能回到来源需求，而不是先卡在目标仓 Dashboard）。
  function _applyRepoState(repo, opts) {
    if (!repo || !repo.fullName) return null;
    const _keepOrg = !!(opts && opts.keepOrgContext);
    // 平台前缀归一：调用方可能把 repo_key（"gitee:owner/repo"）直接当 full_name 传进来。
    // 前缀一旦落进 currentRepo，顶栏「当前项目」和仓库级接口的 owner 段都会带前缀，
    // 所以在这里（唯一的只改上下文入口）统一剥掉，而不是靠各调用方自己记得剥。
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
    // 历史回放（浏览器后退）只恢复仓库，不反向改写用户当前选择的组织：
    // 否则从组织管理返回时会按旧 history.repo.orgId 掉回个人空间。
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

  // Issue #4260：技能详情必需 param。空值/undefined/null 三个哨兵字面量视为缺参，
  // 用于 nav 守卫与 _pushHistory 半截 hash 收口；其余（含名称深链）原样透传。
  function _isMissingSkillParam(param) {
    return param === undefined || param === null || param === '' ||
      param === 'undefined' || param === 'null';
  }

  // Issue #5002：场景详情必需 param。缺参（空/undefined/null/字面量）时回退场景市场，
  // 避免拼出 /api/scenes/market/undefined → 422 并被误报为「加载失败」。
  function _isMissingSceneParam(param) {
    return param === undefined || param === null || param === '' ||
      param === 'undefined' || param === 'null';
  }

  const TASK_VIEW_VALUES = ['board', 'list'];
  const VIEW_MODE_VALUES = ['mine', 'repo_all'];

  function _parseHashIssue(rawHash) {
    const dl = window.GrapeDeepLink;
    return dl && typeof dl.parseHashIssue === 'function' ? dl.parseHashIssue(rawHash) : '';
  }

  function _pushHistory(view, param, opts) {
    if (_replaying) return;
    // Issue #4260：skill 视图缺参不生成半截 #skill（刷新/复制链接会复现 undefined 请求），
    // 从生成侧改写为 #skills。
    if (view === 'skill' && _isMissingSkillParam(param)) {
      view = 'skills';
      param = null;
    }
    // Issue #5394：Agent 事件历史深链带目标事件 seq（#coding/5394/159539），
    // 刷新/复制链接仍能精确定位；不带 seq 时 hash 形态与现状一致。
    const seq = opts && opts.seq ? String(opts.seq) : '';
    // 事件所属需求上下文（#event/<seq>?issue=<issue_number>），单独打开/刷新事件页仍可回到需求。
    const issue = opts && /^\d+$/.test(String(opts.issue || '')) ? String(opts.issue) : '';
    const taskView = opts && TASK_VIEW_VALUES.indexOf(opts.taskView) !== -1 ? opts.taskView : '';
    const viewMode = opts && VIEW_MODE_VALUES.indexOf(opts.viewMode) !== -1 ? opts.viewMode : '';
    const hash = '#' + view + (param !== undefined && param !== null ? '/' + encodeURIComponent(param) : '')
      + (seq ? '/' + encodeURIComponent(seq) : '')
      + (issue ? '?issue=' + encodeURIComponent(issue) : '');
    if (window.location.hash === hash) {
      _histReady = true;
      if (!window.history.state && window.history.replaceState) {
        try {
          const cold = {
            view: view,
            param: (param !== undefined && param !== null) ? param : null,
            seq: seq || null,
            repo: currentRepo(),
            trail: [],
          };
          if (issue) cold.issue = issue;
          if (taskView) cold.taskView = taskView;
          if (viewMode) cold.viewMode = viewMode;
          window.history.replaceState(cold, '', hash);
        } catch (e) {}
      }
      return;
    } // 同一视图不重复入栈；当前 hash 已是可回放的真实历史条目
    try {
      const fn = _histReady ? 'pushState' : 'replaceState';
      if (window.history[fn]) {
        // 面包屑要按进入路径展示上级页：把来源路由链路记进 history.state。
        const cur = window.history.state;
        const curTrail = cur && Array.isArray(cur.trail) ? cur.trail : [];
        const trail = (cur && cur.view
          ? curTrail.concat([{
              view: cur.view,
              param: cur.param !== undefined && cur.param !== null ? cur.param : null,
              seq: cur.seq || null,
            }])
          : curTrail).slice(-6);
        // 把仓库上下文一并写入 history：跨仓跳转后按浏览器返回，先恢复来源仓库，
        // 再回放来源需求，避免「#tasks/20 在目标仓里查不到」。
        const state = {
          view: view,
          param: (param !== undefined && param !== null) ? param : null,
          seq: seq || null,
          repo: currentRepo(),
          trail: trail,
        };
        if (issue) state.issue = issue;
        if (taskView) state.taskView = taskView;
        if (viewMode) state.viewMode = viewMode;
        window.history[fn](state, '', hash);
        _histReady = true;
      }
    } catch (e) {}
  }

  // Issue #231: currentRepo 从 localStorage 迁移到 sessionStorage，实现页签级项目选择隔离。
  // localStorage 跨页签共享会导致页签2切换项目后页签1对话列表串扰；sessionStorage 页签级隔离，
  // 刷新保留、关闭清除，符合「每个页签独立维护当前选中项目」的期望。
  // 一次性迁移逻辑见 _migrateCurrentRepo()，在 init() 最先执行，兼容已有用户会话无感知。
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
        // 平台前缀自愈：历史快照 / 未走 _applyRepoState 的写入方（Vue chunk 直写
        // sessionStorage）可能把 repo_key 当 fullName 存成 "gitee:owner/repo"。
        // 读取时统一剥掉，否则顶栏「当前项目」会显示带前缀的仓库名，工作台请求的
        // owner 段也跟着带前缀——刷新恰好被仓库清单重新解析才「自己好了」。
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
        // GitCode 仓库 name 是显示名（可≠URL path，如 shelltest 显示 skillstest）——
        // 所有 API 路径/链接都用 owner/name 拼接，必须强制 URL 语义（fullName 拆分），
        // 否则旧脏 name 导致 /api/pipeline/{owner}/{name} 查空（见 repo_manager.fetch_repos_with_role）
        const parts = String(r.fullName).split('/');
        // Issue #4962：历史/旁路写入方（如把 /repos/managed 行直接 JSON 落盘，字段是
        // repo_owner/repo_name）会让 owner/name 缺失，工作台随后请求
        // /api/dashboard/undefined/undefined → 403「无访问权限」。读取时一律按 fullName 补齐。
        const _ownerFix = parts.length > 2 ? parts.slice(0, -1).join('/') : (parts[0] || '');
        const _nameFix = parts.length > 1 ? parts[parts.length - 1] : '';
        if (_nameFix && (r.name !== _nameFix || !r.owner)) {
          r.name = _nameFix;
          if (!r.owner) r.owner = _ownerFix;
          sessionStorage.setItem('currentRepo', JSON.stringify(r));
        }
      }
      // Issue #4962：快照里可能只有 repoKey 没有 fullName（大厅「工作台」入口会写
      // {"repoKey":""}）。这种「空壳」会让调用方误判「已选仓库」，跳过自动选仓并显示
      // 「请先在仓库下拉里选择一个仓库」。统一按「无 fullName = 未选仓库」返回 null。
      return (r && r.fullName) ? r : null;
    } catch { return null; }
  }

  // ===== 组织仓库 / 组织项目 UI 判定 =====
  // /repos/managed 返回 is_org_repo；同时把 flags 缓存在内存，供刷新后
  // sessionStorage 里的 currentRepo 还没有 isOrgRepo 时兜底。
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

  // 当前是否处于「团队组织」上下文：组织仓库和关联仓库都要保留组织标识。
  function _isTeamOrgContext() {
    var meta = _currentOrgMeta();
    if (meta) return !meta.is_personal;
    var cur = currentRepo() || {};
    if (cur.orgId) {
      var byRepo = (window._orgMetaById || {})[String(cur.orgId)] || null;
      if (byRepo) return !byRepo.is_personal;
      return false; // 快照缺失先不显示，_updateRepoOrgBadge 会补拉 /orgs 后重绘
    }
    return false;
  }

  function _platformRepoLink(repo, labelOverride) {
    var _rk = repo.repoKey || repo.repo_key || '';
    // Issue #4962：任何缺字段的仓库对象（托管行/旧会话快照）都不许渲染成
    // "undefined/undefined"——按 fullName → repo_key → owner/name 依次兜底。
    var _fn = repo.fullName || stripRepoPrefix(_rk) || '';
    if (!_fn && repo.owner && repo.name) _fn = repo.owner + '/' + repo.name;
    if (!_fn) {
      return '<span style="color:var(--t3);font-weight:500">'
        + (_tSafe('app.repo.pick_first', null, '请先在仓库下拉里选择一个仓库')) + '</span>';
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
    // 仅「组织上下文 + 当前仓库是组织仓库（is_org_repo）」显示紫色「组织项目」胶囊。
    // 个人空间、以及组织下关联的普通仓库都不显示。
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
    // 首次进入时组织元信息可能还没缓存：补一次 /orgs 后重绘，避免组织标识闪没。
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
    var label = _tSafe('app.repo.org_project', null, '组织项目');
    if (!id) return '<span style="color:var(--t2);font-weight:500">' + label + '</span>';
    var safe = id.replace(/\\/g, '\\\\').replace(/'/g, "\\'");
    var title = _tSafe('organizations.workbench.demands.title', null, '组织需求');
    return '<a href="javascript:void(0)" onclick="app._openOrgDemandCenter(\'' + safe + '\')" style="color:var(--a);font-weight:600;text-decoration:none" title="' + title + '">' + label + ' ↗</a>';
  }

  // 「组织项目」→ 组织需求中心：切到该组织的组织仓库，再进需求中心（#tasks）。
  // 组织级需求（org_dispatch 父单）落在组织仓库下，因此需求中心按组织仓库过滤
  // 即可看到该组织的组织需求；组织仓库缺失时回落到组织详情页。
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

  // 仓库下拉的选中项定位（同名仓跨平台隔离必需）。
  // 下拉每项 value 可能是带前缀的 repo_key（同名仓在多个平台并存时才唯一）；
  // 老代码到处 `sel.value = fullName`，在双平台同名仓时会命中「第一个同名项」，
  // 于是刚切到 GitHub 仓又被打回 GitCode、上层读到的平台也就错了。
  function _selectRepoOption(sel, repoKey, fullName) {
    if (!sel) return;
    var _rk = String(repoKey || '');
    var _fn = stripRepoPrefix(String(fullName || ''));
    var opts = sel.options || [];
    var i;
    // ① 平台键精确命中（唯一可靠）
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
      // ② 键不在列表里（已被解绑/未托管）：退回按裸名匹配，优先 data-rk 同平台的那一项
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
    // ③ 无平台线索：只按裸名找第一项（不改变任何状态，仅同步显示）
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

  // 选中项 → 回写 currentRepo.repoKey（自愈：老会话的 currentRepo 没有 repoKey，
  // 不补的话 api.js 不发 X-Repo-Key，后端只能按默认平台猜 —— 页面显示 A 平台、请求打 B 平台）。
  function _syncCurrentRepoKeyFromSelect() {
    try {
      // 筛选态下 select 是按关键字/来源重建的子集，selectedIndex 可能落在别的仓上；
      // 此时回写会把 currentRepo.repoKey 改错（同名跨平台尤甚），故筛选中不做自愈。
      if (_sidebarReposQuery || (_sidebarProviders && _sidebarProviders.length)) return;
      var sel = $('repoSelect');
      if (!sel || sel.selectedIndex < 0) return;
      var opt = sel.options[sel.selectedIndex];
      var rk = (opt && opt.getAttribute && opt.getAttribute('data-rk')) || '';
      if (!rk || rk.indexOf(':') <= 0) return;
      var cur = currentRepo();
      if (!cur || !cur.fullName) return;
      if (String(cur.repoKey || '') === rk) return;
      if (cur.repoKey && stripRepoPrefix(cur.repoKey) !== stripRepoPrefix(rk)) return; // 不同仓，不动
      cur.repoKey = rk;
      sessionStorage.setItem('currentRepo', JSON.stringify(cur));
    } catch (e) {}
  }

  // ── Issue #4962：侧边栏「仓库」下拉支持按名称搜索 ──
  // 原生 <select> 放不下搜索框，但也不能换成 select2：select2 会替换 DOM/改样式（与侧边栏
  // 主题不一致），且每次重渲染 destroy+init 会把正在输入的搜索打断。这里沿用在
  // DashboardView 已验收的做法：select 之上放一个输入框，按名称子串过滤选项。
  var _sidebarReposAll = [];
  // Issue #6687：置顶数量上限（前端限流提示，不改存储/端点；后端无该限制）。
  // QA B2（Issue #6583）：当前为临时工作值，定案需产品/实测收敛。
  // 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
  //   1. 取值来源：本批新增（Issue #6687 仓库置顶数量上限），非既有配置迁移
  //   2. 上游约束：无——仅前端限流提示，后端无该限制，API 写入可绕过
  //   3. 影响面：单账号置顶仓库数量的前端上限与 app.repo.pin_limit toast 文案
  //   4. 回退路径：无 env 覆盖——改值须发版
  //   5. 定案证据：<undecided: 需要置顶数量与用户使用分布实测来收敛上限
  //      （上限过大侧栏列表拥挤/存储压力，过小限制正常使用）>
  var _REPO_PIN_LIMIT = (window.__GRAPE_CONFIG__ || {}).REPO_PIN_LIMIT || null;  // null=不限 // <undecided: pending-values>
  var _sidebarReposQuery = '';
  var _sidebarProviders = [];       // Issue #5269：来源（gitcode/github/gitee...）多选筛选
  var _repoPickerOpen = false;
  // Issue #6376：仓库下拉的组织就绪门控。_orgsReady 只在 /orgs 成功返回后置 true；
  // 未就绪（含请求失败）时不画下拉，避免把未过滤的托管仓库全量当成可见集合。
  // 就绪后由 _fetchOrgs 触发一次幂等重画（_sidebarAwaitingOrgs 标记有待重画）。
  var _orgsReady = false;
  var _sidebarAwaitingOrgs = false;
  // 语言切换后 i18n 会重写 [data-i18n] 元素；触发器/弹层文案由 JS 生成，
  // 标签不再挂 data-i18n（避免被回写成占位），改在这里按新语言重算一次。
  window.addEventListener('grape:langchange', function() {
    try {
      // 无条件重绘：select 的占位/“新增仓库托管”选项、chips 与列表都由 I18N.t 生成，
      // 只 sync 标签会留下旧语言选项（空账号切 zh 时仍是 "Add new repository"）。
      // skipSelfHeal=true：语言切换是纯文案操作，列表未就绪时不得清 currentRepo/补拉。
      _paintSidebarRepoOptions(true);
    } catch (_) {
      _syncRepoPickerTrigger();
    }
  });
  window.addEventListener('grape:repo-favorite', function(ev) {
    var d = (ev && ev.detail) || {};
    var rk = String(d.repo_key || '');
    if (!rk) return;
    var all = _sidebarReposAll || [];
    var val = !!d.is_favorite;
    var at = d.favorite_at || '';
    for (var i = 0; i < all.length; i++) {
      if (all[i] && String(all[i].repo_key || '') === rk) {
        if (!!all[i].is_favorite === val && String(all[i].favorite_at || '') === at) return;
        all[i].is_favorite = val;
        all[i].favorite_at = at;
        _paintSidebarRepoOptions();
        return;
      }
    }
  });
  var _paintSelfHealDone = false;   // 下拉自检自愈只做一次
  var _sidebarEmptyConfirmed = false; // 账号确实 0 托管仓库（看门狗据此停止重试）

  // ── Issue #4962 侧边栏兜底填充节奏（架构守护 B2：数值必须有来源）──
  // 唯一来源 = 服务端注入的 window.__FEATURES__.sidebar_fill（src/api/frontend_flags.py），
  // 部署侧用 env GRAPE_FE_SIDEBAR_FILL_FIRST_DELAY_MS / _INTERVAL_MS / _MAX_TRIES 覆盖，
  // 前端不再保留可调数值。下面几个兜底值只在「新 JS 配旧 HTML（未注入）」时生效。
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

  // Issue #4962：匹配规则收口到 js/repo-search.js（window.grapeRepoMatchesQuery）——
  // 侧边栏、工作台「关联仓库」与服务端 ?q= 共用同一份实现，避免同一关键词两处结果不同。
  function _sidebarRepoMatch(r, q) {
    var fn = (typeof window !== 'undefined') && window.grapeRepoMatchesQuery;
    // helper 没加载（旧 html 配新 js）时不过滤：宁可多显示，也不把仓库藏起来
    if (typeof fn !== 'function') return true;
    return !!fn(r, q);
  }

  // Issue #5269：来源判定与侧栏平台分组同口径——repo_key 前缀优先，无前缀回落 provider，
  // 再回落 gitcode（与 _paintSidebarRepoOptions 的分组逻辑一致）。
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

  // 切换仓库/组织后清空关键字与来源筛选：旧条件会让新上下文的列表只剩「无匹配仓库」，
  // 用户会误以为仓库丢了（QA review 观察 4）。
  function _resetSidebarRepoSearch() {
    var hadQuery = !!_sidebarReposQuery;
    var hadProviders = !!(_sidebarProviders && _sidebarProviders.length);
    _sidebarReposQuery = '';
    _sidebarProviders = [];
    var inp = document.getElementById('repoSearch');
    if (inp) inp.value = '';
    if (hadQuery || hadProviders) {
      // 清空条件必须同步重绘，否则下拉仍停留在上一次筛选结果（切换仓库后其它仓库「消失」）
      _paintSidebarRepoOptions();
    }
  }

  // Issue #6376：仓库下拉可见集合按组织就绪状态确定：
  //   未就绪（含请求失败）→ null，不画未过滤全量，等组织到达后由 _fetchOrgs 重画；
  //   就绪                → 走唯一作用域入口 _scopedRepoList 过滤（个人空间不混入组织仓库，
  //                         团队组织只看本组织），只过滤一次，无「过滤后为空就换全量」的回落。
  function _scopeSidebarRepos(repos, state) {
    state = state || {};
    if (!state.ready) return null;
    var ctx = state.ctx || _orgContext();
    return _scopedRepoList(repos, ctx);
  }

  // 仓库下拉统一渲染：置顶区 → 组织仓库 → 普通仓库按平台分组。
  function _renderSidebarRepoOptions(repos) {
    _sidebarReposAll = (repos || []).slice();
    return _paintSidebarRepoOptions();
  }

  // Issue #6687：可见仓库拆成顶部置顶区（收藏项按 favorite_at 倒序）与分组区，两者互斥，
  // 保证同一仓库只渲染一次（option value 唯一，sel.value 不歧义）。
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
    // Issue #5269：来源标签多选筛选，与搜索关键字取交集（先搜后按来源）。
    if (_sidebarProviders && _sidebarProviders.length) {
      repos = repos.filter(function(r) {
        return _sidebarProviders.indexOf(_providerOfRepo(r)) >= 0;
      });
    }
    var sel = $('repoSelect');
    if (!sel) return;
    // Issue #6376：组织未就绪（含请求失败）不画未过滤全量，登记等待后由
    // _fetchOrgs 就绪回调幂等重画一次；就绪后经 _scopeSidebarRepos 过滤。
    var _orgState = { ready: _orgsReady };
    if (_orgsReady) _orgState.ctx = _orgContext();
    var _visible = _scopeSidebarRepos(repos, _orgState);
    if (_visible === null) {
      _sidebarAwaitingOrgs = true;
      return;
    }
    repos = _visible;
    var current = currentRepo();
    // Issue #6687：收藏项独立成顶部「置顶」区（跨组织跨平台），按 favorite_at 倒序；
    // 分组渲染只取非收藏项，保证同一仓库只出现一次（option value 唯一，sel.value 不歧义）。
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
      html += '<optgroup label="' + _escOpt(_tSafe('app.repo.pinned_group', null, '置顶')) + '">';
      pinned.forEach(function(r) {
        var _rkPin = r.repo_key || '';
        var _valPin = _rkPin || r.full_name;
        var selected = current &&
          (String(current.repoKey || '') ? String(current.repoKey) === _rkPin
                                         : current.fullName === r.full_name) ? ' selected' : '';
        // 组织项目沿用分组内的匿名口径（组织名 / 组织项目），不暴露具体仓库名。
        var _isOrgPin = !!(r.is_org_repo || (window._managedRepoFlags && window._managedRepoFlags[r.full_name]));
        var _labelPin;
        if (_isOrgPin) {
          var _ownerPin = String(r.full_name || '').split('/')[0] || '';
          var _orgNamePin = String(r.org_name || '').trim();
          var _prefixPin = _orgNamePin || _ownerPin;
          _labelPin = _prefixPin + ' / ' + (_tSafe('app.repo.org_project', null, '组织项目'));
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
      html += '<optgroup label="' + _escOpt(_tSafe('app.repo.org_group', null, '组织')) + '">';
      _orgProjects.forEach(function(r) {
        var selected = current && current.fullName === r.full_name ? ' selected' : '';
        // 组织自动仓库就是组织项目入口；关联仓库仍按真实仓库名展示。
        var _owner = String(r.full_name || '').split('/')[0] || '';
        var _orgName = String(r.org_name || '').trim();
        var _prefix = _orgName || _owner;
        var _orgLabel = _prefix + ' / ' + (_tSafe('app.repo.org_project', null, '组织项目'));
        html += '<option value="' + _escOpt(r.repo_key || r.full_name) + '"'
          + (r.repo_key ? ' data-rk="' + _escOpt(r.repo_key) + '"' : '') + selected + '>'
          + _escOpt(_orgLabel) + '</option>';
      });
      html += '</optgroup>';
    }
    // 按平台分组：分组键统一走 _providerOfRepo（repo_key 前缀 → provider → gitcode），
    // 与来源标签筛选同口径，避免同一仓库在标签和分组里被判定成两个来源。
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
        ? (_tSafe('app.repo.personal_group', null, '个人仓')) + ' / ' : '') + platformLabelOf(p);
      html += '<optgroup label="' + _escOpt(_groupLabel) + '">';
      list.forEach(function(r) {
        // 同名仓可能同时托管在多个平台：下拉的 value 必须唯一，否则两个同名项的 value 相同，
        // 浏览器把 sel.value = 'o/r' 解析成「第一个同名项」，选中另一个平台后立刻被打回，
        // 「点了没跳转」并让上层拿到错误平台。value 用带前缀 repo_key（无前缀的仓回落 full_name）。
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
        html += '<optgroup label="' + _escOpt((_tSafe('app.repo.external_group', null, '外部协作仓')) + ' / ' + platformLabelOf(p)) + '">';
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
      html += '<option value="" disabled>' + _escOpt(_tSafe('app.repo.no_match', null, '无匹配仓库')) + '</option>';
    }
    html += '<option value="__add__">＋ ' + _escOpt(_tSafe('app.repo.add_new', null, '新增仓库托管')) + '</option>';
    sel.innerHTML = html;
    sel.onclick = null;
    _syncCurrentRepoKeyFromSelect();
    _renderRepoProviderChips();
    _renderRepoPickerList(sel);
    _syncRepoPickerTrigger();
    _updateRepoSearchClear();

    // Issue #4962 自检（评审收敛）：只有「一条真实仓库都没有」（==0）才动本地状态并补拉一次；
    // <2 条不动——否则单仓账号每次刷新都会被清掉 currentRepo，靠自动选仓补回来。
    // 纯文案重绘（语言切换）传 skipSelfHeal，不能因列表尚未加载而清掉用户当前仓；
    // 来源筛选把列表筛空同样不算「账号没有仓库」，不在自愈范围。
    // 诊断信息只打 console（不再写 access log，避免把客户端缓存打到服务端日志）。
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
          // 诊断只在本地控制台提示（评审：不要写进服务端 access log）
          console.warn('[sidebar] empty repo list', {
            all: (_sidebarReposAll || []).length,
            q: String(_sidebarReposQuery || ''),
            org: String(localStorage.getItem('current_org_id') || '')
          });
        }
      }
    } catch (_) {}
    _updateRepoOrgBadge();
    // 刷新后 currentRepo 的 isOrgRepo 可能缺失，等 /repos/managed 返回后补一次顶栏文案。
    var _repoViews = ['dash', 'pipe', 'vod', 'issue', 'coding', 'qa', 'sre', 'chat', 'knowledge', 'skills'];
    if (_isOrgRepo(current) && _repoViews.indexOf(window._currentView || '') >= 0) {
      var _rt = $('repoTitle');
      if (_rt) _rt.innerHTML = _orgProjectLink(current.orgId);
    }
  }

  // ── Issue #5269：仓库选择弹层（搜索内嵌 + 来源多选 + 平台分组，对齐「选择引擎」）──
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
    // 与列表同作用域：来源标签只呈现当前组织作用域内真实可见的来源，
    // 否则跨组织账号会看到「有该来源标签、筛选却是 0 条」（架构守护附加观察）。
    // Issue #6376：来源标签同样等组织就绪后再取可见集合；未就绪不渲染，避免闪现未过滤来源。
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
      + _escOpt(_tSafe('app.repo.provider_all', null, '全部')) + '</button>';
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

  // 未选仓库时触发器左端的图标，与选中后的尺寸对齐。
  var _REPO_SWAP_ICON = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none"'
    + ' stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    + '<path d="m17 2 4 4-4 4M3 11v-1a4 4 0 0 1 4-4h14M7 22l-4-4 4-4m14-1v1a4 4 0 0 1-4 4H3"/></svg>';

  // Issue #6687：下拉项右侧置顶开关按 repo_key 回查仓库对象（含 is_favorite/favorite_at）。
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
    var openTitle = _tSafe('app.repo.open_on_platform', null, '在平台打开');
    var html = '';
    function optHtml(o) {
      var v = String(o.value == null ? '' : o.value);
      var text = String(o.textContent == null ? '' : o.textContent);
      var _slash = text.lastIndexOf('/');
      var shortText = _slash >= 0 ? text.slice(_slash + 1).trim() : text;
      if (v === '') {
        return text ? '<div class="sb-repoopt-empty">' + _escOpt(text) + '</div>' : '';
      }
      // 新增仓库入口固定在面板页脚，列表只留真实仓库。
      if (v === '__add__') return '';
      var rec = _repoOfOptionValue(v);
      // 老仓库键可能不带平台前缀，按仓库记录补前缀，否则外链会落到错误的域名。
      var recProv = rec ? _providerOfRepo(rec) : '';
      var hrefVal = (v.indexOf(':') > 0 || !recProv) ? v : (recProv + ':' + v);
      var openUrl = (rec && (rec.web_url || rec.webUrl)) || _vcsUrl(hrefVal, '');
      var icon = _repoIconOfValue(v, 17);
      // Issue #6687：项内置顶/取消入口——独立按钮，onclick 阻断冒泡，不触发 pickSidebarRepo 切仓。
      var pinHtml = '';
      if (rec && rec.repo_key) {
        var fav = !!rec.is_favorite;
        var pinTitle = fav ? (_tSafe('app.repo.unpin', null, '取消置顶'))
                           : (_tSafe('app.repo.pin', null, '置顶'));
        pinHtml = '<button type="button" class="sb-repoopt-pin' + (fav ? ' on' : '')
          + '" data-rk="' + _escOpt(rec.repo_key) + '"'
          + ' title="' + _escOpt(pinTitle) + '" aria-label="' + _escOpt(pinTitle) + '"'
          + ' aria-pressed="' + (fav ? 'true' : 'false') + '"'
          + ' onclick="app.toggleRepoPin(this.dataset.rk, event)">'
          + '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M16 9V4h1c.55 0 1-.45 1-1s-.45-1-1-1H7c-.55 0-1 .45-1 1s.45 1 1 1h1v5c0 1.66-1.34 3-3 3v2h5.97v7l1 1 1-1v-7H19v-2c-1.66 0-3-1.34-3-3z"/></svg></button>';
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
      // 平台由每行的平台图标表达，不再画分组标题（列表只有一种行样式）。
      if (child.tagName === 'OPTGROUP') {
        Array.prototype.forEach.call(child.children || [], function(o) { html += optHtml(o); });
      } else if (child.tagName === 'OPTION') {
        html += optHtml(child);
      }
    });
    if (!html) {
      html = '<div class="sb-repoopt-empty">'
        + _escOpt(_tSafe('app.repo.no_match', null, '无匹配仓库')) + '</div>';
    }
    list.innerHTML = html;
  }

  // 触发器文案以「当前仓库」为准，而不是回读可能被筛选重建的 select：
  // 搜索/来源筛选会重建 options 且没有 selected 项时 selectedIndex 落到占位项，
  // 回读会把文案错写成「选择仓库...」或别的仓名（Issue #5269 修复）。
  function _syncRepoPickerTrigger() {
    var sel = $('repoSelect');
    var label = $('repoPickerLabel');
    if (!label) return;
    var cur = null;
    try { cur = currentRepo(); } catch (_) {}
    // Issue #5483：触发器文案也必须受组织作用域约束。作用域外的当前仓库不得再以
    // currentRepo 文案或 selectedIndex 兜底留在标签上（否则出现「列表空、标签仍有值」）。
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
    // 仅在作用域内有有效当前仓库时才允许 selectedIndex 兜底；否则保持占位文案，
    // 避免下拉重建后把「新增仓库托管」等非仓库项误当成当前仓库名。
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
      label.textContent = _tSafe('app.repo.select', null, '选择仓库...');
      label.removeAttribute('title');
      label.classList.add('is-placeholder');
    }
    // 左端图标跟随当前仓库的平台；没有当前仓库时留「切换」图标，触发器不空一块。
    var iconEl = $('repoPickerIcon');
    if (iconEl) iconEl.innerHTML = (want && _repoIconOfValue(want, 17)) || _REPO_SWAP_ICON;
  }

  // 弹层尺寸唯一来源 = .sb-repopanel 上的 CSS 变量（--rp-max-h/--rp-min-w/--rp-edge/--rp-gap），
  // JS 只读不另写数值，避免 CSS 70vh 与 JS 420px 两套上限静默漂移（架构守护 B2/C1）。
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
    if (!minW || !capH || !edge || !gap) return;   // 变量缺失时不猜数值，保持 CSS 默认
    // 面板宽度取设计宽度，但不得超过视口安全边：窄屏下等比收窄，避免右侧溢出一截。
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
    var path = typeof ev.composedPath === 'function' ? ev.composedPath() : null;
    var inside = path
      ? path.indexOf(panel) >= 0 || (btn && path.indexOf(btn) >= 0)
      : (panel.contains && panel.contains(ev.target))
        || (btn && btn.contains && btn.contains(ev.target));
    if (inside) return;
    closeRepoPicker();
  }

  // Esc 关闭弹层并把焦点还给触发器（I3：role=dialog 的最小键盘闭环）。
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

  // Issue #6687：下拉项内置顶/取消。复用既有 PUT/DELETE /repos/favorite，
  // 成功后就地同步仓库的 is_favorite/favorite_at 并重绘；失败提示且不回滚本地状态。
  function toggleRepoPin(rk, ev) {
    if (ev) ev.stopPropagation();
    rk = String(rk || '');
    if (!rk) return;
    var _lt = function (key, vars, fallback) {
      try {
        if (typeof I18N !== 'undefined' && I18N && typeof I18N.t === 'function') {
          var _v = I18N.t(key, vars, fallback);
          if (_v !== undefined && _v !== null) return _v;
        }
      } catch (e) {}
      return fallback !== undefined ? fallback : '';
    };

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
      if (_REPO_PIN_LIMIT && favCount >= _REPO_PIN_LIMIT) {
        showToast(_lt('app.repo.pin_limit', { limit: _REPO_PIN_LIMIT }, '置顶已达上限 ' + _REPO_PIN_LIMIT + ' 个'));
        return;
      }
    }
    var url = '/repos/favorite?repo_key=' + encodeURIComponent(rk);
    var req = next ? API.put(url) : API.del(url);
    req.then(function (d) {
      repo.is_favorite = (d && typeof d.is_favorite !== 'undefined') ? !!d.is_favorite : next;
      repo.favorite_at = (repo.is_favorite && d && d.favorite_at) || '';
      _paintSidebarRepoOptions();
      try {
        window.dispatchEvent(new CustomEvent('grape:repo-favorite', {
          detail: { repo_key: rk, is_favorite: repo.is_favorite, favorite_at: repo.favorite_at || '' }
        }));
      } catch (e) {}
    }).catch(function (e) {
      showToast((_lt('app.repo.pin_failed', null, '置顶操作失败')) + ': ' + errMsg(e));
    });
  }

  // ── 需求详情深链：/app/<owner>/<repo>/#tasks/<N>（区分仓库）──
  // hash 路由只带视图与参数（#tasks/12），仓库维度放在路径里；解析器见 js/deeplink.js。
  function _appPathCtx() {
    try {
      // 权限页是 no-repo 视图，路径 /app/permissions/<tab> 不按仓库深链解析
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
      // owner 以剥净后的全称反推（GitLab 子组 owner 可含 '/'，不能只取首段）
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
      // 深链同样要带上组织归属：否则登录/刷新后顶栏与仓库下拉无法按组织过滤
      const orgId = String(repo.org_id || repo.orgId || '');
      if (orgId) state.orgId = orgId;
      if (repo.is_org_repo !== undefined || repo.isOrgRepo !== undefined) {
        state.isOrgRepo = !!(repo.is_org_repo || repo.isOrgRepo);
      }
      sessionStorage.setItem('currentRepo', JSON.stringify(state));
      if (orgId) localStorage.setItem('current_org_id', orgId);
    } catch (e) {}
    // 深链落仓后组织上下文已变：顶栏名称和仓库下拉都要按新组织重绘，
    // 否则会停留在「默认个人组织」的旧渲染上。
    _updateTbOrgName();
    initSidebarRepos();
  }

  // 把路径里的仓库落到 currentRepo（深链入口）。返回 Promise<boolean>：
  //   true = 已切到该仓库；false = 没命中/无权（已提示，路由按无仓库上下文继续）。
  function _applyAppPathRepo() {
    const ctx = _appPathCtx();
    if (!ctx) return Promise.resolve(false);
    const cur = currentRepo();
    if (cur && window.GrapeDeepLink.sameRepo(cur.fullName, ctx.full)) {
      // Issue #5483：深链仓库与 session 快照同名但组织未对齐时（旧会话 current_org_id
      // 指向 0 仓库组织），先按仓库归属对齐组织，避免 nav 作用域判定把合法深链清掉。
      if (cur.orgId) {
        try { localStorage.setItem('current_org_id', String(cur.orgId)); } catch (e) {}
      }
      return Promise.resolve(true);
    }

    function pick(list) {
      // 同名仓可能多平台并存：先收齐命中项，再按「已存在的平台 > gitcode > 列表首个」
      // 稳定选一，避免按接口返回顺序随机挑到另一个平台的同名仓。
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

    // 缓存先落（秒开），服务端结果为准（缓存可能已解绑/改名）
    let cachedHit = false;
    try {
      const c = JSON.parse(localStorage.getItem(REPO_CACHE_KEY) || 'null');
      cachedHit = pick(c && c.repos);
    } catch (e) {}

    return API.get('/repos/member').then(function (d) {
      if (pick((d && d.repos) || [])) return true;
      if (cachedHit) {
        // 缓存里有、服务端没有 → 已被解绑/无权限：清掉，别拿旧仓库打开别人的单
        try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
      }
      // 2026-11-17 现场：只弹 toast 不动地址栏，用户会停在 /app/<owner>/<repo>/ 上——
      // 每次刷新重放同一次失败，且所有仓库维度菜单都只是「静默回大厅」，现象就是
      // 「项目场景/流水线点了没反应」。这里把路径改回大厅（保留 /en 语言前缀），
      // 并丢掉指向别人仓库的 hash，避免脏 URL 反复把用户拽回同一个坑。
      try {
        if (window.history && window.history.replaceState) {
          window.history.replaceState(window.history.state, '',
            (ctx.prefix || '') + '/' + (window.location.search || ''));
        }
      } catch (e) {}
      showToast(_tSafe('app.deeplink.repo_not_found', null, '无法通过该链接进入：仓库不存在、未托管或你没有权限'), '', 6000);
      return false;
    }).catch(function () { return cachedHit; });
  }

  // 深链仓库就绪后再走原有「hash → 视图」恢复逻辑（顺序不能反：先有仓库才能开详情页）
  // 只有仓库、没有 hash（/app/owner/repo/）：直接进该仓库工作台，而不是弹仓库选择大堂

  // Vue 视图 chunk 是 ES module（defer 执行），hash 路由可能在模块注册 window.renderXxx
  // 之前就跑到这里 → 直接调用会抛 "renderXxx is not a function"，容器停在「加载中」。
  // 这里做有界重试（最多 ~4s），既修掉竞态，也不会把真正的加载失败伪装成永久 loading。
  function _ensureViewFn(name, cb, tries) {
    tries = tries || 0
    if (typeof window[name] === 'function') { cb(); return; }
    if (tries >= 40) {
      const pc = document.getElementById('pageContent');
      if (pc) pc.innerHTML = '<div class="error">' + (_tSafe('common.load_failed', null, '加载失败')) +
        '（' + name + '）</div>';
      return;
    }
    setTimeout(function () { _ensureViewFn(name, cb, tries + 1); }, 100);
  }

  function _bootRestore() {
    // Issue #5483：刷新/深链路由前必须先拿到组织清单，否则 _repoInScope 只能
    // fail-open（组织未就绪不做过滤），sessionStorage 里上一组织的 currentRepo
    // 会在 nav → tasks/autopilot 渲染时被当成合法上下文继续发仓库级请求。
    _fetchOrgs().then(function () { _bootRestoreInner(); })
      .catch(function () { _bootRestoreInner(); });
  }

  function _bootRestoreInner() {
    var _ctx0 = _appPathCtx();
    // D109 收口（2026-11-14 复核）：关系为空时不得复用任何残留仓库入口（URL 深链 /
    // sessionStorage currentRepo）——否则「清空全部 PAT 且无 OAuth」的用户刷新首页仍
    // 停在项目工作台，绕过引导门。关系空 → 先清残留，再走引导页。
    if (!_hasVcsBinding()) {
      try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
      goToRepos();
      return;
    }
    _applyAppPathRepo().then(function (hit) {
      const h = window.location.hash || '';
      if (hit && h.length <= 1) { nav(_defaultView()); return; }
      // 深链指名了仓库却没命中：多半是 boot 早于 token 落地 / 接口抖动（曾表现为
      // 「登录后第一次进 /app/owner/repo 掉回引导页，刷新一次才好」）。再试一次，
      // 仍失败才交给 _restoreNavAfterLogin —— 那里不会再用「未绑定」去夺路径。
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

  // 仓库切换后同步路径，避免 URL 与当前仓库脱节（深链分享出去指错仓库）
  // 注意：GitCode 的仓库 name 可能是显示名（≠URL path），统一以 currentRepo().fullName 为准
  // （与 currentRepo() 里「强制 URL 语义」同口径），否则会拼出 /app/owner/显示名/ 的死链。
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

  // 回仓库选择大堂：把 /app/<owner>/<repo>/ 前缀还原成根路径，
  // 否则刷新/转发仍指回上一个仓库（视图已变了，路径得跟上）
  function _syncAppPathToRoot() {
    try {
      if (!_appPathCtx()) return;
      const rootPath = _appPathPrefix() + '/';
      const next = rootPath + (window.location.hash || '');
      if ((window.location.pathname || '') === rootPath && !window.location.hash) return;
      window.history.replaceState(window.history.state, '', next);
    } catch (e) {}
  }

  // ── Issue #614：会话失效时统一清理明文凭据弹窗 ──
  // showLogin 是所有登出路径（app.logout 手动登出 / doRefresh 失败 /
  // handle401 无 retryFn 踢回登录）的最终汇聚点。在此集中关闭/清空
  // 所有含明文秘钥的弹窗与面板，避免秘钥在无人值守屏幕上残留暴露。
  function _clearSensitiveModals() {
    // 1) 统一弹层：showModal/showPrompt（grapeModalOverlay）与 showConfirm（grapeConfirmOverlay）
    closeModal();
    closeConfirm();
    // 2) 已知明文凭据面板：runtime 添加设备的凭据生成区 / AI Devspace 区
    //    （runtimes.js 一次性渲染明文 token，清空 DOM 即清除秘钥）
    var panelIds = ['addDeviceCredArea', 'addDeviceDevArea', 'aiDevspacePanel'];
    for (var i = 0; i < panelIds.length; i++) {
      var panel = document.getElementById(panelIds[i]);
      if (panel) { panel.innerHTML = ''; panel.style.display = 'none'; }
    }
    // 3) 已知敏感弹窗：SRE 添加设备弹窗、侧边栏添加设备面板、
    //    devspace 环境凭据弹窗（credModal_*，直含明文 token 安装命令）
    var modalIds = ['sreAddDeviceOverlay', 'addDeviceOverlay'];
    for (var j = 0; j < modalIds.length; j++) {
      var modal = document.getElementById(modalIds[j]);
      if (modal) modal.remove();
    }
    var credModals = document.querySelectorAll('[id^="credModal_"]');
    for (var k = 0; k < credModals.length; k++) { credModals[k].remove(); }
    // 4) 兜底：移除 body 直系子节点中 position:fixed 且 z-index∈[1000,9000)
    //    的未知遮罩层（toast 9999/10000、warn 9999、帮助抽屉 9990/9991 不在
    //    区间内，不受影响）
    var overlays = document.querySelectorAll('body > div');
    for (var m = 0; m < overlays.length; m++) {
      var node = overlays[m];
      var pos = (node.style && node.style.position) || '';
      var z = parseInt((node.style && node.style.zIndex) || '', 10);
      if (pos === 'fixed' && !isNaN(z) && z >= 1000 && z < 9000) { node.remove(); }
    }
  }

  function showLogin() {
    // Issue #614：会话失效统一清理明文凭据弹窗（所有登出路径的汇聚点，
    // 与下方 UC16e 停轮询同一收口语义）
    _clearSensitiveModals();
    // boot-watchdog 判据修复：这里标记「已进入登录路径」，不再把登录页当成「加载中」。
    // index.html 的 30s 看门狗据此跳过（仍会复核登录卡是否真的渲染出内容），
    // 否则匿名访客在 /app/ 停留 30s 必然误报「前端加载超时」（RUM 上报 → P2 派单）。
    try { window.__grapeLoginShown = true; } catch (e) {}
    document.documentElement.removeAttribute('data-logged-in');
    try {
      var _pc = document.getElementById('pageContent');
      if (_pc && _pc.querySelector('.loading')) _pc.innerHTML = '';
    } catch (e) {}
    $('loginView').classList.remove('hid');
    $('sidebar').style.display = 'none';
    $('mainView').style.display = 'none';
    // UC16e（#535 S9）：被踢回登录页时停掉后台轮询定时器——
    // 此前 doRefresh 失败清 token + showLogin 后，dashboard 30s 轮询
    // 仍在裸发 401（token 已清走「无 token」静默分支），用户只看到
    // 数据不动、得不到「请重新登录」的明确引导。showLogin 是所有
    // 踢人路径（refresh 失败/手动登出/token 失效）的统一收口，在此
    // 停轮询 = 一次修复覆盖全部入口。
    if (_refreshTimer) { clearInterval(_refreshTimer); _refreshTimer = null; }
    // Issue #600：离开/被踢时停掉流水线卡片轮询
    if (typeof stopPipePolling === 'function') stopPipePolling();
    // Issue #3734：被踢时停掉需求看板轮询（此前只收口了 dashboard/pipe，tasks 仍在
    // 每 30s 裸发 401 → 单日 2.8 万条噪声）；与 _refreshTimer/pipe 同一收口语义
    if (typeof _stopScenePoll === 'function') _stopScenePoll();
    // 清除当前视图状态——退出/过期后重新登录时 _restoreNavAfterLogin 需要重新路由
    window._currentView = '';
    renderOAuthButtons();
    // 自动聚焦用户名输入
    setTimeout(function(){var el=$('loginUser');if(el)el.focus()},100);
  }

function loadAgentTypes() {
  fetch('/api/agents/types').then(r => r.json()).then(d => {
    (d.types || []).forEach(t => { _AGENT_TYPES[t.agent_type] = t; });
  }).catch(() => {});
}

// [P0b B6] 引擎元数据（/api/engines/meta，descriptor 派生）——前端不再硬编码
// 引擎颜色表/名称判定（agents.js 徽标自此读 window._ENGINE_META/_ENGINE_DOT）。
function loadEngineMeta() {
  API.get('/engines/meta').then(d => {
    const metas = (d && d.engines) || [];
    window._ENGINE_META = metas;
    window._ENGINE_DOT = {};
    metas.forEach(m => { window._ENGINE_DOT[m.canonical] = (m.display && m.display.dot_color) || ''; });
  }).catch(() => {});
}

  function _tSafe(key, vars, fallback) {
    if (typeof vars === 'string' && fallback === undefined) { fallback = vars; vars = undefined; }
    try {
      var _i18n = (typeof window !== 'undefined' && window.I18N) || (typeof I18N !== 'undefined' ? I18N : null);
      if (_i18n && typeof _i18n.t === 'function') {
        var v = _i18n.t(key, vars, fallback);
        if (v !== undefined && v !== null) return v;
      }
    } catch (e) {}
    return fallback !== undefined ? fallback : key;
  }
  window._tSafe = _tSafe;

  function _langSafe() {
    try {
      var _i18n = (typeof window !== 'undefined' && window.I18N) || (typeof I18N !== 'undefined' ? I18N : null);
      if (_i18n && typeof _i18n.getLang === 'function') return _i18n.getLang();
    } catch (e) {}
    return 'zh';
  }

  function _langFb(zh, en) {
    try {
      var _l = (typeof localStorage !== 'undefined' && localStorage) ? localStorage.getItem('grapeLang') : null;
      if (!_l) {
        _l = (typeof location !== 'undefined' && location && typeof location.pathname === 'string' && location.pathname.indexOf('/en') === 0) ? 'en' : 'zh';
      }
      return _l === 'en' ? en : zh;
    } catch (e) { return zh; }
  }

  function showApp() {
    document.documentElement.setAttribute('data-logged-in', '1');
    try { window.__bootStartedAt = Date.now(); } catch (e) {}
    try { if (typeof window.__bootWatchdogRearm === 'function') window.__bootWatchdogRearm(); } catch (e) {}
    // 与 showLogin 的 __grapeLoginShown 配对：回到应用态后撤销登录页标记，
    // 否则 boot-watchdog 会永久跳过，真卡顿就观测不到了。
    try { window.__grapeLoginShown = false; } catch (e) {}
    $('loginView').classList.add('hid');
    // 退出登录（showLogin）会把 sidebar/mainView 写成内联 display:none。重新登录时
    // 必须摘掉这两个内联样式，交回 CSS（[data-logged-in="1"] .sb/.mn → display:flex）；
    // 否则登录后若路由直接命中 #dash（如 /app/<owner>/<repo>/ 深链，_bootRestore 不走
    // loadRepos）主区会一直隐藏——现象就是「只剩左侧栏，右侧一片空白」。
    $('sidebar').style.display = '';
    $('mainView').style.display = '';
    // 登出会清 current_org_id：重新登录默认落「个人」上下文——个人空间要能
    // 看到全部托管仓库（含被团队组织关联的），深链落仓时再由仓库归属覆盖。
    _fetchOrgs().then(function(orgs) {
      if (!localStorage.getItem('current_org_id') && orgs && orgs.length) {
        var _pid = _personalOrgId(orgs);
        if (_pid) localStorage.setItem('current_org_id', _pid);
      }
      _updateTbOrgName();
    }).catch(function() {});
    // 同一页内「退出→重新登录」不会清空侧栏 DOM：仓库下拉可能还留着上一个组织/
    // 账号的选项。按当前组织重新拉一次，避免残留上一个账号的仓库。
    initSidebarRepos();
    // 工作台已由 CSS 显示，立即展示加载中状态
    // 登录/刷新是「重新绘制」入口：先清空视图标记，否则下面的 loading 占位会盖掉
    // 深链 hash 已经渲染好的视图（如 /login#event/9717），而 _restoreNavAfterLogin
    // 的「已有视图不覆盖」守卫又会因标记非空直接 return —— 页面永久停在「加载中」。
    window._currentView = '';
    $('pageContent').innerHTML = wbTinyLoadingHtml(_tSafe('common.loading', null, '加载中...'));
    loadAgentTypes();
    loadEngineMeta();
    // 串行加载：loadProfile 获取 bindings → 根据绑定状态和 hash 路由决定渲染哪个页面
    Promise.all([loadProfile(), _loadVcsCatalog()]).then(() => {
      _bootRestore();
    }).catch(function(e) {
      if (e && (e.status === 401 || e.sessionExpired)) return;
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
      // 平台目录加载失败时显式降级为空目录，交由后端权威判定绑定态。
      if (typeof console !== 'undefined' && console.warn) console.warn('[vcs-catalog] load failed', err);
      return [];
    });
  }

  // 口径统一：前端粗判只认「仓库平台绑定」（平台卡目录内 provider）——
  // 登录渠道（华为等）不算；目录未就绪时保守视为已绑定，交由后端
  // /repos/member 的 _no_vcs_binding 权威纠正（D102-C）。
  // 注：Vue 线未搬 _appVcsCatalog 目录（旧壳的 _appLoadVcsCatalog 已随页面删除），
  // 因此目录恒为 null → 本函数当前等价于「bindings 非空」；保留它为了语义与
  // arch-weekly-11 同源，将来恢复目录即自动生效（arch 合并 d2787875）。
  // 绑定态是否已经「确知」：/auth/profile 成功返回后才置 true。
  // 未确知时绝不能按「未绑定」把带深链仓库的用户轰去引导页（那会把 /app/owner/repo/ 路径也改掉）。
  var _profileLoadedOk = false;
  // 关系快照的取回时间（ms）。工作区/我的项目/项目模板这些入口在每次进入前用它判「是否要
  // 重新取一次关系」——PAT 增删只改服务端，前端旧快照会让「已清空」的账号仍被判已接入。
  var _linksLoadedAt = 0;

  function _hasVcsBinding() {
    // D109 收口：判据 = 「当前用户是否存在仓库平台关系」（grape_t_user_repo_platform_link，
    // 未撤销行）。绑定 identities 只是登录身份，不是接入关系（huawei 纯登录渠道即为反例）。
    // 表未就绪时后端返回 source='identities'，此时沿用旧判据，避免误判。
    var _links = window.__repoPlatformLinks;
    if (_links && (_links.source === 'table' || _links.source === 'identities')) {
      // 2026-11-18：关系行在、但凭据全部失效（credential_error 非空）时仍要进项目页——
      // 项目页的凭据提示条（"已隐藏其仓库，请重新配置"）是这批用户唯一的可处置入口；
      // 判成"无绑定"会把他们送回引导页，复现 #3200 的"系统说我绑错了平台"。
      if (_links.has_any) return true;
      return ((_links.credential_broken || []).length
              || Object.keys(_links.credential_error || {}).length) > 0;
    }
    // 快照未就绪：不按 identities 猜「已接入仓库平台」——Vue 线没有 _appVcsCatalog，
    // 旧判据会把纯登录渠道（huawei 之类）当成仓库平台绑定，把无关系用户送进项目页。
    // 无快照一律按「无关系」处理，落引导页；后端 /repos/member 的 _no_vcs_binding 仍有终裁权。
    return false;
  }

  // 统一路由恢复：密码登录 / OAuth 登录 / 页面刷新共用
  // 优先级：hash 路由 > 有绑定→loadRepos > 无绑定→引导页
  function _restoreNavAfterLogin() {
    // 权限页 path 路由优先，不依赖 hash
    if (window.__PERM_TAB) {
      nav('permissions', window.__PERM_TAB);
      try { window.history.replaceState(null, '', window.location.pathname + (window.location.search || '')); } catch (_) {}
      return;
    }
    // 已有视图（如 loadRepos 同步缓存路径已渲染）→ 不覆盖。
    // 例外：视图标记有值但主区只剩 loading 占位（登录流程 showApp 刚把它盖掉），
    // 那是"未渲染"而非"已渲染"——放行按 hash 重绘，否则深链永久卡在加载中。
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
      // 有 hash 路由 → 恢复到该页面。
      // 一键部署闭环（复现修复）：未绑定平台的新用户带 hash 进入时（注册页跳转/
      // OAuth 回调携带 hash），原逻辑直接 nav() 落在空 dashboard，绕过绑定引导页
      // ——用户首次进入看不到 GitCode/GitHub 绑定提示，只剩密码补全条。
      // 修正：未绑定且无当前仓库 → 一律引导页（hash 丢弃）；绑定引导完成后正常走路由。
      const parts = hash.split('?')[0].substring(1).split('/');
      const view = parts[0];
      const param = parts[1] ? decodeURIComponent(parts[1]) : undefined;
      // Issue #5394：第三段为可选事件 seq（#coding/5394/159539）
      const hashSeq = parts[2] ? decodeURIComponent(parts[2]) : undefined;
      const hashIssue = _parseHashIssue(hash);
      const hashOpts = hashSeq || hashIssue ? { seq: hashSeq, issue: hashIssue } : undefined;
      // D109 收口：先认「用户↔仓库平台关系」，再看当前仓库。
      // 进需要仓库的视图（含 #repos 本身）时，没有关系一律引导页——
      // sessionStorage 里残留的 currentRepo 不能代替关系（撤绑后它还在）。
      // 绑定态未知（_profileLoadedOk=false）时不跳，避免误判（基线口径）。
      if (!_hasVcsBinding() && !noRepoViews.includes(view) && _profileLoadedOk) {
        goToRepos();
      } else if (noRepoViews.includes(view) || currentRepo()) {
        // Issue #4931：以报告症状入口（#autopilot/#scene-market）为入口且会话内
        // 无 currentRepo 时，先确定默认当前仓库再进入，避免仓库下拉停在占位态、
        // 「项目场景/流水线」首次点击被声明的仓库守卫误报 pick_first 的往返。
        // 仅收敛到 AUTO_DEFAULT_REPO_VIEWS，不再对 #repos 大厅/settings/tasks 等
        // NO_REPO_VIEWS 全集触发一次 /repos/managed 往返并改写其初始状态。
        // ensureCurrentRepo 内部已吞掉拉取失败；此处仍兜底 catch，避免 _applyDefaultRepo
        // 抛错（如 sessionStorage 不可用）时 nav 永不执行、页面卡在 loading 占位。
        if (_hasVcsBinding() && AUTO_DEFAULT_REPO_VIEWS.indexOf(view) >= 0 && !currentRepo()) {
          ensureCurrentRepo().then(function () { nav(view, param, hashOpts); })
            .catch(function () { nav(view, param, hashOpts); });
        } else {
          nav(view, param, hashOpts);
        }
      } else {
        // 深链指向仓库维度视图但会话无 currentRepo：交给 nav() 的仓库守卫
        // 先补默认仓库再落该视图，hash 直达（默认视图只作用于无 hash 入口）。
        nav(view, param, hashOpts);
      }
    } else if (_appPathCtx() && !currentRepo()) {
      // 深链仓库没解析出来（同上）：保留 URL，落在默认视图，刷新/重登后可恢复
      nav(_defaultView());
    } else if (_hasVcsBinding()) {
      // 有仓库平台关系无 hash → 加载仓库列表（纯登录渠道绑定不算关系 → 走引导页）
      loadRepos();
    } else if (!_hasVcsBinding()) {
      // D109：先判关系，再判残留 currentRepo —— 清空全部 PAT 且无 OAuth 时关系为 0，
      // sessionStorage 里的旧仓库必须丢弃，否则会绕过引导门直接停在项目页。
      try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
      goToRepos();
    } else if (currentRepo()) {
      // 有绑定且有当前仓库 → 默认视图
      nav(_defaultView());
    } else {
      // 有绑定且无 hash/仓库/引导需求 → 停留当前视图（显式空分支：语义=无需路由）
    }
  }

  // Issue #3734：登录恢复后回启 tasks 看板轮询。登出/被踢只切 DOM、不一定卸载
  // Vue 组件（onMounted 不会重跑），因此由 showApp 链路显式回启；startPoll 自带
  // 清旧 timer，重复调用不会产生双定时器。
  function _resumeScenePollAfterLogin() {
    if (window._currentView === 'tasks' && typeof _startScenePoll === 'function') _startScenePoll();
  }

  // 仓库平台关系刷新（D109 对象模型）：PAT / OAuth 绑定后关系行是服务端写的，
  // 前端 __repoPlatformLinks 是登录时的快照——不刷新就会「刚配完 PAT 仍被引导门拦回引导页」。
  function refreshRepoLinks() {
    return API.get('/auth/platform-links').then(function(d) {
      window.__repoPlatformLinks = d || null;
      _linksLoadedAt = Date.now();
      // /auth/profile 的字段同源；同步回 localStorage 的 user 快照，供其它判据使用
      try {
        var u = JSON.parse(localStorage.getItem('user') || '{}');
        u.repo_platform_links = d || null;
        localStorage.setItem('user', JSON.stringify(u));
      } catch (e) {}
      return d || null;
    }).catch(function() { return null; });
  }

  // 提示条已移除——未绑定用户直接显示引导页（goToRepos 处理）

  function _showBindBannerIfNeeded() {
    // 已移除——未绑定用户通过引导页引导绑定，不需要额外提示条
  }

  function loadProfile() {
    return API.get('/auth/profile').then(d => {
      const displayName = d.nickname || d.username || 'User';
      $('userName').textContent = displayName;
      $('userAvatar').textContent = (displayName || 'U')[0].toUpperCase();
      // 角色由当前组织成员关系决定（_syncUserRoleByCapability）；
      // 历史上这里按“任一所托管仓库 is_admin”写死，会把组织 owner 覆盖成成员。
      try { _syncUserRoleByCapability(currentRepo() || {}, 'Member'); } catch (e) {}
      // 同步 toolbar 用户下拉的头像和名称
      var _tbAvatar = $('tbUserAvatar'); if (_tbAvatar) _tbAvatar.textContent = (displayName || 'U')[0].toUpperCase();
      var _tbName = $('tbUserName'); if (_tbName) _tbName.textContent = displayName;
      localStorage.setItem('user', JSON.stringify(d));
      _profileLoadedOk = true;
      // D109：仓库平台关系（对象模型）。登录后进不进引导页以它为准；
      // 缺失（老后端/表未就绪回落）时 _hasVcsBinding 走 identities 旧判据。
      window.__repoPlatformLinks = d.repo_platform_links || null;
      _linksLoadedAt = Date.now();
      // 如果当前在仓库选择页，更新 Welcome 消息
      const welcomeEl = document.getElementById('welcomeUser');
      if (welcomeEl) welcomeEl.textContent = displayName;
      // 加载组织下拉列表
      _loadOrgSelect();
      // 加载右上角组织名
      _updateTbOrgName();
      // 需求 18: OAuth 首次登录补全提示条
      _checkOAuthCompletion(d);
    }).catch(function(e) {
      if (e && (e.status === 401 || e.sessionExpired)) {
        if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
        throw e;
      }
      return null;
    });
  }

  // 侧栏角色文案：能力码优先（仓库设置写 = 管理员），effective 未返回/失败时回退
  // dashData.role。文案只作呈现，直调接口仍由服务端 PEP 判定。
  function _syncUserRoleByCapability(repo, fallbackRole) {
    var el = $('userRole');
    if (!el) return;
    var apply = function (isAdmin) {
      el.textContent = isAdmin ? _tSafe('dashboard.admin') : _tSafe('dashboard.member');
    };
    var applyRole = function (role) {
      if (role === 'owner') el.textContent = _tSafe('dashboard.owner', null, '组织所有者');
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
    if (!orgId) { el.textContent = _tSafe('dashboard.member'); return; }
    // 组织成员角色是用户实际所属（/orgs.role），authz 绑定可能滞后；
    // 侧栏只表达“在当前组织是什么角色”，以成员关系为准。
    fallbackOrgRole();
  }

  function _loadOrgSelect() {
    var sel = document.getElementById('orgSelect');
    if (!sel) return;
    API.get('/orgs').then(function(orgs) {
      if (!orgs || orgs.length === 0) {
        sel.innerHTML = _tSafe('organizations.no_orgs', null, '暂无组织');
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
      // 未匹配到当前组织 → 默认选个人组织
      if (!found) {
        var personal = orgs.find(function(o) { return o.is_personal; });
        if (personal) {
          localStorage.setItem('current_org_id', personal.id);
          html = html.replace('value="' + personal.id + '"', 'value="' + personal.id + '" selected');
        }
      }
      sel.innerHTML = html;
    }).catch(function(e) {
      if (e && (e.status === 401 || e.sessionExpired || !localStorage.getItem('token'))) return;
      // 延迟重试一次（可能是 token refresh 导致的瞬时失败）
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
        }).catch(function(e2) {
          if (e2 && (e2.status === 401 || e2.sessionExpired)) return;
          sel.innerHTML = _tSafe('organizations.loading', null, '加载中...');
        });
      }, 500);
    });
  }

  // 从组织下拉的「管理」进入组织详情：先把组织上下文锁定为被管理的组织。
  // 否则详情页只是导航参数，返回工作台/浏览器后退时可能沿用旧仓库或旧快照，
  // 把 current_org_id 反向改回个人空间。
  function _openOrgManagement(orgId) {
    var id = String(orgId || '');
    if (!id) return;
    var prev = '';
    try { prev = localStorage.getItem('current_org_id') || ''; } catch (e) {}
    // 管理另一个组织时清掉旧组织的当前仓库，避免返回工作台后出现
    // “B 组织上下文 + A 组织仓库”的错配；管理当前组织则保留当前仓库。
    if (prev && prev !== id) {
      try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
    }
    try { localStorage.setItem('current_org_id', id); } catch (e) {}
    _updateTbOrgName();
    nav('organizations', id);
  }

  // ===== 工作台右上角组织下拉菜单 =====
  // 顶栏下拉菜单跟随触发器定位：菜单原来是 right:0（贴视口右边），
  // 但组织按钮不是最右侧（用户按钮在其右），菜单会偏到按钮右边不相干的位置。
  // 注意：.tb 带 backdrop-filter，会成为 position:fixed 子元素的包含块，
  // 因此 left/top 必须换算成相对 .tb 的坐标，不能用视口坐标直接赋值。
  // 菜单宽度由 CSS 固定（min(320px, 100vw - 32px)），且随视口收缩；
  // 撑开后再量，否则 display:none 时 offsetWidth 为 0，回退宽度会把菜单顶出右边界。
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
  // 组织下拉底部统一入口：创建组织（列表页不再作为入口，创建动作放在组织切换器里）。
  function _orgCreateMenuItem(menuId, variant) {
    var close = menuId === 'tbOrgMenu' ? 'app._closeOrgDropdown()' : 'document.getElementById(\'' + menuId + '\').style.display=\'none\'';
    var action = '(window.openCreateOrgModal?window.openCreateOrgModal():app.nav(\'organizations\',\'__create__\'));' + close;
    // 空间切换器与组织页共用这个入口，但两处对同一动作的称呼不同（空间 / 组织）。
    var label = variant
      ? (_tSafe("organizations.switch_org.create", null, "＋ 创建空间"))
      : (_tSafe("organizations.create_org", null, "＋ 创建组织"));
    if (variant) {
      return '<div class="wb-space-foot"><div class="' + variant + '" onclick="' + action + '">' + label + '</div></div>';
    }
    // 创建组织：优先在当前页面直接弹出创建弹窗（不切页）；全局函数未就绪时才回退到组织页。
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

  // ===== 当前组织上下文 =====
  // 「组织」是仓库下拉的作用域：顶栏名称、仓库下拉、切换组织必须共用同一个组织 id。
  // 登出会清 current_org_id，重新登录后若没人补默认值，顶栏会一直停在 i18n 的
  // 「我的组织」，仓库下拉也会退化成「所有组织的托管仓库混在一起」。
  var _orgsFetchPromise = null;
  function _fetchOrgs(force) {
    if (!force && window.__orgsList) {
      // __orgsList 只会由成功的 /orgs 响应写入；已有清单即视为组织就绪，
      // 避免「清单在、就绪标记未置」导致下拉永远等不到重画（Issue #6376）。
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
      // Issue #6376：组织就绪后补一次绘制——之前因未就绪跳过的绘制（等待中）
      // 在此幂等重画为过滤集合；请求失败则继续等待下一次 _fetchOrgs 成功。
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

  // 解析/补齐当前组织：优先跟随当前仓库的 org_id（仓库是具体的操作上下文），
  // 其次沿用已选组织，最后回落到个人组织。结果写回 localStorage.current_org_id。
  function _ensureOrgContext(orgs) {
    var list = orgs || window.__orgsList || [];
    var currentId = String(localStorage.getItem('current_org_id') || '');
    var next = '';
    // 已选组织优先：个人空间要能看到全部托管仓库（含被团队组织关联的），
    // 不能被当前仓库归属反向改写。current_org_id 缺失时默认落个人组织；
    // 深链/显式切仓会先写入仓库所属组织，再走到这里。
    if (_validOrgId(list, currentId)) next = currentId;
    else next = _personalOrgId(list);
    if (next && next !== currentId) localStorage.setItem('current_org_id', next);
    // 仓库 org_id 缺失时只用托管清单回填快照（用于「组织项目」标识），不改变组织上下文。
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

  // 仓库是否属于当前组织作用域：
  // - 个人组织：**托管的所有仓库都可见**（含被团队组织关联的普通仓库）；
  //   只排除组织自动仓库（下拉里显示为「组织项目」的那种）。
  // - 团队组织：只保留 org_id 等于该组织的仓库（含它的组织仓库）。
  function _repoInOrgScope(r, ctx) {
    ctx = ctx || _orgContext();
    if (!ctx.id) return true;   // 组织清单还没拿到：不做过滤，保持旧行为
    var oid = String(
      (r && (r.org_id || r.orgId)) ||
      (window._managedRepoOrgMap && r && window._managedRepoOrgMap[r.full_name]) || ''
    );
    if (ctx.isPersonal) {
      var isOrgRepo = !!(r && (r.is_org_repo || r.isOrgRepo ||
        (window._managedRepoFlags && r.full_name && window._managedRepoFlags[r.full_name])));
      if (isOrgRepo) return false;
      if (!oid) return true;
      var owner = (window._orgMetaById || {})[oid] ||
        (window.__orgsList || []).find(function(o) { return String(o.id) === oid; }) || null;
      return !!(owner && owner.is_personal);
    }
    return oid === String(ctx.id);
  }

  // Issue #5483：组织作用域的唯一入口。批量走 _scopedRepoList，单条谓词 _repoInScope
  // 内部复用同一批量入口（_scopedRepoList([r])），避免两套作用域判定漂移。
  // ctx 可选：switchOrg 已明确目标组织（团队/个人）时直接传入，避免再走
  // _ensureOrgContext 读取尚未落地的 current_org_id。不传则取当前组织上下文。
  function _scopedRepoList(list, ctx) {
    if (!Array.isArray(list)) return [];
    if (!window.__orgsList || !window.__orgsList.length) return list.slice(); // 清单未就绪：fail-open
    ctx = ctx || _orgContext();
    return list.filter(function(r) { return _repoInOrgScope(r, ctx); });
  }

  function _repoInScope(r) {
    if (!r) return false;
    // 复用批量唯一入口：单条即「过滤后仍保留」。
    return _scopedRepoList([r]).length === 1;
  }

  // 当前组织（团队）是否已无可作用域仓库：用于区分「自动补仓」与「组织空态」。
  // 清单未加载 / 传入列表为空（未知）时返回 false，交给其它分支处理。
  function _orgScopeEmpty(list) {
    if (!window.__orgsList || !window.__orgsList.length) return false;
    var all = (list === undefined) ? _sidebarReposAll : list;
    if (!all || !all.length) return false;
    return _scopedRepoList(all).length === 0;
  }

  // 团队组织上下文下按仓库归属反向对齐顶栏组织。返回是否发生切换，调用方据此重绘下拉。
  // 复用 _orgMetaById 缓存，避免每次两次 list.find；缓存未命中再回落清单查找。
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
    if (!repoMeta) return false;
    if (String(repoMeta.id) === curId) return false;
    // 个人空间本就可见全部可访问仓库：团队组织显式选中个人归属仓库时切到个人空间，
    // 避免随后被作用域判定清掉、被静默替换成团队默认仓。
    localStorage.setItem('current_org_id', oid);
    return true;
  }

  function _orgMetaFor(orgId) {
    var id = String(orgId || '');
    if (!id) return null;
    var list = window.__orgsList || [];
    var found = list.find(function(o) { return String(o && o.id) === id; });
    return found || (window._orgMetaById || {})[id] || null;
  }

  function _orgRepoBuckets(list, orgId) {
    var id = String(orgId || '');
    var orgRepo = null;
    var linked = [];
    (list || []).forEach(function(r) {
      var st = _defaultRepoState(r);
      if (!st) return;
      st.orgId = id;
      st.isOrgRepo = !!r.is_org_repo;
      if (st.isOrgRepo) {
        if (!orgRepo) orgRepo = st;
      } else {
        linked.push(st);
      }
    });
    return { orgRepo: orgRepo, linked: linked };
  }

  var _orgLinkedRepoStates = {};

  function _orgLinkedRepoPlaceholderHtml(orgId, linked, meta) {
    var items = (linked || []).map(function(st) {
      var key = st.repoKey || st.fullName;
      return '<button type="button" class="btn-p wb-empty-btn" style="margin-top:0;width:100%"'
        + ' onclick="app._enterOrgLinkedRepo(\'' + _escOpt(orgId) + '\',\'' + _escOpt(key) + '\')">'
        + _escOpt(st.fullName) + '</button>';
    }).join('');
    var upgrade = '';
    var legacy = !!(meta && (meta.org_mode === 'legacy' || meta.upgrade_required));
    var canUpgrade = !!(meta && (meta.role === 'owner' || meta.role === 'admin'));
    if (legacy && canUpgrade) {
      upgrade = '<div class="wb-empty-d" style="margin-top:16px">'
        + _escOpt(I18N.t('organizations.detail.upgrade_title')) + '</div>'
        + '<div class="wb-empty-d">' + _escOpt(I18N.t('organizations.detail.upgrade_hint')) + '</div>'
        + '<button type="button" class="btn-p wb-empty-btn"'
        + ' onclick="app._upgradeLegacyOrgFromWorkbench(\'' + _escOpt(orgId) + '\')">'
        + _escOpt(I18N.t('organizations.detail.upgrade_button')) + '</button>';
    }
    return '<div class="wb-empty">'
      + '<div class="wb-empty-card">'
      + '<div class="wb-empty-ic" aria-hidden="true">📦</div>'
      + '<div class="wb-empty-t">'
      + _escOpt(I18N.t('organizations.switch_org.org_repo_missing_title', { n: (linked || []).length }))
      + '</div>'
      + '<div class="wb-empty-d">'
      + _escOpt(I18N.t('organizations.switch_org.org_repo_missing_hint'))
      + '</div>'
      + '<div style="margin-top:16px;display:flex;flex-direction:column;gap:8px;width:100%;max-width:340px">'
      + items + '</div>'
      + upgrade
      + '<button type="button" class="btn-p wb-empty-btn" onclick="app.goToRepos()">'
      + _escOpt(I18N.t('app.repo.back_to_select')) + '</button>'
      + '</div>'
      + '</div>';
  }

  function _multiLinkedFallbackFor(orgId, rawList) {
    var id = String(orgId || '');
    var meta = _orgMetaFor(id);
    if (!meta || meta.is_personal) return null;
    var scoped = _scopedRepoList(rawList || [], { id: id, isPersonal: false });
    var buckets = _orgRepoBuckets(scoped, id);
    if (buckets.orgRepo || buckets.linked.length <= 1) return null;
    _orgLinkedRepoStates[id] = buckets.linked;
    return {
      orgId: id,
      linked: buckets.linked,
      meta: meta,
      html: _orgLinkedRepoPlaceholderHtml(id, buckets.linked, meta)
    };
  }

  function _enterOrgLinkedRepo(orgId, key) {
    var id = String(orgId || '');
    var k = String(key || '');
    var list = _orgLinkedRepoStates[id] || [];
    var state = list.find(function(st) {
      return (st.repoKey || st.fullName) === k || st.fullName === k;
    });
    if (!state) return;
    state.orgId = id;
    state.isOrgRepo = false;
    localStorage.setItem('current_org_id', id);
    _applyRepoState(state, { keepOrgContext: true });
    initSidebarRepos();
    showToast(I18N.t('organizations.switch_org.success'));
    nav('dash');
  }

  function _upgradeLegacyOrgFromWorkbench(orgId) {
    var id = String(orgId || '');
    if (!id) return;
    var meta = _orgMetaFor(id);
    if (meta && meta.role !== 'owner' && meta.role !== 'admin') {
      showToast(I18N.t('organizations.detail.upgrade_admin_hint'));
      return;
    }
    API.post('/orgs/' + encodeURIComponent(id) + '/provision/upgrade').then(function(res) {
      if (res && String(res.provision_status || '') === 'failed') {
        showToast(I18N.t('organizations.detail.upgrade_failed_fallback'));
        return;
      }
      showToast(I18N.t('organizations.detail.upgrade_started'));
    }).catch(function() {
      showToast(I18N.t('organizations.detail.upgrade_failed_fallback'));
    });
  }

  // 空态占位统一 builder：组织空态（_renderOrgEmptyWorkspace）与仓库维度空态
  // （nav 的 _noRepoPlaceholder）共用同一张占位卡，样式在工作台视图样式表里。
  // I18N.t 未命中返回 key 本身，故不再拼不可达的 `|| '中文兜底'` 链。
  function _repoEmptyPlaceholderHtml(opts) {
    var o = opts || {};
    var title = o.title || _tSafe('organizations.switch_org.no_repos');
    var hint = o.hint || '';
    return '<div class="wb-empty">' +
      '<div class="wb-empty-card">' +
      '<div class="wb-empty-ic" aria-hidden="true">📦</div>' +
      '<div class="wb-empty-t">' + title + '</div>' +
      (hint ? '<div class="wb-empty-d">' + hint + '</div>' : '') +
      '<button type="button" class="btn-p wb-empty-btn" onclick="app.goToRepos()">' +
      _tSafe('app.repo.back_to_select') + '</button>' +
      '</div>' +
      '</div>';
  }

  // 空态入口统一清理仓库上下文：当前仓库与视图参数都不得跨组织/跨空态残留。
  function _clearRepoContextForEmpty() {
    try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
    try { sessionStorage.removeItem('_bindReturnView'); } catch (e) {}
    window._currentParam = null;
  }

  // 组织空态主体（无跨组织仓库请求、不沿用上一个仓库的场景/webhook）。
  function _orgEmptyPlaceholderHtml() {
    return _repoEmptyPlaceholderHtml({
      title: _tSafe('app.repo.org_scope_empty'),
      hint: _tSafe('app.repo.org_empty_hint')
    });
  }

  function _renderOrgEmptyWorkspace(view, html) {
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
    if (pt) pt.textContent = _tSafe('app.current_project');
    var rt = $('repoTitle');
    if (rt) rt.textContent = '';
    var pc = $('pageContent');
    if (pc) pc.innerHTML = html || _orgEmptyPlaceholderHtml();
    if (view) window._currentView = view;
    _updateRepoOrgBadge();
    _updateTbOrgName();
  }

  // 创建组织弹窗的数据源预热：organizations 页 / 全局创建弹窗复用同一个请求
  // （window.__orgNsPromise），避免每次打开弹窗都等 1.5~2.5s 的 VCS 外部调用。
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
    menu.innerHTML = '<div class="wb-space-note">' + (_tSafe("organizations.loading", null, "加载中...")) + '</div>';
    _fetchOrgs(true).then(function(orgs) {
      if (!orgs || orgs.length === 0) {
        menu.innerHTML = '<div class="wb-space-note">' + (_tSafe("organizations.no_orgs", null, "暂无组织")) + '</div>'
          + _orgCreateMenuItem('tbOrgMenu', 'wb-space-create');
        return;
      }
      var currentId = _ensureOrgContext(orgs);
      var html = '<div class="wb-space-group">' + (_tSafe("organizations.switch_org.title", null, "切换空间")) + '</div>';
      orgs.forEach(function(o) {
        var isActive = String(o.id) === String(currentId);
        var current = isActive ? '<span class="wb-space-current">' + (_tSafe("organizations.switch_org.current", null, "当前")) + '</span>' : '';
        // 团队空间行尾提供「查看空间」入口，点击进入该空间详情（对齐现网「管理」行为，仅换文案）；
        // 个人空间不显示，避免无意义的详情跳转。
        var manage = '';
if (!o.is_personal && (o.role === 'owner' || o.role === 'admin')) {
          manage = '<span role="button" class="wb-space-ov"'
            + ' title="' + (_tSafe("organizations.detail.open", null, "打开组织管理")) + '"'
            + ' onclick="event.stopPropagation();app._openOrgManagement(\'' + _escOpt(o.id) + '\');app._closeOrgDropdown()">'
            + (_tSafe("organizations.switch_org.view", null, "查看空间")) + '</span>';
        }
        html += '<div class="wb-space-item' + (isActive ? ' on' : '') + '"'
          + ' onclick="app.switchOrg(\'' + _escOpt(o.id) + '\');app._closeOrgDropdown()">'
          + '<span class="wb-space-avatar">' + _orgInitials(o) + '</span>'
          + '<span class="wb-space-t">'
          + '<b><span class="wb-space-name" title="' + _escOpt(o.name || '') + '">' + _escOpt(o.name || '') + '</span>' + current + '</b>'
          + '<small>' + (o.member_count || 1) + ' ' + (_tSafe("organizations.members", null, "成员")) + ' · ' + (o.role || 'member') + '</small>'
          + '</span>'
          + manage
          + '</div>';
      });
      html += _orgCreateMenuItem('tbOrgMenu', 'wb-space-create');
      menu.innerHTML = html;
    }).catch(function() {
      menu.innerHTML = '<div style="padding:8px 12px;color:var(--r);font-size:12px">' + (_tSafe("organizations.load_failed", {msg: ""}, "加载失败")) + '</div>';
    });
  }
  // 顶栏与空间切换列表共用同一套首字母规则，避免两处展示不一致。
  function _orgInitials(org) {
    var label = org.is_personal ? org.name : (org.slug || org.name);
    var words = String(label || '').trim().split(/[\s_-]+/).filter(Boolean);
    var prefix = words.length > 1
      ? words.slice(0, 2).map(function(word) { return Array.from(word)[0]; }).join('')
      : Array.from(words[0] || '').slice(0, 2).join('');
    return prefix.toUpperCase() || 'G';
  }
  function _updateTbOrgName() {
    // Issue #299: 显示当前已选空间名称（而非固定文本"我的组织"）
    var nameEl = document.getElementById('tbOrgName');
    if (!nameEl) return;
    // 登出会清 current_org_id；重新登录后必须先补默认组织（仓库所属组织 → 个人组织），
    // 否则这里直接 return，顶栏永远停在 i18n 的「我的组织」。
    _fetchOrgs().then(function(orgs) {
      if (!orgs || orgs.length === 0) return;
      // G-3：展示层只认已选组织；缺失/失效时保留 i18n 默认文案。
      // 默认组织的回填由 initSidebarRepos() 负责（重新登录后先补 current_org_id，
      // 再由后续 _updateTbOrgName() 调用显示名称），这里不再隐式改写组织上下文。
      var currentId = String(localStorage.getItem('current_org_id') || '');
      if (!_validOrgId(orgs, currentId)) return;
      var current = orgs.find(function(o) { return String(o.id) === String(currentId); });
      if (current && current.name) {
        nameEl.textContent = current.name;
        nameEl.title = current.name;
        var initials = $('tbOrgInitials');
        if (initials) initials.textContent = _orgInitials(current);
        nameEl.removeAttribute('data-i18n'); // 动态填充后移除 i18n 键，防止语言切换覆盖
      }
    }).catch(function() {});
  }

  // ===== lobby（#repos 全屏页）组织独立下拉菜单 =====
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
    menu.innerHTML = '<div class="wb-space-note">' + (_tSafe("organizations.loading", null, "加载中...")) + '</div>';
    _fetchOrgs(true).then(function(orgs) {
      if (!orgs || orgs.length === 0) {
        menu.innerHTML = '<div class="wb-space-note">' + (_tSafe("organizations.no_orgs", null, "暂无组织")) + '</div>'
          + _orgCreateMenuItem('lobbyOrgMenu', 'wb-space-create');
        return;
      }
      var currentId = _ensureOrgContext(orgs);
      var html = '<div class="wb-space-group">' + (_tSafe("organizations.switch_org.title", null, "切换空间")) + '</div>';
      orgs.forEach(function(o) {
        var isActive = String(o.id) === String(currentId);
        var current = isActive ? '<span class="wb-space-current">' + (_tSafe("organizations.switch_org.current", null, "当前")) + '</span>' : '';
        var manage = '';
        if (!o.is_personal && (o.role === 'owner' || o.role === 'admin')) {
          manage = '<span role="button" class="wb-space-ov"'
            + ' title="' + (_tSafe("organizations.detail.open", null, "打开组织管理")) + '"'
            + ' onclick="event.stopPropagation();app._openOrgManagement(\'' + _escOpt(o.id) + '\');var m=document.getElementById(\'lobbyOrgMenu\');if(m)m.style.display=\'none\'">'
            + (_tSafe("organizations.switch_org.view", null, "查看空间")) + '</span>';
        }
        html += '<div class="wb-space-item' + (isActive ? ' on' : '') + '"'
          + ' onclick="app.switchOrg(\'' + _escOpt(o.id) + '\');var m=document.getElementById(\'lobbyOrgMenu\');if(m)m.style.display=\'none\';app._updateLobbyOrgName()">'
          + '<span class="wb-space-avatar">' + _orgInitials(o) + '</span>'
          + '<span class="wb-space-t">'
          + '<b><span class="wb-space-name" title="' + _escOpt(o.name || '') + '">' + _escOpt(o.name || '') + '</span>' + current + '</b>'
          + '<small>' + (o.member_count || 1) + ' ' + (_tSafe("organizations.members", null, "成员")) + ' · ' + (o.role || 'member') + '</small>'
          + '</span>'
          + manage
          + '</div>';
      });
      html += _orgCreateMenuItem('lobbyOrgMenu', 'wb-space-create');
      menu.innerHTML = html;
    }).catch(function() {
      menu.innerHTML = '<div class="wb-space-note" style="color:var(--r)">' + (_tSafe("organizations.load_failed", {msg: ""}, "加载失败")) + '</div>';
    });
  }
  function _updateLobbyOrgName() {
    // 大厅头部的空间名由 Vue 从组织上下文派生；壳层只保证组织列表就绪并通知刷新。
    setTimeout(function() {
      _fetchOrgs().then(function(orgs) {
        if (!orgs || orgs.length === 0) return;
        _ensureOrgContext(orgs);
        try { window.dispatchEvent(new CustomEvent('grape:lobby-space')); } catch (e) {}
      }).catch(function() {});
    }, 200);
  }

  // ===== lobby（#repos 全屏页）用户下拉菜单（退出登录） =====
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

  // Sidebar user avatar dropdown (需求15: 个人资料 / 账号设置 / 登出)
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

  // OAuth 绑定回调检查——从 URL 参数提取 bind_success/bind_error 显示 toast
  function _checkBindSuccess() {
    var params = new URLSearchParams(window.location.search);
    var bindSuccess = params.get('bind_success');
    var bindError = params.get('bind_error');
    if (bindSuccess) {
      var label = (typeof window.platformLabel === 'function' && window.platformLabel(bindSuccess)) || bindSuccess;
      showToast(_tSafe('app.login.bind_success', {label: label}),
                _tSafe('app.login.bind_success_desc'));
      // D43: 绑定成功后清除仓库缓存，下次拉取获取含新平台的仓库
      localStorage.removeItem(REPO_CACHE_KEY);
      localStorage.removeItem('repo_member_cache');
      // 刷新 localStorage 中的 bindings
      try {
        var _u = JSON.parse(localStorage.getItem('user') || '{}');
        if (!_u.bindings) _u.bindings = [];
        if (_u.bindings.indexOf(bindSuccess) < 0) _u.bindings.push(bindSuccess);
        localStorage.setItem('user', JSON.stringify(_u));
      } catch(e) {}
      // 引导页成功反馈（苹果式完成感）：绑定的卡片原地变"已绑定 ✓"品牌态，
      // 光圈/箭头静默，1.6s 后再进仓库列表——替代"toast 一闪就跳走"的断崖
      var _card = document.querySelector('.ob-bind-card.' + bindSuccess + '-card, .ob-bind-card[data-provider="' + bindSuccess + '"]');
      if (!_card) {
        // 兜底：按卡片 onclick 里的 provider 匹配
        document.querySelectorAll('.ob-bind-card').forEach(function(c) {
          if ((c.getAttribute('onclick') || '').indexOf(bindSuccess) >= 0) _card = c;
        });
      }
      if (!_card || !document.querySelector('.ob-hero')) {
        // 时序兜底：OAuth 回跳时回调处理先于引导页渲染（init 顺序）——
        // 存 pending，_renderOnboardingShell 渲染完成后再应用成功态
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
} catch (e) {
        if (window.console && typeof window.console.warn === 'function') {
          window.console.warn('grape:repo-favorite dispatch failed', e);
        }
      }
      }
      // 清除 URL 参数
      var cleanUrl = window.location.pathname + window.location.hash;
      window.history.replaceState({}, '', cleanUrl);
    }
    if (bindError) {
      // P0-3：解码失败按“参数无效”处理（bind_error=100%25 会抛 URIError 中断 init）
      var rawErr = _safeDecodeParam(bindError.replace(/\+/g, ' '));
      var friendlyMsg = _translateOAuthError(rawErr || '');
      showToast(_tSafe('app.login.bind_failed'), friendlyMsg);
      var cleanUrl2 = window.location.pathname + window.location.hash;
      window.history.replaceState({}, '', cleanUrl2);
    }
    // OAuth 绑定命中历史绑定 → 转移确认
    // Issue #3097：票据不由回调 URL 传递（服务端 popup 模式故意不回传），
    // 必须调 GET /auth/transfer-context 取票；取票失败在页面内可见，不得静默。
    var needTransfer = params.get('need_transfer');
    if (needTransfer) {
      // 延迟调用，确保 account 视图已加载并注册取票函数
      setTimeout(function() {
        if (typeof window._accountFetchTransferContext === 'function') {
          window._accountFetchTransferContext(needTransfer);
        } else {
          showToast(_tSafe('app.login.bind_failed'),
                    _tSafe('app.account.transfer_context_expired'));
        }
      }, 500);
      var cleanUrl3 = window.location.pathname + window.location.hash;
      window.history.replaceState({}, '', cleanUrl3);
    }
  }

  // OAuth 错误翻译——将错误码翻译为用户可理解的语言
  function _translateOAuthError(msg) {
    if (!msg) return _tSafe('app.login.bind_failed_retry');
    // P2-i18n: 新错误码直接走 i18n key
    var errorKey = 'app.login.oauth_error_' + msg;
    var translated = _tSafe(errorKey);
    if (translated && translated !== errorKey) return translated;
    // 兼容旧的中文/英文消息
    var lower = msg.toLowerCase();
    if (lower.indexOf('access_denied') >= 0 || lower.indexOf('denied') >= 0)
      return _tSafe('app.login.oauth_cancelled');
    if (lower.indexOf('invalid_state') >= 0)
      return _tSafe('app.login.oauth_callback_error');
    if (lower.indexOf('already_bound') >= 0 || lower.indexOf('already') >= 0)
      return _tSafe('app.login.oauth_already_bound');
    return msg;
  }

  // 用户设置返回工作台
  function _accountGoBack() {
    // 优先级补位：从安全设置返回时安全横幅可能已被处理，补检被抑制的引擎引导
    setTimeout(function() { _checkEngineBanner(); }, 100);
    var sb = $('sidebar'); if (sb) sb.style.display = 'flex';
    // 未绑定仓库平台直接回引导页，不走 nav('dash') 避免 403（用户裁定 2026-11-09）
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

  // 用户菜单线框图标（对齐原型 .um-item svg：15px、1.7 线宽、跟随文字色）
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
    // 统一用户菜单项（所有页面复用）
    // 顺序：用户设置 → 账号安全（可选）→ 反馈 → 帮助 → 退出登录
    // 反馈/帮助统一在此入口，toolbar 不再放独立按钮（避免重复）
    var html = '';
    // 用户设置
    html += '<button type="button" class="um-item" onclick="app._closeUserMenus();app.nav(\'account\',\'profile\')">'
      + _UM_ICONS.profile + '<span>' + _tSafe('app.account.center_title') + '</span></button>';
    // 账号安全
    if (includeSecurity) {
      html += '<button type="button" class="um-item" onclick="app._closeUserMenus();app.nav(\'account\',\'security\')">'
        + _UM_ICONS.security + '<span>' + _tSafe('app.login.account_security_menu') + '</span></button>';
    }
    // 反馈
    html += '<button type="button" class="um-item" onclick="app._closeUserMenus();openFeedbackDialog()">'
      + _UM_ICONS.feedback + '<span>' + (_tSafe('app.feedback.link_text', null, '反馈')) + '</span></button>';
    // 帮助
    html += '<button type="button" class="um-item" onclick="app._closeUserMenus();app.openHelp()">'
      + _UM_ICONS.help + '<span>' + (_tSafe('app.help.link_text', null, '帮助')).replace('📖 ', '') + '</span></button>';
    // 退出登录
    html += '<button type="button" class="um-item danger" onclick="app._closeUserMenus();app.logout()">'
      + _UM_ICONS.logout + '<span>' + (_tSafe('app.logout', null, '退出登录')) + '</span></button>';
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

  // Toolbar 用户下拉（工作区顶部，与侧边栏菜单内容一致）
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
    // 清除仓库缓存，防止切换组织后仍显示旧组织的仓库
    localStorage.removeItem(REPO_CACHE_KEY);
    // R5: 清除内存缓存 _cachedReposData，防止语言切换渲染旧组织仓库
    _cachedReposData = null;
    // 更新组织下拉框选中项
    if (sel) {
      for (var i = 0; i < sel.options.length; i++) {
        sel.options[i].selected = (String(sel.options[i].value) === String(orgId));
      }
      sel.disabled = false;
    }
    // 切换组织后按「目标组织」重新选仓库并重渲染当前视图。
    function _applyOrgRepoSelection(managed) {
      if (managed.length > 0) {
        // 切换到第一个已托管仓库
        var first = managed[0];
        // Issue #4962：/repos/managed 行没有 owner/name（叫 repo_owner/repo_name），
        // 直接取 first.owner 会写出 owner=undefined → 工作台 403。统一走 _defaultRepoState 归一。
        var _firstState = _defaultRepoState(first) || {
          fullName: first.full_name, owner: first.repo_owner, name: first.repo_name,
          repoKey: first.repo_key || '', isOrgRepo: !!first.is_org_repo, orgId: first.org_id || ''
        };
        sessionStorage.setItem('currentRepo', JSON.stringify(_firstState));
        // 更新侧边栏仓库下拉
        initSidebarRepos();
        // 路径跟随仓库：nav 可能因作用域未就绪而不补仓/不换 URL，同步放在 nav 之前，
        // 保证切回个人空间后地址栏不再停在团队组织仓库路径。
        _syncAppPath();
        // 刷新当前页面数据（切换组织后所有视图都重新加载）
        if (window._currentView === 'repos') {
          selectRepo(first.full_name, first.owner, first.name, first.repo_key || '');
        } else if (window._currentView === 'organizations' || window._currentView === 'org-pipeline') {
          // 从空间详情/组织页切换空间：进入目标空间工作台，而不是停留在详情页
          nav('dash');
        } else if (window._currentView) {
          nav(window._currentView, _currentParam);
        }
      } else {
        // Issue #5483：目标组织 0 仓库 —— 必须收敛到组织空态，而不是沿用上一个
        // 组织的仓库（nav 会自动补仓的根因是陈旧 _sidebarReposAll + _currentParam）。
        // 与其它空态入口共用 _clearRepoContextForEmpty，清空当前仓库与视图参数；
        // 再用 orgEmpty 标记让 nav 跳过补仓。
        _clearRepoContextForEmpty();
        // 无仓库上下文：路径回到根，否则刷新仍按旧仓库路径解析回上一个组织。
        _syncAppPathToRoot();
        _sidebarReposAll = [];
        initSidebarRepos();
        showToast(_tSafe("organizations.switch_org.no_repos"));
        // 目标组织无仓库：停在目标空间的工作台空态；空间详情只由「查看空间」入口进入
        nav('dash', null, { orgEmpty: true });
      }
      // 刷新右上角组织名
      _updateTbOrgName();
      // 刷新首页"我的组织"区块高亮（如果在 #repos 页面）
      if (typeof _loadOrgSection === 'function') {
        _loadOrgSection();
      }
    }

    // Issue #2262：优先用组织作用域的 /repos/managed 选仓库。
    // /repos/member 是 VCS 侧全量列表、不含组织归属，按它选会把 currentRepo 指到
    // 个人/未归属仓库；Dashboard 的场景列表按 currentRepo 查询，于是切换团队组织后
    // 显示「暂无场景」（实际组织场景存在）。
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
        ? (_tSafe("organizations.switch_org.already_current", null, "已在当前空间"))
        : _tSafe("organizations.switch_org.success"));
    }

    function _enterTeamOrgWorkbench() {
      sessionStorage.removeItem('currentRepo');
      sessionStorage.removeItem('_bindReturnView');
      _updateTbOrgName();
      API.get('/repos/managed').then(function(md) {
        var _teamCtx = { id: String(orgId), isPersonal: false };
        var list = _scopedRepoList((md && md.repos) || [], _teamCtx);
        var buckets = _orgRepoBuckets(list, orgId);
        var orgRepo = buckets.orgRepo;
        if (orgRepo) {
          sessionStorage.setItem('currentRepo', JSON.stringify({
            fullName: orgRepo.fullName, owner: orgRepo.owner, name: orgRepo.name,
            repoKey: orgRepo.repoKey || '', isOrgRepo: true, orgId: String(orgId)
          }));
          _syncAppPath(orgRepo.owner, orgRepo.name);
          initSidebarRepos();
          _switchToast();
          nav('dash');
          return;
        }
        var linked = buckets.linked;
        if (linked.length === 1) {
          delete _orgLinkedRepoStates[String(orgId)];
          linked[0].isOrgRepo = false;
          linked[0].orgId = String(orgId);
          _applyRepoState(linked[0], { keepOrgContext: true });
          initSidebarRepos();
          _switchToast();
          nav('dash');
          return;
        }
        initSidebarRepos();
        _updateRepoOrgBadge();
        if (typeof _loadOrgSection === 'function') _loadOrgSection();
        _switchToast();
        _syncAppPathToRoot();
        if (linked.length > 1) {
          _orgLinkedRepoStates[String(orgId)] = linked;
          var html = _orgLinkedRepoPlaceholderHtml(orgId, linked, _orgMetaFor(orgId));
          nav('dash', null, { orgEmpty: true, emptyHtml: html });
          return;
        }
        delete _orgLinkedRepoStates[String(orgId)];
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
            // 个人空间优先落在「自己的」仓库（无组织归属或个人组织）：
            // 团队组织仓库会写在地址栏里，刷新时被仓库归属拉回团队组织。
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
            // 个人空间没有自己的仓库：停在目标空间的工作台空态，不跳空间详情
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
    // 元信息缓存命中还不够：必须以 __orgsList（_ensureOrgContext 的真源）为准。
    // 新建组织可能先进了 _orgMetaById，但 __orgsList 还是创建前的旧列表；
    // 此时走快路径会让 _ensureOrgContext 判定 id 无效 → 回落个人空间。
    var _knownInList = (window.__orgsList || []).some(function(o) {
      return String(o && o.id) === String(orgId);
    });
    if (_knownOrg && _knownInList) {
      if (!_knownOrg.is_personal) { _enterTeamOrgWorkbench(); return; }
      _loadOrgReposForSwitch(true);
      return;
    }
    // 组织信息还没缓存（例如从其它页面直接切）：补一次 /orgs 再决定落点。
    // 必须同步刷新 window.__orgsList：否则 _ensureOrgContext / _updateTbOrgName
    // 仍读创建前的旧列表，判定新 org id 无效后回落到个人组织，并把
    // current_org_id 覆写为个人组织（创建组织后“回到个人空间”的根因）。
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

  // 关系守卫（工作区 / 我的项目 / 项目模板共用）：进入任何「需要仓库」的页面之前，
  // 先取一次最新关系，没有关系就直接渲染绑定引导页。
  // 2026-11-16 实锤：refreshRepoLinks 此前**从未被调用**，快照只来自登录那一刻——
  // 用户清完 PAT 后前端仍认为已接入，于是"我的项目/项目模板"能进、进去后服务端报
  // 授权过期/空列表，两个页面互相打脸。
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
    // 我的项目 / 项目模板 / 工作区入口统一守卫：关系为空 → 只渲染引导页，不拉仓库。
    // （重入保护：引导页本身不调用 loadRepos，不会递归）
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
    // 先用 localStorage 缓存的仓库列表立即渲染（避免白屏），后台再刷新
    let cachedRepos = null;
    try {
      const c = JSON.parse(localStorage.getItem(REPO_CACHE_KEY) || 'null');
      if (c && c.repos && Array.isArray(c.repos)) cachedRepos = c.repos;
    } catch (e) { cachedRepos = null; }

    if (cachedRepos && !forceRefresh) {
      // Issue #82: cachedRepos 路径也需 _currentView 守卫，与 API 回调路径一致——
      // 用户已进入某页面时不应覆盖布局 DOM，只更新侧边栏下拉
      if (window._currentView && window._currentView !== '') {
        initSidebarRepos();
      } else {
        renderReposFromData(cachedRepos);
      }
    }

    API.get('/repos/member').then(d => {
      const repos = d.repos || [];
      // 更新 localStorage 缓存（记录时间）
      try {
        localStorage.setItem(REPO_CACHE_KEY, JSON.stringify({repos, ts: Date.now()}));
      } catch (e) {}
      if (cachedRepos && !forceRefresh) {
        // 后台刷新后若数据变化，轻量更新侧边栏
        initSidebarRepos();
      } else {
        // Issue #63: 异步回调里调 renderReposFromData 会操作布局 DOM
        // 如果 nav 已经执行了（_currentView 已设），说明用户已进入某页面，
        // 不应覆盖——只更新缓存，不渲染
        if (window._currentView && window._currentView !== '') {
          initSidebarRepos();
        } else {
          renderReposFromData(repos);
        }
      }
    }).catch(e => {
      if (cachedRepos) return; // 有缓存时静默，避免覆盖已渲染内容
      console.error('[loadRepos] FAILED:', e.name, e.message);
    });
  }

  function _forceSyncRepos() {
    // 绑定新平台后强制同步仓库列表（调 /repos/sync 不走缓存）
    API.post('/repos/sync').then(function(d) {
      var repos = d.repos || [];
      try {
        localStorage.setItem(REPO_CACHE_KEY, JSON.stringify({repos: repos, ts: Date.now()}));
      } catch(e) {}
      // R7: 清除内存缓存，防止语言切换用旧数据渲染
      _cachedReposData = null;
      renderReposFromData(repos);
    }).catch(function(e) {
      // 同步失败则降级为普通加载
      loadRepos(true);
    });
  }

  function renderReposFromData(repos) {
    let managedRepos = repos.filter(r => r.is_joined || r.is_hosted);
    console.log("[loadRepos] repos", JSON.stringify({total: repos.length, managed: managedRepos.length}));
    initSidebarRepos();
    // Issue #5483：当前仓库必须在当前组织作用域内，否则按「无当前仓库」处理，
    // 由作用域内列表重新选，避免团队组织上下文沿用别组织的仓库。
    let current = currentRepo();
    if (current && !_repoInScope(current)) current = null;
    // 引擎兜底引导仅服务"已进入仓库上下文（有选中仓库）"的场景（dash 渲染时
    // dashboard.js 会调 app._checkEngineBanner 补位）。此处调用只覆盖"有仓库
    // 工作台"分支的进入路径；零托管仓库分支（managedRepos.length===0，落 repos
    // 项目大厅）不弹——该场景用户的第一要务是托管仓库，引擎引导属于超前打扰
    //（历史注释曾写"两个分支都需要兜底引导"，与 _checkEngineBanner 的
    // NO_REPO_VIEWS 视图守卫矛盾，已修正——守卫本来就会拦掉 repos 视图）。

    if (managedRepos.length === 0) {
      // Issue #5483：账号整体 0 托管仓库同样是空态入口，必须清掉上一仓库/视图参数。
      _clearRepoContextForEmpty();
      _pushHistory('repos', null);
      $('sidebar').style.display = 'none';
      $('tb').style.display = 'none';
      $('mainView').style.display = 'flex';
      $('mainView').style.position = 'fixed';
      $('mainView').style.inset = '0';
      $('mainView').style.zIndex = '100';
      $('pageTitle').textContent = _tSafe('app.current_project');
      // 已绑定但无仓库 → 显示项目页空态（不是新手引导）
      renderRepoSelection(repos);
      return;
    }

    // Issue #5483：当前组织作用域内 0 仓库（但账号在其它组织有仓库）时，停在
    // 组织空态，禁止跨组织补仓（这正是刷新/深链后「复活」上一个仓库的主因）。
    // _scopedRepoList 内部已对「组织清单未就绪」fail-open，无需在调用方再判一次。
    var _orgScoped = _scopedRepoList(managedRepos);
    if (_orgScoped.length === 0) {
      _renderOrgEmptyWorkspace(window._currentView || 'dash');
      return;
    }
    if (!current) {
      var _orgCtx0 = _orgContext();
      if (_orgCtx0.meta && !_orgCtx0.isPersonal) {
        var _fallback0 = _multiLinkedFallbackFor(_orgCtx0.id, _orgScoped);
        if (_fallback0) {
          _renderOrgEmptyWorkspace(window._currentView || 'dash', _fallback0.html);
          return;
        }
      }
    }
    // 后续工作台一律使用作用域内清单（默认仓选择不得跨组织）。
    managedRepos = _orgScoped;
    if (managedRepos.length > 0) _checkEngineBanner();

    $('sidebar').style.display = 'flex';
    $('tb').style.display = 'flex';
    $('mainView').style.display = 'flex';
    $('mainView').style.position = '';
    $('mainView').style.inset = '';
    $('mainView').style.zIndex = '';
    $('pageTitle').textContent = _tSafe('app.current_project');

    // Issue #82: 仅在完全无选中仓库时才默认选第一个；
    // current 存在但不在缓存列表中时保留用户选择不覆写（避免刷新后跳变为列表首位）
    if (!current) {
      // Issue #4931：与 ensureCurrentRepo() 共用同一排序/选择器（按 full_name 升序：
      // 与 /repos/managed 后端 ORDER BY m.full_name 对齐），避免 #autopilot 入口
      // 走托管列表、无 hash 入口走成员列表时因排序口径不同选中不同首个仓库。
      if (!_applyDefaultRepo(_pickDefaultRepo(managedRepos))) sessionStorage.removeItem('currentRepo');
    }
    // Issue #278: 刷新后保持当前 URL 路由——若 hash 已指向有效子页面则导航到该页，
    // 仅当无有效 hash 时才回退默认 Dashboard，避免刷新被无条件重定向到 dash。
    var _h = window.location.hash;
    var _restored = false;
    if (_h && _h.length > 1) {
      var _hp = _h.split('?')[0].substring(1).split('/');
      var _hv = _hp[0];
      // 包含 VIEWS 数组 + nav() 视图开关中的额外视图（不在 VIEWS 但有对应渲染分支）
      var _validHashViews = VIEWS.concat(['skill-sub', 'scene-detail-local', 'autopilot', 'autopilot-detail', 'organizations', 'org-pipeline']);
      if (_validHashViews.indexOf(_hv) !== -1) {
        var _hseq = _hp[2] ? decodeURIComponent(_hp[2]) : undefined;
        var _hissue = _parseHashIssue(_h);
        nav(_hv, _hp[1] ? decodeURIComponent(_hp[1]) : undefined,
          _hseq || _hissue ? { seq: _hseq, issue: _hissue } : undefined);
        _restored = true;
      }
    }
    if (!_restored) nav(_defaultView());
  }

  // Issue #4931：把「无 currentRepo 时选中首个托管仓库」收敛为唯一实现。
  // 启动路由的非仓库视图入口（#autopilot/#scene-market 等）与 renderReposFromData()
  // 共用本函数，避免入口之间行为不对称——否则非仓库入口进入后仓库下拉停在占位态，
  // 「项目场景/流水线」首次点击会被 nav() 的仓库守卫拦下并误报 pick_first，
  // 要等 loadRepos() 顺带选中后才正常（第一次点击无效、再点一次正常）。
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

  // Issue #4931（QA Spec-1）：统一默认仓库排序口径。后端 /repos/managed 按
  // full_name 升序；/repos/member 按 repo_key 升序。两条入口都先按 full_name
  // 规范排序再取首个，跨平台前缀（gitcode:/gitee:）场景也不会选到不同仓库。
  function _pickDefaultRepo(list) {
    if (!Array.isArray(list) || !list.length) return null;
    var _keys = list.map(function(r) {
      return stripRepoPrefix(String((r && (r.full_name || r.fullName)) || ''));
    });
    var _order = list.map(function(_, i) { return i; });
    // Issue #4962：默认仓库关注优先（关注项在列表里本就置顶，这里保持同一口径），
    // 其余按名称排序，保证每次进工作台选到的是同一个仓库（可预期）。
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
    // Issue #4931（QA Standards-1）：复用唯一上下文入口 _applyRepoState，
    // 统一补齐 _syncAppPath / current_org_id 回落 / _updateRepoOrgBadge /
    // 下拉选中 / 顶栏文案，避免默认仓库写入路径与 setRepoContext 分叉漂移。
    return _applyRepoState(state, { keepOrgContext: true });
  }

  // repos 可选：传入已过滤的托管仓库候选列表（renderReposFromData 复用）；
  // 缺省时按当前组织拉 /repos/managed，失败不设默认值、保留原引导路径。
  function ensureCurrentRepo(repos) {
    var cur = currentRepo();
    // Issue #5483：当前仓库在作用域内才可直接沿用；作用域外（切组织/大厅选仓/深链
    // 落到别的组织）必须丢弃，交给作用域过滤后的列表重新选，绝不能跨组织补仓。
    if (cur && cur.fullName && _repoInScope(cur)) return Promise.resolve(cur);
    if (Array.isArray(repos)) {
      var _fb0 = _multiLinkedFallbackFor(_orgContext().id, repos);
      if (_fb0) return Promise.resolve({ _multiLinkedFallback: _fb0 });
      return Promise.resolve(_applyDefaultRepo(_pickDefaultRepo(_scopedRepoList(repos))));
    }
    return API.get('/repos/managed').then(function(d) {
      var list = (d && d.repos) || [];
      if (!_sidebarReposAll || !_sidebarReposAll.length) _sidebarReposAll = list;
      var _fb1 = _multiLinkedFallbackFor(_orgContext().id, list);
      if (_fb1) return Promise.resolve({ _multiLinkedFallback: _fb1 });
      return _applyDefaultRepo(_pickDefaultRepo(_scopedRepoList(list)));
    }).catch(function(e) {
      console.warn('[ensureCurrentRepo] /repos/managed failed:', e);
      return null;
    });
  }

  function initSidebarRepos() {
    // Lightweight version for after repo selection - just populate sidebar dropdown
    // 先拿组织清单：仓库下拉要按当前组织作用域过滤，且 currentRepo 可能缺 org_id
    //（深链 / 旧会话快照），需要用 /repos/managed 的 org_id 回填后再决定组织上下文。
    return _fetchOrgs().then(function(orgs) {
      // Issue #6376：组织上下文缺失（如登出后重新登录）时先落个人组织，使
      // /repos/managed 的 X-Org-ID 与后续作用域过滤同口径；已有选择不覆盖。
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
          // 同名仓跨平台：full_name 是两行共用的键，只按它索引会互相覆盖
          // （GitHub 仓继承 GitCode 仓的组织徽标/归属）。带前缀 repo_key 再索引一份，读侧优先用它。
          window._managedRepoFlags[r.full_name] = !!r.is_org_repo;
          window._managedRepoOrgMap[r.full_name] = r.org_id || '';
          if (r.repo_key) {
            window._managedRepoFlags[r.repo_key] = !!r.is_org_repo;
            window._managedRepoOrgMap[r.repo_key] = r.org_id || '';
          }
        });
        // 回填当前仓库的组织归属，让顶栏组织名与仓库下拉作用域跟当前仓库一致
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
        // Issue #5483：回填 orgId 后，若处于团队组织上下文且仓库归属与顶栏组织不一致，
        // 以仓库为准反向对齐（覆盖大厅选仓 / 深链 / 旧会话快照）。个人空间保持不变。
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
            sel.innerHTML = '<option value="__add__">＋ ' + (_tSafe('app.repo.add_new', null, '新增仓库托管')) + '</option>';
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
      // Issue #4962：启动瞬间 token 可能还没刷好，失败就静默会让下拉一直是空的。
      // 只在下拉仍然空时重试一次。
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
      // Reset dropdown to current repo
      const cur = currentRepo();
      const sel = $('repoSelect');
      if (cur) _selectRepoOption(sel, cur.repoKey, cur.fullName);
      // 与点击 Grape Logo「返回仓库选择大堂」一致：进入全屏仓库选择大堂（隐藏侧边栏）
      goToRepos();
      return;
    }
    const _val = stripRepoPrefix(val);
    const parts = _val.split('/');
    // 平台解析优先级：选中项的 data-rk（唯一可靠）→ 带前缀的值 → full_name 单值 map（兼容旧入口）
    const _selEl = $('repoSelect');
    const _selOpt = _selEl && _selEl.selectedIndex >= 0 ? _selEl.options[_selEl.selectedIndex] : null;
    // 显式传入的 repoKey（含平台前缀）优先：下拉未同步时按 selectedIndex 取会命中别的仓库，
    // 进而把关注/组织归属挂到错误仓库上（Issue #4962 联调实测踩到）。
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
    // 已有组织上下文（含个人）时不要被仓库归属反向改写：个人空间允许选择
    // 任意托管仓库（含被团队组织关联的）。仅上下文缺失时用仓库归属兜底。
    if (!localStorage.getItem('current_org_id') && _repoOrgId) {
      localStorage.setItem('current_org_id', _repoOrgId);
    } else if (_syncOrgFromRepo(_repoOrgId)) {
      // Issue #5483：团队组织上下文下，显式选仓以仓库归属为准反向对齐顶栏组织，
      // 个人空间不切（_syncOrgFromRepo 内部已排除）。对齐后重绘下拉作用域。
      initSidebarRepos();
    }
    _syncAppPath(parts[0], parts[1]);   // 路径跟随仓库，深链分享不会指错仓
    // 同步侧边栏下拉选中项（同名仓必须按带前缀的 repo_key 定位，裸名会命中另一个平台）
    const sel = $('repoSelect');
    if (sel) _selectRepoOption(sel, _rk, _val);
    _updateRepoOrgBadge();
    _updateTbOrgName();
    // Issue #7037：通知在跑的视图「当前仓库变了」。工作区顶部的「托管凭据未补全」
    // 提示只在挂载时算一次，切仓后必须重算，否则新仓的提示不会出现、旧仓的提示不会消失。
    try {
      window.dispatchEvent(new CustomEvent('grape:repo-change', {
        detail: { repoKey: _rk, fullName: _val }
      }));
    } catch (e) { /* 老浏览器无 CustomEvent：提示晚一次刷新，不影响切换 */ }
    nav('chat');
  }

  // 点击 Grape Logo → 返回仓库选择页（与解除托管后跳转的页面完全一致：全屏卡片页）
  // 折中方案：先叠轻量 loading 遮罩（不改变当前布局），API 返回后一次性切换 UI，避免中间态闪烁
  // 需求 18: OAuth 首次登录补全提示条
  function _checkOAuthCompletion(profile) {
    // P0-4: 检测 OAuth 登录（exchange_code 新流程或 token 旧流程）
    const params = new URLSearchParams(window.location.search);
    const isOAuthLogin = params.has('exchange_code') || params.has('token');
    // 也检查 profile 中的 email_verified 标记（exchange_code 流程下 URL 参数已被清除）
    const isEmailUnverified = profile.email_verified === 0 && !profile.email;

    if (!isOAuthLogin && !isEmailUnverified) return;  // 非 OAuth 登录且邮箱已验证 → 不弹

    // 检查是否已跳过
    const user = JSON.parse(localStorage.getItem('user') || '{}');
    const skipKey = 'oauth_completion_skipped_' + (user.username || '');
    if (localStorage.getItem(skipKey)) return;

    // 检查账号完整度
    const needsPassword = !user.has_password;
    const needsEmail = !user.email;
    const needsVerify = user.email_verified === 0;
    if (!needsPassword && !needsEmail && !needsVerify) return;  // 已完整

    // 显示提示条
    const existing = document.getElementById('oauthCompletionBanner');
    if (existing) return;  // 已显示

    const banner = document.createElement('div');
    banner.id = 'oauthCompletionBanner';
    banner.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:9999;background:var(--warn-bg, rgba(255,204,0,0.12));border-bottom:1px solid var(--warn-border, rgba(255,204,0,0.3));padding:10px 20px;display:flex;align-items:center;justify-content:center;gap:12px;font-size:13px;color:var(--t)';
    var msg;
    if (needsEmail) {
      msg = _tSafe('app.login.oauth_completion_hint');
    } else if (needsVerify) {
      msg = _tSafe('app.login.email_unverified_hint', null, _tSafe('app.login.oauth_completion_hint'));
    } else {
      msg = _tSafe('app.login.oauth_completion_hint');
    }
    banner.innerHTML =
      '<span>' + msg + '</span>' +
      '<button class="bt bt-p" style="font-size:12px;padding:4px 12px" onclick="app.nav(\'account\',\'security\')">' + _tSafe('app.login.go_to_settings') + '</button>' +
      '<button class="bt bt-o" style="font-size:12px;padding:4px 12px" onclick="app._dismissOAuthCompletion()">' + _tSafe('app.login.skip') + '</button>';
    document.body.appendChild(banner);
    // 优先级显式化（替代隐式 z-index 遮挡）：安全横幅显示前主动摘掉引擎横幅。
    // 此前两横幅靠 9999 盖 9998 维持互斥，引擎横幅会作为"幽灵 DOM"留在场上，
    // 补位链任一环漏调即成不可见残留；显式摘除后互斥由代码保证，不靠运气。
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
    // 对称复位：engineBanner 可能在场（本次安全横幅是补位/并存路径弹出的），
    // 无条件清 paddingTop 会把内容顶进残留横幅的遮挡区（见 _hideEngineBannerOnly）
    if (!document.getElementById('engineBanner')) {
      document.body.style.paddingTop = '';
    }
    // 优先级补位：安全横幅退出后，被抑制的引擎引导立即补检（幂等——
    // _checkEngineBanner 内部有 DOM/needs_worker/skip-key 多重守卫，不会重复弹）
    setTimeout(function() { _checkEngineBanner(); }, 100);
  }

  function _renderBindingGuide() {
    var _bgLang = _langSafe();
    var isZh = _bgLang === 'zh';
    var _u = JSON.parse(localStorage.getItem('user') || '{}');
    var name = (_u.nickname || _u.username || 'User').split('@')[0];
    var avatar = (name || 'U')[0].toUpperCase();

    // D102-K：引导页=仓库平台绑定，数据源必须是仓库平台卡目录
    //（/settings/vcs/platforms）——此前误用 /auth/providers（登录渠道列表），
    // 华为等纯登录渠道混进"绑定代码平台"卡片。
    // 并拉 /auth/providers 仅取各平台 OAuth 配置态（登录渠道轴的正确用途）。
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
      // #535 修复：写入共享缓存 _accountProvidersData——引导页 → bindProvider →
      // _accountBindProvider 读同一缓存判断 OAuth tab；此前只有账号安全 tab 填充它，
      // 引导路径缓存为 null 被保守猜成「未配置」（配合 account.js 的 fetch 兜底双保险）
      if (typeof _accountProvidersData !== 'undefined') _accountProvidersData = d;
      _renderOnboardingShell(providers, isZh, name, avatar);
    }).catch(function() {
      // 目录接口失败 → 空壳渲染（不做平台名兜底：硬编码双平台会让纯 PAT 部署
      // 或新接入平台出现错误候选）
      _renderOnboardingShell([], isZh, name, avatar);
    });
  }

  function _renderOnboardingShell(providers, isZh, name, avatar) {
    var d = document.getElementById('pageContent');
    if (!d) return;

    // D102-O 续：引导壳是全屏独立页，不嵌在工作区布局里（幂等，多入口行为归一）
    var _sb = document.getElementById('sidebar');
    if (_sb) _sb.style.display = 'none';
    var _tbEl = document.getElementById('tb');
    if (_tbEl) _tbEl.style.display = 'none';
    var _mv = document.getElementById('mainView');
    if (_mv) { _mv.style.position = 'fixed'; _mv.style.inset = '0'; }

    // 2026-11-14：引导页整页 Vue 化（view chunk onboarding-view.js）——
    // 卡片渲染、绑定弹层（OAuth + PAT 双模式）、回跳成功态都由组件负责，
    // 本函数只保留 shell 布局接管与挂载入口，不再字符串拼 DOM。
    d.classList.add('ob-mode');
    // view chunk 是 <script type="module">（可能晚于 defer 的 app.js 执行）——
    // 轮询等待入口就绪再挂载，避免竞态导致引导页空白/点了没响应。
    var _payload = {
      providers: providers || [],
      name: name || '',
      avatar: avatar || '',
      lang: _langSafe()
    };
    var _tries = 0;
    (function _mountOnboarding() {
      if (typeof window.renderOnboarding === 'function') {
        window.renderOnboarding(_payload);
        return;
      }
      if (_tries++ > 200) {   // ~10s 兜底：chunk 加载失败要让用户看见，而不是白屏
        d.innerHTML = '<div style="padding:40px;text-align:center;color:var(--t2)">'
          + (_tSafe('app.login.ob_chunk_failed', null, 'onboarding view failed to load'))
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
        var old = btn.textContent; btn.textContent = _tSafe('app.login.ob_engine_copied');
        setTimeout(function() { btn.textContent = old; }, 1500);
      });
    }
  }

  // ── 引擎不可用横幅（已绑定用户兜底引导，B 场景）──
  // 引导页卡片只覆盖"无绑定新用户"；已绑定用户直接进工作台，引擎不可用时
  // 由本横幅兜底（可关闭并记忆，复用 OAuth 补全横幅的 localStorage 模式）。
  // worker 上线后 needs_worker=false → 横幅自动不再出现（每次进工作台重查）。
  function _checkEngineBanner() {
    // 时序链（最终版）：token → 仓库 → 引擎。引擎引导只在用户已进入仓库
    // 上下文（选中了具体仓库）后触发——此时 token 与仓库均就绪，缺的只是
    // 引擎。仓库列表/绑定后不弹（避免在没托管仓库前提引擎）。
    if (!_hasVcsBinding()) return;  // 无接入关系：引导页专心配 token（PAT 接入同样算已接入）
    if (!currentRepo()) return;                     // 未进入仓库：不提引擎
    // 读取侧与写入侧（_dismissEngineBanner）同口径：从 localStorage.user 取 username。
    // 曾写成 `_bu.username`，而 `_bu` 在整个前端从未定义 → ReferenceError 在这里抛出，
    // 把 renderReposFromData 后半段（含结尾的 nav('dash')）整段打断：
    // _currentView 永远是空、主区永远是 showApp 写的「加载中」占位，
    // 需求中心等所有视图都进不去（2026-11-18 定位）。
    var _skipUser = {};
    try { _skipUser = JSON.parse(localStorage.getItem('user') || '{}') || {}; } catch (e) {}
    if (localStorage.getItem('engine_banner_skipped_' + (_skipUser.username || ''))) return;
    API.get('/runtime/engine-onboarding').then(function(d) {
      if (!d || !d.needs_worker) return;
      // 视图守卫：引擎引导是仓库维度的提示，非仓库视图（用户设置/任务/事件等）
      // 不弹——与 runtimes 页（页内已有空态引导）同一类排除，复用 NO_REPO_VIEWS
      // 单一事实源。currentRepo() 读的是 localStorage 持久化的
      // "最近选中仓库"，不代表用户当前正在看仓库视图，故必须另行按 _currentView 判断。
      if (NO_REPO_VIEWS.indexOf(window._currentView) >= 0) return;
      if (document.getElementById('engineBanner')) return;  // 已显示
      // 全局横幅优先级（Adobe Spectrum 替换式，评审采纳）：安全补全 > 引擎引导。
      // 安全横幅在场时引擎引导不显示（单向抑制，不互推不偏移）；
      // 其退出路径会主动调 _checkEngineBanner() 补位（见 _dismissOAuthCompletion/
      // account 安全设置完成后的 nav 返回）。
      var _ob = document.getElementById('oauthCompletionBanner');
      if (_ob) {
        // 排队可见：安全横幅在场 → 引擎引导被抑制，但在密码条上给出轻量指示
        // （纯文本 chip，无按钮无交互）——用户处理完安全条，补位检查会自动接上。
        // 不加指示时用户对"后面还有一条提示在等"零预期，补位横幅出现像惊吓。
        if (!document.getElementById('engineBannerQueued')) {
          var _chip = document.createElement('span');
          _chip.id = 'engineBannerQueued';
          _chip.style.cssText = 'font-size:11px;color:var(--t3);opacity:.8;margin-left:8px;padding:2px 10px;border:1px solid var(--b);border-radius:999px;white-space:nowrap';
          _chip.textContent = _tSafe('app.login.engine_banner_queued_hint', null, '+1');
          _ob.appendChild(_chip);
        }
        return;
      }
      var banner = document.createElement('div');
      banner.id = 'engineBanner';
      banner.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:9998;background:rgba(255,204,0,0.12);border-bottom:1px solid rgba(255,204,0,0.3);padding:10px 20px;display:flex;align-items:center;justify-content:center;gap:12px;font-size:13px;color:var(--t)';
      banner.innerHTML =
        '<span>' + _tSafe('app.login.ob_engine_banner_hint') + '</span>'
        + '<button class="bt bt-p" style="font-size:12px;padding:4px 12px" onclick="app._gotoEnginePage()">' + _tSafe('app.login.ob_engine_banner_btn') + '</button>'
        + '<button class="bt bt-o" style="font-size:12px;padding:4px 12px" onclick="app._dismissEngineBanner()">' + _tSafe('app.login.skip') + '</button>';
      document.body.appendChild(banner);
      document.body.style.paddingTop = '44px';
    }).catch(function() { /* 静默 */ });
  }

  function _dismissEngineBanner() {
    var user = JSON.parse(localStorage.getItem('user') || '{}');
    localStorage.setItem('engine_banner_skipped_' + (user.username || ''), '1');
    var b = document.getElementById('engineBanner');
    if (b) b.remove();
    // 跳过路径同样不能无条件清 paddingTop（安全横幅可能在场，见 _hideEngineBannerOnly）
    if (!document.getElementById('oauthCompletionBanner')) {
      document.body.style.paddingTop = '';
    }
  }

  // 仅隐藏引擎横幅（不写 skip-key）：供 nav 切到非仓库视图时退场用。
  // paddingTop 复位必须带 oauthCompletionBanner 在场检查——两条横幅共用同一个
  // body padding（44px），无条件清零会把安全横幅下面的页面内容顶进遮挡区。
  // 反向同理：_dismissOAuthCompletion / _checkOAuthCompletion 各自复位前先看
  // 对方是否在场，双向闭合，杜绝"内容被横幅盖住 44px"的竞态。
  function _hideEngineBannerOnly() {
    var b = document.getElementById('engineBanner');
    if (!b) return;
    b.remove();
    if (!document.getElementById('oauthCompletionBanner')) {
      document.body.style.paddingTop = '';
    }
  }

  function _gotoEnginePage() {
    // 时序引导（需求修订）：绑定完成后直接进入引擎页面——那里有完整的
    // 接入 UI（安装命令/复制/凭据管理），不在横幅弹窗里堆命令文本。
    // 跳转后自动展开"添加设备"面板（runtimes.js 渲染完成后消费此标记）
    _dismissEngineBanner();
    window._rtOpenPanelOnEnter = true;
    nav('runtimes');
  }

  // ── 离开引导页时清理标记 class ──
  function _obExitMode() {
    var d = document.getElementById('pageContent');
    if (d) d.classList.remove('ob-mode');
  }

  // ── 欢迎区域（单屏居中）──
  function _esc(s) {
    if (!s) return '';
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  // 入口守卫：关系快照过期就先刷新再决定渲染 lobby 还是引导页
  // （清 PAT 后旧快照会让 "我的项目/项目模板" 还能进来，进去后服务端又报无凭据）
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
    // 关系在、但凭据不可用（历史派生密钥解不出来 / refresh 缺失）→ 明确提示重新授权，
    // 而不是让用户以为"没有绑定"（2026-11-16 yangaiwu 现场：两处结论相反）
    try {
      var _rl = window.__repoPlatformLinks;
      if (_rl && _rl.needs_reauth && _rl.needs_reauth.length && _rl.hint) showToast(_rl.hint);
    } catch (e) {}
    _syncAppPathToRoot();
    _pushHistory('repos', null);
    // 仓库大厅 = 个人空间入口：不继承上一个团队组织，否则大厅头部显示组织名，
    // 且从这里托管的新仓库会被绑到那个组织。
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
    // 仓库大厅是全屏页：随视图挂载的 Loop/设置页头与知识/市场标题按视图收起。
    if (window.workbenchNavigation) window.workbenchNavigation.sync('repos');

    // 叠加轻量 loading 遮罩，不改动当前 DOM 布局
    let ov = document.getElementById('gotoReposOverlay');
    if (!ov) {
      ov = document.createElement('div');
      ov.id = 'gotoReposOverlay';
      ov.style.cssText = 'position:fixed;inset:0;z-index:9998;background:rgba(255,255,255,.45);display:flex;align-items:center;justify-content:center;font-size:13px;color:var(--t2)';
      ov.textContent = _tSafe('common.loading', null, '加载中...');
      document.body.appendChild(ov);
    }

    // D9（D109 收口）: 无仓库平台关系时直接显示绑定引导，不白调 /repos/member；
    // 判据 = 对象模型关系表（_hasVcsBinding），不是 identities 绑定数量。
    if (!_hasVcsBinding()) {
      // 未绑定任何平台 → 直接显示新手引导页（不渲染 lobby 壳）
      if (ov) ov.remove();
      $('sidebar').style.display = 'none';
      $('tb').style.display = 'none';
      const mv = $('mainView');
      mv.style.display = 'flex';
      mv.style.position = 'fixed';
      mv.style.inset = '0';
      mv.style.zIndex = '100';
      $('pageTitle').textContent = _tSafe('app.current_project', null, '当前项目');
      _renderBindingGuide();
      return;
    }

    // 已绑定 → 调 /repos/member 加载仓库列表
    API.get('/repos/member').then(d => {
      if (window._currentView !== 'repos') return;  // stale guard
      // 缓存数据供语言切换时轻量重渲染使用（不发 API 请求）
      _cachedReposData = d;
      // 数据就绪，一次性切换 UI
      if (ov) ov.remove();
      $('sidebar').style.display = 'none';
      $('tb').style.display = 'none';
      const mv = $('mainView');
      mv.style.display = 'flex';
      mv.style.position = 'fixed';
      mv.style.inset = '0';
      mv.style.zIndex = '100';
      $('pageTitle').textContent = _tSafe('app.current_project', null, '当前项目');
      renderRepoSelection(d.repos || []);
      // 加载 lobby 组织下拉名
      _updateTbOrgName();
      _updateLobbyOrgName();
    }).catch(e => {
      if (window._currentView !== 'repos') return;  // stale guard
      if (e.silent) return;  // Issue #372 §40: 外部 abort 静默，不显示错误
      if (ov) ov.remove();
      $('sidebar').style.display = 'none';
      $('tb').style.display = 'none';
      const mv = $('mainView');
      mv.style.display = 'flex';
      mv.style.position = 'fixed';
      mv.style.inset = '0';
      mv.style.zIndex = '100';
      $('pageTitle').textContent = _tSafe('app.current_project', null, '当前项目');
      // Token 未配置 → 显示新手引导页（不渲染 lobby 壳）
      if (e.message && (e.message.indexOf('Token') >= 0 || e.message.indexOf('未配置') >= 0)) {
        _renderBindingGuide();
        return;
      }
      const pc = $('pageContent');
      if (pc) pc.innerHTML = '<div style="max-width:900px;margin:0 auto;padding:40px 0"><div class="error">' + _tSafe('common.load_failed', null, '加载失败') + ': ' + errMsg(e) + '</div></div>';
    });
  }

  // UC16e：dashboard 轮询定时器（showLogin 统一收口清理，声明前置避免 TDZ 风险）
  let _refreshTimer = null;
  let _currentParam = null;
  let _hiddenSince = 0;
  // 语言切换时缓存 /repos/member 数据，轻量重渲染不发 API 请求
  let _cachedReposData = null;

  // R3: 清理内存缓存 _cachedReposData（供 account.js 等外部调用）
  function _clearCachedReposData() {
    _cachedReposData = null;
  }

  // _rerenderReposView: 语言切换时轻量重渲染项目列表页/引导页
  // 不发 API 请求、不闪烁 loading 遮罩——用缓存数据重新执行 HTML 拼接渲染
  function _rerenderReposView() {
    if (!_hasVcsBinding()) {
      // 未绑定 → 重新渲染引导页（引导页内部调 /auth/providers，是轻量请求）
      _renderBindingGuide();
      return;
    }
    // 已绑定 → 用缓存数据重新渲染仓库列表（不发 /repos/member）
    if (_cachedReposData) {
      $('pageTitle').textContent = _tSafe('app.current_project');
      renderRepoSelection(_cachedReposData.repos || []);
      _updateTbOrgName();
      _updateLobbyOrgName();
    } else {
      // 无缓存数据（首次加载失败等）→ fallback 到完整 goToRepos
      goToRepos();
    }
  }
  // 页面从后台回到前台时，若隐藏超过 30 秒才刷新（避免短时间切换标签页频繁刷新）
  document.addEventListener('visibilitychange', function() {
    if (document.visibilityState === 'hidden') {
      _hiddenSince = Date.now();
    } else if (document.visibilityState === 'visible' && window._currentView && _hiddenSince) {
      // Issue #86: Tab 切回前台——重设定时器（后台 setTimeout 被浏览器节流可能没触发）
      API.scheduleProactiveRefresh();
      // Issue #407: 编辑态下不重渲染（避免未保存的表单内容丢失）
      //   - _dashboardEditing: dashboard 场景编辑/创建模式（PR #598）
      //   - _chatEditing: ChatAgent 图片/视频附件 pending（本次扩展，附件闲置返回不丢）
      var _v = window._currentView || '';
      var _isSkillsView = _v.split(':')[0] === 'skills';
      if (!_isSkillsView && Date.now() - _hiddenSince > 60000 && !(window._dashboardEditing || window._chatEditing)) {
        var _baseView = _v.split(':')[0];
        setTimeout(function() { if (typeof app !== 'undefined' && app.nav) app.nav(_baseView, window._currentParam); }, 300);
      }
      _hiddenSince = 0;
    }
  });
  // ── Sidebar 分组折叠（Issue #66）──
  // 可折叠分组标题带 class="grp-tog" + data-key（localStorage 键）。
  // 默认收起（HTML 中预置 collapsed）；initGroupCollapse() 读取 localStorage
  // 同步真实状态；toggleGroup() 点击切换并写回。收起时 .grp-items 子项隐藏。
  function _readCollapsed(key) {
    // 默认 true（收起）；localStorage 存 '0'/'1'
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

  // ── Sidebar 折叠/展开（Issue #207）──
  // 桌面端：toggleSidebar() 切换 .sb.collapsed，宽度收为 0，主内容 .mn 自适应扩展。
  // 窄屏（≤768px，CSS 已 display:none）：toggleSidebar() 以 overlay 抽屉模式临时展开 sidebar。
  // 状态通过 localStorage('grapeSidebarCollapsed') 持久化，刷新后恢复。
  // initSidebarState() 在启动时读取持久化状态并同步 class（仅桌面端；窄屏始终临时展开不持久化）。
  const SB_COLLAPSE_KEY = 'grapeSidebarCollapsed';
  const SB_NARROW_MAX = 768;  // 与 app.css @media(max-width:768px) 断点一致

  function _isNarrowScreen() {
    return window.innerWidth <= SB_NARROW_MAX;
  }

  function initSidebarState() {
    const sb = $('sidebar');
    if (!sb) return;
    let collapsed = false;
    try { collapsed = localStorage.getItem(SB_COLLAPSE_KEY) === '1'; } catch (e) {}
    // 桌面端：恢复持久化折叠状态（窄屏下 sidebar 由 CSS display:none 控制，不持久化）
    const shouldCollapse = !_isNarrowScreen() && collapsed;
    if (shouldCollapse) {
      // 临时禁用 transition 避免首屏闪缩动画（Issue #207 QA 反馈）
      sb.classList.add('no-transition');
    }
    sb.classList.toggle('collapsed', shouldCollapse);
    // 更新按钮图标方向（收起后图标可视觉提示）
    _updateToggleIcon(shouldCollapse);
    if (shouldCollapse) {
      // 下一帧恢复 transition（双 rAF 确保浏览器已应用无过渡状态）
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

  // forceClose：窄屏 overlay 模式下点击遮罩关闭抽屉（不写回持久化）
  function toggleSidebar(forceClose) {
    const sb = $('sidebar');
    if (!sb) return;
    if (_isNarrowScreen()) {
      // 窄屏 overlay 抽屉模式：临时展开/收起，不持久化
      const open = sb.classList.contains('sb-drawer-open');
      if (forceClose && !open) return;
      sb.classList.toggle('sb-drawer-open', !open);
      _updateToggleIcon(false);
      const ov = $('sbOverlay');
      if (ov) ov.classList.toggle('show', !open);
      return;
    }
    // 桌面端：切换 collapsed，写回 localStorage
    const collapsed = !sb.classList.contains('collapsed');
    sb.classList.toggle('collapsed', collapsed);
    _updateToggleIcon(collapsed);
    try { localStorage.setItem(SB_COLLAPSE_KEY, collapsed ? '1' : '0'); } catch (e) {}
  }

  // 窗口尺寸跨越断点时清理窄屏 overlay 状态，避免残留 class 影响桌面布局
  let _sbWasNarrow = _isNarrowScreen();
  window.addEventListener('resize', () => {
    const nowNarrow = _isNarrowScreen();
    if (_sbWasNarrow !== nowNarrow) {
      _sbWasNarrow = nowNarrow;
      const sb = $('sidebar');
      if (sb) {
        sb.classList.remove('sb-drawer-open');
        if (!nowNarrow) {
          // 从窄屏切到桌面：恢复持久化状态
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
    if (window._currentView === 'chat' && window.innerWidth < 600) {
      const sb = $('sidebar');
      if (sb && sb.classList.contains('sb-drawer-open')) toggleSidebar(true);
    }
  });

  // 仓库维度页面拿到 403（仓库不属于当前用户 / 已解绑 / 已改名）：清掉当前仓库上下文
  // 并回仓库大厅，而不是把裸错误文本丢在内容区（2026-11-17 现场：用户从旧链接进到别人的
  // 仓库，流水线页只剩一行 "No permission to access this repository"，且 URL 仍钉着脏路径）。
  function _bailRepoForbidden() {
    try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
    showToast(_tSafe('app.repo.forbidden', null, '没有该仓库的访问权限，已切回仓库大厅'));
    goToRepos();
  }

  // Issue #5415: event detail's "→ pipeline" entry passes the event's repo_key.
  // The pipeline page always renders the *current workspace* repo, so a mismatch
  // would select nothing (or a same-numbered pipeline from another repo). Switch
  // the workspace context first; abort the navigation when the target is unusable.
  function _sameRepoKey(a, b) {
    const _a = String(a || '');
    const _b = String(b || '');
    if (!_a || !_b) return false;
    // Issue #5415：平台前缀必须同侧才可比。两侧都带前缀 → 逐字比较（同名异平台不是同一仓）；
    // 两侧都裸名 → 裸名比较（无平台信息可区分）；单边带前缀 → 不可断言同平台，判为不同，
    // 交由清单精确匹配决定切换还是中止（避免 currentRepo().fullName 恒裸名把异平台仓误判同仓）。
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
    var _lt = function (key, vars, fallback) {
      try {
        if (typeof I18N !== 'undefined' && I18N && typeof I18N.t === 'function') {
          var _v = I18N.t(key, vars, fallback);
          if (_v !== undefined && _v !== null) return _v;
        }
      } catch (e) {}
      return fallback !== undefined ? fallback : '';
    };
    if (!targetRepoKey) return true;
    const cur = currentRepo();
    if (cur && (_sameRepoKey(cur.repoKey, targetRepoKey) || _sameRepoKey(cur.fullName, targetRepoKey))) {
      return true;
    }
    const bare = stripRepoPrefix(String(targetRepoKey));
    const seg = bare.split('/');
    if (!bare || seg.length < 2) {
      showToast(_lt('events.cross_repo_unresolved', null, '无法定位事件所属仓库，已中止跳转'));
      return false;
    }
    // Only a repo in the managed/cached list is a resolvable target; a
    // syntactically valid key that we cannot resolve must abort (spec: no
    // jumping into an unselected/unusable workspace).
    const match = _findManagedRepo(targetRepoKey);
    if (!match) {
      showToast(_lt('events.cross_repo_unresolved', null, '无法定位事件所属仓库，已中止跳转'));
      return false;
    }
    const state = _defaultRepoState(match);
    if (!state) {
      showToast(_lt('events.cross_repo_unresolved', null, '无法定位事件所属仓库，已中止跳转'));
      return false;
    }
    if (!state.repoKey) state.repoKey = String(targetRepoKey);
    _applyRepoState(state);
    return true;
  }

  function nav(view, param, opts) {
    // 离开权限页：先清掉 path 路由，避免 /app/permissions/... 残留到目标页
    if (window.__PERM_TAB && view !== 'permissions') {
      window.__PERM_TAB = '';
      try {
        var _pl = (typeof I18N !== 'undefined' && I18N.getLang && _langSafe() === 'en') ? '/en' : '';
        window.history.replaceState(null, '', _pl + '/app/');
      } catch (_) {}
    }
    // Issue #3395：#plugins 深链（含 popstate 回放）在开关关闭时回退默认视图。
    if (view === 'plugins' && !PLUGINS_ENABLED) view = 'dash';
    // 组织流水线独立页面已下线：旧深链（#org-pipeline/<id>）回落到组织工作台详情。
    if (view === 'org-pipeline') view = 'organizations';
    // Issue #5415: pipeline entry from event detail carries the event's repo/stage.
    const _navOpts = opts || {};
    if (view === 'pipe' && _navOpts.repoKey && !_ensureRepoForNav(_navOpts.repoKey)) {
      return;
    }
    window._pipeFocusStage = (view === 'pipe' && _navOpts.stage) ? String(_navOpts.stage) : '';
    // 离开引导页模式：清理 .ct.ob-mode 标记
    _obExitMode();
    // 引擎横幅退场（语义对齐 _gotoEnginePage）：无论从哪条路径进入引擎页
    // （侧栏菜单/直链），横幅使命已完成——移除并恢复 padding，与横幅按钮
    // 跳转后的行为一致；_checkEngineBanner 的 runtimes 守卫只防"新弹"，
    // 不退"已在场"的横幅（实测复现：侧栏进入后横幅残留）。
    if (view === 'runtimes') _dismissEngineBanner();
    // Issue #67: 已在 knowledge 页面且 Vue 应用存在时，不重复执行 nav（防止多次 mount 报错）
    if (view === 'knowledge' && window._currentView === 'knowledge' && typeof _knowledgeVueApp !== 'undefined' && _knowledgeVueApp) {
      return;
    }
    let repo = currentRepo();
    // Issue #5483：仓库维度视图只认「作用域内的当前仓库」；作用域外一律当作无仓库，
    // 由作用域内列表重新选或落组织空态，杜绝用旧组织仓库渲染主体/发请求。
    // 同时清理 sessionStorage.currentRepo：tasks/autopilot 等 NO_REPO_VIEWS 的 Vue
    // 组件直接读 app.currentRepo() 发仓库级请求，只把局部 repo 置空无法阻止它们
    // 在刷新/深链进入 0 仓库组织后继续读上一个组织的仓库。
    if (repo && !_repoInScope(repo)) {
      try { sessionStorage.removeItem('currentRepo'); } catch (e) {}
      repo = null;
    }
    // 需求17: 未绑定平台守卫——依赖仓库的视图需检查 bindings
    var _repoDependentViews = ['dash', 'pipe', 'vod', 'issue', 'coding', 'qa', 'sre', 'chat', 'im-channel', 'skills', 'skill', 'knowledge', 'scene-market', 'scene-detail', 'scene-detail-local'];
    var _nonRepoViews = NO_REPO_VIEWS;
    // Issue #5483：切到 0 仓库组织时 switchOrg 携带 orgEmpty 标记——早退到组织空态，
    // 跳过 ensureCurrentRepo 的自动补仓（否则会拿其它组织的仓库复活上一个上下文）。
    if (opts && opts.orgEmpty && _repoDependentViews.indexOf(view) >= 0) {
      window._currentParam = param;
      _pushHistory(view, param);
      _renderOrgEmptyWorkspace(view, opts.emptyHtml || null);
      return;
    }
    if (!repo && _repoDependentViews.indexOf(view) >= 0) {
      // 检查是否未绑定
      // 判据用「用户↔仓库平台关系」（PAT 也算接入）；bindings 只有 OAuth 身份行，
      // 纯 PAT 账号会被误判成"未绑定"（2026-11-14 深度检查）
      if (!_hasVcsBinding()) {
        // 未绑定 → 提示用户并跳转到新手引导页
        var _isZh = _langSafe() === 'zh';
        showToast(_tSafe('app.login.link_platform_first'));
        goToRepos();
        return;
      }
      // 已绑定但无选中仓库 → loadRepos
      // 2026-11-17 现场：深链仓库无权时 currentRepo 被清空，此后每个仓库维度菜单
      // 都只是静默回仓库大厅——用户看到的现象是「点了没反应」。这里必须给一句话，
      // 否则"回到大厅"和"点了没生效"在视觉上无法区分。
      // Issue #4962：进入仓库维度视图时自动选一个仓库（关注优先、名称次之），
      // 不再让用户先被一句话拦住再自己找下拉框；确实一个仓库都没有时才提示。
      ensureCurrentRepo(_sidebarReposAll && _sidebarReposAll.length ? _sidebarReposAll : undefined)
        .then(function (picked) {
          if (picked && picked.fullName) { nav(view, param, opts); return; }
          if (picked && picked._multiLinkedFallback) {
            _renderOrgEmptyWorkspace(view, picked._multiLinkedFallback.html);
            return;
          }
          // Issue #5483：当前组织作用域内无仓库 → 组织空态，不再提示 pick_first/跳大厅。
          if (_orgScopeEmpty()) { _renderOrgEmptyWorkspace(view); return; }
          showToast(_tSafe('app.repo.pick_first', null, '请先在仓库下拉里选择一个仓库'));
          loadRepos();
        });
      return;
    }
    if (!repo && _nonRepoViews.indexOf(view) < 0) {
      ensureCurrentRepo(_sidebarReposAll && _sidebarReposAll.length ? _sidebarReposAll : undefined)
        .then(function (picked) {
          if (picked && picked.fullName) { nav(view, param, opts); return; }
          if (picked && picked._multiLinkedFallback) {
            _renderOrgEmptyWorkspace(view, picked._multiLinkedFallback.html);
            return;
          }
          // Issue #5483：当前组织作用域内无仓库 → 组织空态，不再提示 pick_first/跳大厅。
          if (_orgScopeEmpty()) { _renderOrgEmptyWorkspace(view); return; }
          showToast(_tSafe('app.repo.pick_first', null, '请先在仓库下拉里选择一个仓库'));
          loadRepos();
        });
      return;
    }

    // v31: 离开 Chat 页面时中断 SSE（但不清任务状态，后台任务继续跑）
    if (view !== 'chat' && typeof _chatStreamAbort !== 'undefined' && _chatStreamAbort) {
      _chatStreamAbort.abort();
      _chatStreamAbort = null;
    }
    // 离开事件详情时中断对话 SSE（后台任务继续跑）
    if (view !== 'event' && typeof _convStreamAbort !== 'undefined' && _convStreamAbort) {
      _convStreamAbort.abort();
      _convStreamAbort = null;
    }
    // Issue #342：离开事件详情立即停止 running 轮询定时器（不等下一 tick 自检，
    // 避免离开后 5s 内残留 tick 触发无效请求/局部更新）
    if (view !== 'event' && typeof _stopEventPoll === 'function') {
      _stopEventPoll();
    }

    // Issue #4260：技能详情缺 id（空/undefined/null）时回退技能列表，绝不以字面量
    // undefined 请求 /api/skills/by-id/undefined。守卫必须在任何取数之前 return；
    // popstate 重放复用本分支，天然覆盖刷新/前进后退。
    if (view === 'skill' && _isMissingSkillParam(param)) {
      showToast(_tSafe('common.invalid_param', null, '缺少或无效的技能 ID，已返回技能列表'));
      nav('skills');
      return;
    }

    // Issue #5002：场景详情缺 id → 自愈回退场景市场列表，并先把坏 hash 改写为
    // #scene-market（replaceState，不新增历史栈），同时保留观测日志便于排查来源。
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
      showToast(_tSafe('common.invalid_scene_param', null, 'Loop 参数缺失，已返回 Loop 列表'));
      nav('scene-market');
      return;
    }

    // 技能详情返回：记录来源视图（pushHistory 之前 history.state 还是上一个视图）
    if (view === 'skill') {
      const _prev = window.history.state;
      window._skillDetailFrom = (_prev && _prev.view) ? {view: _prev.view, param: _prev.param || null} : null;
    }

    window._currentParam = param;
    _pushHistory(view, param, opts);

    document.querySelectorAll('.sb-nav a').forEach(a => a.classList.remove('act'));
    const navEl = $('nav-' + view);
    if (navEl) navEl.classList.add('act');
    // 场景·技能·插件视图是市场中心的页内页签，自身无侧栏锚点，统一回指高亮市场入口（Issue #6378）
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
      // 市场页内页签的 param 指向页内实体（技能/场景/插件名），不是侧栏导航参数；
      // 若参与下面的 onclick 字面量匹配，会与同名侧栏项（如 'gitcode'）撞名而双重高亮（Issue #6378）
      if (marketTab) return;
      if (param && o.includes("'" + param + "'")) a.classList.add('act');
      else if (!param && o === "nav('" + view + "')") a.classList.add('act');
    });
    // 导航到折叠分组内的项时自动展开该分组（Issue #66）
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
    const _navFromView = window._currentView;
    const _inPlaceTasksRoute = view === 'tasks' && _navFromView === 'tasks' && typeof window._applyTasksRoute === 'function';

    // Issue #67: 离开 knowledge 页面时先卸载 Vue 应用（必须在 innerHTML 替换之前）
    if (view !== 'knowledge' && typeof _knowledgeVueApp !== 'undefined' && _knowledgeVueApp) {
      try { _knowledgeVueApp.unmount(); } catch(e) {}
      _knowledgeVueApp = null;
    }
    // [沙箱迁移] 离开 sandbox 页面时卸载 Vue 应用（与 knowledge 一致，避免内存泄漏）
    if (view !== 'sandbox' && typeof _sandboxVueApp !== 'undefined' && _sandboxVueApp) {
      try { _sandboxVueApp.unmount(); } catch(e) {}
      _sandboxVueApp = null;
    }

    // Issue #67: 已在 knowledge 页面且 Vue 应用存在时，不覆盖 DOM（避免 Vue 虚拟 DOM 不一致）
    if (!_inPlaceTasksRoute && !(view === 'knowledge' && typeof _knowledgeVueApp !== 'undefined' && _knowledgeVueApp)) {
      pc.innerHTML = wbTinyLoadingHtml(_tSafe('common.loading', null, '加载中...'));
    }

    if (_refreshTimer) { clearInterval(_refreshTimer); _refreshTimer = null; }
    // Issue #63: 切 tab 时主动取消旧请求 + 设全局 signal + 停定时轮询
    if (window._navAbortController) window._navAbortController.abort();
    window._navAbortController = new AbortController();
    window._navSignal = window._navAbortController.signal;
    window._tabSignal = null;  // 重置 tab signal
    window._currentView = view;
    if (window.workbenchNavigation) window.workbenchNavigation.sync(view);
    if ($('sidebar').classList.contains('sb-drawer-open')) toggleSidebar(true);
    // 需求24: 进入非引导页时显示未绑定提示条（在 _currentView 设置后检查）
    _showBindBannerIfNeeded();
    // 引擎引导横幅是仓库维度的提示：进入非仓库视图时隐藏（仅摘 DOM+复位
    // paddingTop，不写 skip-key——"这里不显示"不等于"永久跳过"），返回仓库
    // 视图时既有补位调用（_accountGoBack/loadRepos）会按守卫自动重弹。
    // runtimes 页沿用既有 _dismissEngineBanner 语义（页内已有空态引导）。
    if (view !== 'runtimes' && _nonRepoViews.indexOf(view) >= 0) {
      _hideEngineBannerOnly();
      // 顺带清理过期意图：_rtOpenPanelOnEnter 是"跳转引擎页自动开面板"的一次性
      // 标记，若用户中途改道去了别的视图，标记会残留在 window 上——下次任意
      // 时刻进引擎页都会无故自动弹面板。nav 离开引导链即作废。
      window._rtOpenPanelOnEnter = false;
    }
    // 离开 repos 全屏页时恢复 sidebar/tb/mainView 默认布局
    // account/organizations 分支自行隐藏 sidebar，此处统一恢复 tb/mainView
    if (view !== 'repos') {
      var sb = $('sidebar'); if (sb) sb.style.display = 'flex';
      var tb = $('tb'); if (tb) tb.style.display = 'flex';
      var mv = $('mainView'); if (mv) { mv.style.position = ''; mv.style.inset = ''; mv.style.zIndex = ''; }
    }
    // 离开需求中心时停止场景识别轮询（该全局在 IssuesView 首次渲染后才存在，保留守卫）
    if (view !== 'tasks' && typeof _stopScenePoll === 'function') _stopScenePoll();
    // 离开 observability 时停止定时轮询（同上：渲染后才挂载）
    if (view !== 'observability' && typeof stopObsAuto === 'function') stopObsAuto();
    // 离开 chat 时停止飞书接入轮询（同上：渲染后才挂载）
    if (view !== 'chat' && typeof _stopOnboardPoll === 'function') _stopOnboardPoll();
    // 离开场景中心时清除编辑标志（防止 _dashboardEditing 泄漏导致重新进入时卡在加载中）
    window._dashboardEditing = false;
    // 同家族泄漏（D 审计，2026-10-28）：_isCreateMode 原先只在"返回按钮/创建成功/创建
    // 失败"三条路径重置，用户直接点侧栏离开场景创建流程时残留 true——下次渲染 dash
    // 智能体卡片仍按创建模式跳过 skill 名显示（幽灵行为，与 _rtOpenPanelOnEnter 同款）。
    // nav 离开即统一复位（dashboard.js 有 _resetCreateMode，但闭包外用 window 直清等效）
    window._isCreateMode = false;

    if (repo) {
      // F5 refresh: ensure sidebar repo dropdown is populated even when
      // currentRepo() is restored from sessionStorage (skips loadRepos path)
      if (!$('repoSelect') || $('repoSelect').options.length <= 1) initSidebarRepos();
      _updateRepoOrgBadge();
      if (_isTeamOrgContext()) {
        var _orgLink = _orgProjectLink();
        if (_isOrgRepo(repo)) {
          // 组织仓库：只展示组织项目（组织仓库自身就是当前工作台）。
          repoTitle.innerHTML = _orgLink;
        } else {
          // 组织下的关联仓库：组织项目在前，关联仓库 + 代码仓跳转在后。
          var _linkedLabel = _tSafe('organizations.detail.repo_linked', null, '关联仓库');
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
      // 团队组织上下文：面包屑只用「组织项目 / 关联仓库」表达，不再重复“当前项目”。
      if (_isTeamOrgContext()) {
        var _pt = $('pageTitle');
        if (_pt) _pt.textContent = '';
      }
    } else {
      repoTitle.textContent = '';
      _updateRepoOrgBadge();
    }

    // 无仓库时的统一空态引导（与组织空态共用 builder，见 _repoEmptyPlaceholderHtml）
    function _noRepoPlaceholder() {
      return _repoEmptyPlaceholderHtml({ title: _tSafe('organizations.switch_org.no_repos') });
    }

    if (view === 'dash') {
      title.textContent = _tSafe('app.current_project');
      window._dashboardEditing = false;
      if (!repo) { pc.innerHTML = _noRepoPlaceholder(); return; }
      // Issue #501: 场景列表分页——不带 page 的老调用方不受影响，前端带 page 时后端按页切片
      // 切换仓库时页码/搜索词/作用域归位，避免带着旧仓库的状态拉新仓库（越界返回空列表）
      if (window._sceneListRepo !== (repo.fullName || '')) {
        window._sceneListRepo = repo.fullName || '';
        window._sceneListPage = 1;
        window._sceneListQ = '';
        window._sceneListOwner = '';
      }
      // 检索/作用域参数（Issue #501 增量）：为空时不携带，保持 URL 简洁。
      // 必须在 loadDash 内部取值——闭包外取值会被 30s 自动刷新/_sceneReload 复用旧值，静默丢筛选
      const loadDash = () => {
        // Issue #4962：owner/name 必须有效，否则会在网络上打出
        // /api/dashboard/undefined/undefined（后端 403 → 用户看到「无访问权限」）。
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
        // Issue #501 A 方案：卡片+技能链合并为 with-pipeline 单一来源（原 /scenes+with-pipeline
        // 双请求查同表同页数据双倍付费，30s 自动刷新每轮省 1 请求 1 次 DB 读）
        API.get('/scenes/with-pipeline?repo=' + encodeURIComponent(repo.owner + '/' + repo.name) + _scenePageQs + _qParam + _ownerParam + _sortParam),
      ]).then(([dashData, scenesData]) => {
        if (window._currentView !== 'dash') return;  // stale guard
        // 编辑中不覆盖 UI，避免丢失用户正在进行的修改
        if (window._dashboardEditing) return;
        // Issue #501 深审优化：挂到 window 供场景分页条局部重载（替代整页 app.nav('dash')）
        window._sceneReload = loadDash;
        // R14.17: dashboard 成功加载时清除 403 去重列表，权限恢复后可切回之前 403 的仓库
        window._tried403Repos = null;
        dashData._scenes = scenesData.scenes || [];
        // 分页角标/分页条用跨页总数 total（老后端无 total 时回退当前页条数）
        dashData._scenesTotal = (typeof scenesData.total === 'number') ? scenesData.total : (scenesData.scenes || []).length;
        // 分段控件两个作用域的条数由 with-pipeline 按当前过滤对称带回：未过滤给
        // mine_total，按人过滤给 all_total；字段缺省（老后端）时为 null。
        dashData._scenesMineTotal = (typeof scenesData.mine_total === 'number') ? scenesData.mine_total : null;
        dashData._scenesAllTotal = (typeof scenesData.all_total === 'number') ? scenesData.all_total : null;
        // A 方案：同一响应直接产出技能链映射，dashboard.js 不再二次拉 with-pipeline
        dashData._pipelines = {};
        (scenesData.scenes || []).forEach(s => { dashData._pipelines[s.id] = s.pipeline || {}; });
        dashData._owner = repo.owner;
        dashData._name = repo.name;
        renderDashboard(dashData);
        // 同步侧边栏角色文案（随仓库切换刷新）：能力码优先，effective 不可用时回退 dashData.role。
        _syncUserRoleByCapability(repo, dashData.role || 'Member');
      }).catch(e => {
        if (e.name === 'AbortError' && e.silent) return;  // Issue #63: abort 静默
        if (window._currentView !== 'dash') return;  // stale guard
        // 编辑中出错只 toast 不覆盖 UI；非编辑中清 loading 显示错误
        if (window._dashboardEditing) { app.showToast && app.showToast(_tSafe('common.load_failed') + ': ' + errMsg(e)); return; }
        // R13.6: dashboard 403 = 当前仓库无权限，自动切换到下一个有权限仓库
        if (e.status === 403) {
          sessionStorage.removeItem('currentRepo');
          // P0-3: 已尝试仓库去重，避免遍历多个 403 仓库
          if (!window._tried403Repos) window._tried403Repos = [];
          // 下拉 value 是带前缀 repo_key（同名仓跨平台隔离），被跳过的仓要按 key 记，不能只记裸名
          window._tried403Repos.push(repo.repoKey || repo.fullName);
          window._tried403Repos.push(repo.fullName);
          // 403 自动换仓上限 1 次：权限闸一旦整体失效（如 user_repos 缓存被清空），
          // 侧边栏里每个仓库都会 403，逐个切换等于把全部仓库各请求一遍
          // （实测 6s 内 40+ 个仓库），工作台表现为「项目不停刷新，最后报无权限」。
          // 只多试一个就收敛到大厅提示，用户仍可手动点其他仓库。
          var _MAX_403_SWITCH = 1;
          var _sel = $('repoSelect');
          if (window._tried403Repos.length <= _MAX_403_SWITCH && _sel && _sel.options.length > 1) {
            // 跳过第一个 "__add__" 选项，选第一个未尝试过的真实仓库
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
          // 所有仓库都试过 403 → 跳到项目大厅页并提示
          window._tried403Repos = null;
          app.showToast && app.showToast(_tSafe('common.load_failed'), _tSafe('app.error.forbidden', null, 'No accessible repository'));
          goToRepos();
          return;
        }
        pc.innerHTML = '<div class="error">' + _tSafe('common.load_failed') + ': ' + errMsg(e) + '</div>';
      });
      };
      loadDash();
      _refreshTimer = setInterval(loadDash, 30000);
    } else if (view === 'pipe') {
      title.textContent = _tSafe('app.current_project');
      if (!repo) { pc.innerHTML = _noRepoPlaceholder(); return; }
      // 同名仓跨平台隔离：带上当前仓库的平台前缀（github:/gitcode:），
      // 否则后端按 repo_key_candidates 合并各平台事件，GitHub 仓会看到 GitCode 的流水线。
      var _rkQs = (repo.repoKey && String(repo.repoKey).indexOf(':') > 0)
        ? ('?repo_key=' + encodeURIComponent(repo.repoKey)) : '';
      var _focusStage = window._pipeFocusStage;
      API.get('/pipeline/' + repo.owner + '/' + repo.name + _rkQs).then(d => { if (window._currentView !== 'pipe') return; renderPipeline(d, param, _focusStage); }).catch(e => {
        if (e.name === 'AbortError' && e.silent) return;
        if (window._currentView !== 'pipe') return;
        // 403/404 = 仓库不属于当前用户 / 已解绑 / 已改名：清上下文回大厅，
        // 不再把一行裸 "No permission to access this repository" 留在内容区。
        if (e.status === 403 || e.status === 404) { _bailRepoForbidden(); return; }
        pc.innerHTML = '<div class="error">' + _tSafe('common.load_failed') + ': ' + errMsg(e) + '</div>';
      });
      // Issue #600：流水线卡片轮询——重派成功/新终态到达后自动刷新，无手动刷新依赖
      if (typeof startPipePolling === 'function') startPipePolling();
    } else if (['vod','issue','coding','qa','sre'].includes(view)) {
      title.textContent = _tSafe('app.current_project');
      if (!repo) { pc.innerHTML = _noRepoPlaceholder(); return; }
      var _agentQs = param ? '?issue_number=' + encodeURIComponent(param) : '';
      // Issue #5394：可选 seq 透传后端 → highlight_seq + 目标事件所在页
      if (opts && opts.seq) _agentQs += (_agentQs ? '&' : '?') + 'seq=' + encodeURIComponent(opts.seq);
      API.get('/agents/' + view + '/' + repo.owner + '/' + repo.name + _agentQs).then(d => { if (window._currentView !== view) return; renderAgent(view, d); }).catch(e => {
        if (e.name === 'AbortError' && e.silent) return;
        if (window._currentView !== view) return;
        if (e.status === 403 || e.status === 404) { _bailRepoForbidden(); return; }
        pc.innerHTML = '<div class="error">' + _tSafe('common.load_failed') + ': ' + errMsg(e) + '</div>';
      });
    } else if (view === 'event') {
      // 路由入口清理：非 _jumpToNodeEvent 触发的进入（如全局搜索 / 直接路由）清除残留来源标志，
      // 防止上次任务详情遗留的 _eventFromTask 导致事件页错误显示「返回需求详情」按钮。
      if (!window._eventNavFromTask) {
        window._eventFromTask = null;
      }
      // 消费瞬态标志（仅本次跳转有效，后续任何再进入都需重新标记）
      window._eventNavFromTask = false;
      title.textContent = _tSafe('app.current_project');
      API.get('/events/detail/' + param).then(d => { if (window._currentView !== 'event') return; renderEventDetail(d); }).catch(e => { if (e.name === 'AbortError' && e.silent) return; if (window._currentView !== 'event') return; pc.innerHTML = '<div class="error">' + _tSafe('common.load_failed') + ': ' + errMsg(e) + '</div>'; });
      // 切换回事件详情时恢复活跃对话查询
      if (typeof resumeConvTask === 'function') setTimeout(resumeConvTask, 500);
    } else if (view === 'chat') {
      title.textContent = _tSafe('app.current_project');
      _ensureViewFn('renderChat', function () {
        if (window._currentView !== 'chat') return;   // 等待期间已切走 → 不覆盖新视图
        renderChat(param || null);
      });
      // 切换回 Chat 页面时恢复活跃查询（不中断）
      if (typeof resumeChatTask === 'function') setTimeout(resumeChatTask, 500);
    } else if (view === 'im-channel') {
      title.textContent = _tSafe('app.nav.im_channel');
      _ensureViewFn('renderImChannel', function () { renderImChannel(); });
    } else if (view === 'tasks') {
      title.textContent = _tSafe('app.current_project');
      // Issue #341: #tasks/<issue号> 深链——把 hash 中的编号透传给需求中心，
      // 纯数字 param 由 renderTasks 解析为待打开详情的 issue_number
      if (_inPlaceTasksRoute) window._applyTasksRoute(param);
      else _ensureViewFn('renderTasks', function () { renderTasks(param); });
    } else if (view === 'settings') {
      title.textContent = _tSafe('app.current_project');
      _ensureViewFn('renderSettings', function () { renderSettings(param || 'gitcode'); });
    } else if (view === 'account') {
      title.textContent = _tSafe('app.account.center_title');
      // R13.2: 用户设置页不展示仓库信息——清空顶栏仓库名
      repoTitle.textContent = '';
      // 用户设置：保留侧边栏，与项目设置同在工作台右侧内容区展示
      _ensureViewFn('renderAccount', function () { renderAccount(param || 'profile'); });
    } else if (view === 'permissions') {
      title.textContent = _tSafe('permissions.title');
      repoTitle.textContent = '';
      var _permSb = $('sidebar'); if (_permSb) _permSb.style.display = 'none';
      _ensureViewFn('renderPermissions', function () { renderPermissions(param || 'org'); });
    } else if (view === 'organizations') {
      title.textContent = param
        ? (_tSafe('organizations.workbench.title', null, '空间详情'))
        : (_tSafe('app.nav.organizations', null, '组织管理'));
      repoTitle.textContent = '';
      // 组织管理页面隐藏左侧菜单，全屏展示。
      // 列表页不再作为入口：有 param 直接进详情；__create__ 直接开创建弹窗；
      // 无 param 时回退当前组织。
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
      title.textContent = _tSafe('app.current_project');
      renderSkills();
    } else if (view === 'plugins') {
      // Issue #3169：插件市场（Vue chunk 自管加载；无仓库上下文可浏览，repo scope 由视图内降级提示）
      // Issue #5515：plugins 视图透传 param，供「按插件名深链打开详情抽屉」消费。
      title.textContent = _tSafe('app.current_project');
      _ensureViewFn('renderPlugins', function () {
        if (window._currentView !== 'plugins') return;
        renderPlugins(param);
      });
    } else if (view === 'knowledge') {
      title.textContent = _tSafe('app.current_project');
      if (typeof _knowledgeVueApp === 'undefined' || !_knowledgeVueApp) {
        renderKnowledge();
      }
    } else if (view === 'sandbox') {
      title.textContent = _tSafe('app.current_project');
      renderSandbox();  // B2: Vue chunk — 深链 #sandbox/provider/{id} 由组件自解析
    } else if (view === 'runtimes') {
      title.textContent = _tSafe('app.current_project');
      renderRuntimes();  // batch 11: Vue chunk 自管分页重置与数据加载
    } else if (view === 'observability') {
      title.textContent = _tSafe('app.current_project');
      // param = 分区（overview/devices/inspect），由侧栏子项写入 URL，可深链
      renderObservability(param);
    } else if (view === 'repos') {
      title.textContent = _tSafe('app.current_project');
      goToRepos();
    } else if (view === 'skill') {
      title.textContent = _tSafe('app.current_project');
      const _cr = currentRepo();
      const _qs = _cr && _cr.fullName ? '?repo=' + encodeURIComponent(_cr.fullName) : '';
      API.get('/skills/by-id/' + encodeURIComponent(param) + _qs)
        .then(d => { if (window._currentView !== 'skill') return; renderSkillDetail(d); })
        .catch(e => {
          if (e.name === 'AbortError' && e.silent) return;
          if (window._currentView !== 'skill') return;
          // Issue #4260：400=参数错误（缺少/无效的技能 ID），必须与 404「技能不存在」文案分离。
          if (e.status === 400) {
            pc.innerHTML = '<div class="error">' + (_tSafe('common.invalid_param', null, '缺少或无效的技能 ID')) + '</div>';
            return;
          }
          pc.innerHTML = '<div class="error">' + _tSafe('common.load_failed') + ': ' + errMsg(e) + '</div>';
        });
    } else if (view === 'skill-sub') {
      // 技能包子技能详情（如 "38/huawei-ecs"）
      title.textContent = _tSafe('app.current_project');
      API.get('/skills/package-sub/' + param).then(d => { if (window._currentView !== 'skill-sub') return; renderSkillDetail(d); }).catch(e => { if (e.name === 'AbortError' && e.silent) return; if (window._currentView !== 'skill-sub') return; pc.innerHTML = '<div class="error">' + _tSafe('common.load_failed') + ': ' + errMsg(e) + '</div>'; });
    } else if (view === 'scene-market') {
      title.textContent = _tSafe('app.current_project');
      renderSceneMarket();
    } else if (view === 'scene-detail') {
      title.textContent = _tSafe('app.current_project');
      renderSceneDetail(param);
    } else if (view === 'scene-detail-local') {
      title.textContent = _tSafe('app.current_project');
      renderSceneDetailLocal(param);
    } else if (view === 'autopilot') {
      title.textContent = _tSafe('app.current_project');
      renderAutopilot();
    } else if (view === 'autopilot-detail') {
      title.textContent = _tSafe('app.current_project');
      renderAutopilotDetail(param);
    }

    // 团队组织上下文：面包屑前段只保留「组织项目 / 关联仓库」，不再显示“当前项目”。
    // 组织管理、组织流水线、设置/账号等自身有独立标题的页面除外。
    if (repo && _isTeamOrgContext() &&
        ['organizations', 'org-pipeline', 'repos', 'account', 'settings'].indexOf(view) < 0) {
      title.textContent = '';
    }
  }

  // 浏览器回退/前进：按 history 状态回放视图（回放时不重复入栈）
  window.addEventListener('popstate', (e) => {
    const s = e.state;
    _replaying = true;
    try {
      // 跨仓跳转返回：history 里带了来源仓库，先恢复仓库上下文再回放视图。
      if (s && s.repo && s.repo.fullName) {
        const cur = currentRepo();
        if (!cur || cur.fullName !== s.repo.fullName) {
          _applyRepoState(s.repo, { keepOrgContext: true });
        }
      }
      if (s && s.view === 'repos') goToRepos();          // 全屏仓库选择页
      else if (s && s.view) {
        // Issue #5394 事件 seq 回放；事件条目携带需求上下文时一并回放（#event/<seq>?issue=N）
        if (s.issue) nav(s.view, s.param, { seq: s.seq, issue: s.issue });
        else nav(s.view, s.param, { seq: s.seq });
      } else {
        // No state — try hash-based navigation
        const hash = window.location.hash;
        if (hash && hash.length > 1) {
          const parts = hash.split('?')[0].substring(1).split('/');
          const view = parts[0];
          const noRepoViews = NO_REPO_VIEWS;
          if (noRepoViews.includes(view) || currentRepo()) {
            const hashSeq2 = parts[2] ? decodeURIComponent(parts[2]) : undefined;
            const hashIssue2 = _parseHashIssue(hash);
            nav(view, parts[1] ? decodeURIComponent(parts[1]) : undefined,
              hashSeq2 || hashIssue2 ? { seq: hashSeq2, issue: hashIssue2 } : undefined);
          } else if (currentRepo()) {
            nav(_defaultView());
          } else {
            goToRepos();
          }
        } else if (currentRepo()) {
          nav(_defaultView());
        } else {
          goToRepos();                                  // 无仓库则回到仓库选择
        }
      }
    } finally {
      _replaying = false;
    }
  });

  function oauthLogin(provider) {
    // 登录场景：全页重定向（业界标准，兼容性最强）
    // 弹窗模式仅用于已登录态的绑定场景（见 account.js _accountDoOauthBind）
    // B+（Issue #535）：配置状态已知且未配置 → 不发请求直接给出原因+文档入口；
    // 状态未知（providers 未返回/检测失败）→ 走下方 API 的 A 兜底路径
    if (_oauthConfiguredMap && _oauthConfiguredMap[provider] === false) {
      var _nm0 = platformLabelOf(provider);
      var _lt0 = _tSafe('app.login.oauth_view_config_help', null, '查看配置帮助');
      showToast(
        _tSafe('app.login.oauth_not_configured', {name: _nm0}, _nm0 + ' OAuth 未配置，' + _nm0 + ' 登录暂不可用'),
        _tSafe('app.login.oauth_not_configured_hint', {name: _nm0}, '请使用用户名+密码注册登录'),
        6000,
        {text: _lt0, url: _oauthDocUrl(provider)}
      );
      return;
    }
    // Issue #4962 联调发现：登录页点 OAuth 时若浏览器里还留着有效 token，后端会把它当
    // 「绑定」流程（回 ?bind_success= 而不进工作台）。这里显式声明登录意图。
    API.get('/auth/login/' + provider + '?lang=' + _langSafe() + '&mode=login').then(function(d) {
      if (d.redirect_url) window.location.href = d.redirect_url;
    }).catch(function(e) {
      // R7.5 + P0：区分「未配置」与其他失败（网络/限流/5xx），避免误导用户去查配置
      // - 400 且 detail 含「未配置」→ 未配置文案 + 配置帮助深链
      // - 其余（网络瞬断 / 429 限流 / 5xx）→ 通用失败提示，不走配置文案
      var _isNotConfigured = e && e.status === 400 &&
        /未配置|not configured/i.test(String(e.message || (e.detail && e.detail.message) || ''));
      if (!_isNotConfigured) {
        showToast(_tSafe('app.login.oauth_request_failed', null, errMsg(e) || '请求失败，请稍后重试'), '', 4000);
        return;
      }
      // R7.5: 未配 OAuth App 时提示用户用用户名+密码注册；附帮助文档链接（OAuth App 配置指南）
      var _nm = platformLabelOf(provider);
      var _doc = {
        gitcode: '/static/help.html#/developer/01-gitcode-integration',
        github: '/static/help.html#/developer/02-github-integration'
      }[provider] || '/static/help.html';
      var _linkText = _tSafe('app.login.oauth_view_config_help', null, '查看配置帮助');
      showToast(
        _tSafe('app.login.oauth_not_configured', {name: _nm}, _nm + ' OAuth 未配置，' + _nm + ' 登录暂不可用'),
        _tSafe('app.login.oauth_not_configured_hint', {name: _nm}, '请使用用户名+密码注册登录'),
        6000,
        {text: _linkText, url: _doc}
      );
    });
  }

  // B+（Issue #535）：provider 配置状态表——renderOAuthButtons 从 /auth/providers 填充；
  // 未加载（状态未知）时不置灰、不拦截，点击走 API 的 A 兜底路径
  var _oauthConfiguredMap = null;

  // FOUC 修复（#535）：服务端在 HTML head 注入 window.__OAUTH_CONFIGURED__（与注册页
  // __EMAIL_CONFIGURED__ 同模式）。app.js 为 defer——DOM 已就绪，此同步块在首帧渲染
  // 前执行：预渲染按钮直接带上正确的 aria-disabled + 常显说明行，不出现
  // 「先常亮 123ms、providers 返回后再置灰」的闪动。已配置场景注入值即为 true，
  // 按钮保持常亮，无中间态，行为与之前完全一致。
  // 注意：_oauthConfiguredMap 仍初始为 null——服务端未注入（如本地 file:// 打开、
  // 或未来新增入口页）时维持 A 兜底，不会误判。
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
    } catch (e) { /* 注入缺失/格式异常 → 维持预渲染常亮 + A 兜底 */ }
  })();

  function _oauthDocUrl(provider) {
    return {
      gitcode: '/static/help.html#/developer/01-gitcode-integration',
      github: '/static/help.html#/developer/02-github-integration'
    }[provider] || '/static/help.html';
  }

  // OAuth provider 图标 SVG（UX-2 修复：内置已知平台图标，未知平台用首字母降级）
  var _OAUTH_ICONS = {
    gitcode: '<svg width="16" height="16" viewBox="0 0 1024 1024" fill="currentColor"><path d="M472.746667 896.853333c-72.533333-8.106667-151.466667-39.253333-200.106667-78.08-27.306667-21.76-72.533333-71.253333-89.6-97.706666-51.626667-80.213333-72.533333-179.626667-57.173333-269.653334 15.36-86.613333 50.773333-154.453333 113.92-216.32 109.653333-107.52 285.44-141.653333 425.813333-82.346666 46.08 19.626667 90.453333 46.933333 108.8 66.986666 35.84 39.68 22.613333 104.106667-25.173333 128-20.48 9.813333-58.453333 10.24-72.96 0.853334-14.933333-9.386667-28.16-35.84-32-62.293334-1.706667-12.8-3.84-23.04-4.266667-23.04-0.853333 0-11.946667 5.973333-23.893333 13.226667-40.106667 23.466667-51.626667 26.88-113.066667 30.72-32.426667 1.706667-67.84 4.693333-78.933333 6.4-20.053333 2.56-44.373333-0.853333-83.2-13.226667l-20.48-6.4 0.853333 42.24c0.426667 40.96 0 43.093333-17.493333 79.36-22.613333 46.933333-30.72 75.52-34.56 117.333334-8.106667 100.693333 46.506667 175.36 150.613333 205.226666 67.413333 19.2 179.2 15.36 239.36-8.533333 58.026667-23.04 108.8-76.8 108.8-114.773333 0-15.786667-20.053333-35.84-41.813333-40.96-8.96-2.56-43.946667-5.546667-77.226667-6.826667-69.973333-2.986667-119.04-9.386667-132.266667-18.346667-13.653333-8.533333-20.48-33.28-14.506666-51.2 5.973333-19.2 15.786667-27.306667 43.946666-37.973333 19.2-7.253333 33.28-8.533333 88.746667-8.533333 118.613333 0 174.08 14.933333 217.6 58.453333 49.92 50.346667 55.466667 127.146667 13.226667 194.986667-62.293333 99.84-135.68 156.586667-235.52 182.613333-33.706667 8.96-122.453333 14.933333-158.72 10.666667z"/></svg>',
    github: '<svg width="16" height="16" viewBox="0 0 1024 1024" fill="currentColor"><path d="M512 42.666667A464.64 464.64 0 0 0 42.666667 502.186667 460.373333 460.373333 0 0 0 363.52 938.666667c23.466667 4.266667 32-9.813333 32-22.186667v-78.08c-130.56 27.733333-158.293333-61.44-158.293333-61.44a122.026667 122.026667 0 0 0-52.053334-67.413333c-42.666667-28.16 3.413333-27.733333 3.413334-27.733334a98.56 98.56 0 0 1 71.68 47.36 101.12 101.12 0 0 0 136.533333 37.973334 99.413333 99.413333 0 0 1 29.866667-61.44c-104.106667-11.52-213.333333-50.773333-213.333334-226.986667a177.066667 177.066667 0 0 1 47.36-124.16 161.28 161.28 0 0 1 4.693334-121.173333s39.68-12.373333 128 46.933333a455.68 455.68 0 0 1 234.666666 0c89.6-59.306667 128-46.933333 128-46.933333a161.28 161.28 0 0 1 4.693334 121.173333A177.066667 177.066667 0 0 1 810.666667 477.866667c0 176.64-110.08 215.466667-213.333334 226.986666a106.666667 106.666667 0 0 1 32 85.333334v125.866666c0 14.933333 8.533333 26.88 32 22.186667A460.8 460.8 0 0 0 981.333333 502.186667 464.64 464.64 0 0 0 512 42.666667"/></svg>'
  };

  function _oauthIcon(provider, name) {
    // 已知平台用内置 SVG，未知平台用首字母降级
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
      // R7.5: 所有平台始终显示（不过滤 configured）
      if (providers.length === 0) {
        if (section) section.style.display = '';  // 确保可见
        return;
      }
      // B+（Issue #535）：记录配置状态表——oauthLogin 前置判断用（状态未知=null 不拦截）
      _oauthConfiguredMap = {};
      providers.forEach(function(p) {
        _oauthConfiguredMap[p.provider] = !!p.configured;
      });
      // FOUC 修复闭环：head 注入的 oauth-<provider>-not-configured 类是首帧快照，
      // providers 返回的运行时状态才是权威——不一致时按平台粒度纠正类名（例：注入时
      // gitcode 未配置、加载间隙管理员已配好 → 移除该类，按钮恢复常亮；反之亦然），
      // 避免「视觉置灰但实际可登录」/「视觉常亮但点击被拦」的错位。按平台而非
      // all-or-nothing：单平台配置时另一平台的状态变化互不干扰。
      var _de = document.documentElement;
      providers.forEach(function(p) {
        var _cls = 'oauth-' + p.provider + '-not-configured';
        if (p.configured) _de.classList.remove(_cls);
        else _de.classList.add(_cls);
      });
      // oauth-configured 类仍由整体状态决定（hint 显隐的语义锚点：全配置=隐藏）
      _de.classList.toggle('oauth-configured', providers.every(function(p) { return !!p.configured; }));
      // Vue 登录页（D109 转发后登录卡片由 src/views/LoginView.vue 接管）：目录状态与
      // FOUC 类名仍由本函数计算（oauthLogin 的前置判断、CSS 置灰都读它们），但按钮与
      // 未配置提示的 DOM 归 Vue——这里只广播状态，不再写 innerHTML、也不再命中预置按钮。
      // 保留下方旧路径 = chunk 加载失败时的降级（无 #loginVueHost 即走老逻辑）。
      if (document.getElementById('loginVueHost')) {
        try {
          window.dispatchEvent(new CustomEvent('grape:oauth-providers', { detail: { providers: providers } }));
        } catch (e) { /* 旧浏览器无 CustomEvent：Vue 侧仍可用注入快照渲染 */ }
        return;
      }
      // 预渲染按钮已在 HTML 中，只在平台列表不一致时才重新渲染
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
          // 品牌色前端覆盖——后端返回的原始色值不适配 Apple 设计风格
          // 品牌色 = platform-icons 目录值；后端给的原始色值不适配 Apple 风格仅作兜底
          var _brandColor = (typeof window.platformColor === 'function' && window.platformColor(p.provider))
            || p.brand_color || '';
          var brandVar = _brandColor ? ' style="--brand:' + _brandColor + '"' : '';
          var ariaVar = p.configured ? '' : ' aria-disabled="true"';
          return '<button class="oauth-btn" onclick="app.oauthLogin(\'' + p.provider + '\')"' + ariaVar + brandVar + '>'
            + icon + '<span data-i18n="' + i18nKey + '">' + p.name + '</span></button>';
        }).join('');
        if (typeof I18N !== 'undefined' && I18N.apply) I18N.apply();
      } else {
        // 预渲染按钮：按 configured 同步 aria-disabled（不用真 disabled，保留点击可解释）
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
    }).catch(function() { /* 预渲染按钮保留，不隐藏（状态未知=A 兜底） */ });
  }

  // B+（Issue #535）：未配置平台的常显说明。FOUC 修复后说明行 DOM 预置在
  // index.html（display:none），CSS 按注入 html 类首帧显示——此函数只负责按
  // 运行时权威状态更新内容（平台名单/深链）与显隐（全部已配置时隐藏）。
  // 文本走 data-i18n + data-i18n-vars：I18N 包加载完成 / setLang 时
  // applyI18nToDOM 自动刷新（语言切换/慢网络包晚到均不残留）。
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
    var linkText = _tSafe('app.login.oauth_view_config_help', null, '查看配置帮助');
    var hint = _tSafe('app.login.oauth_needs_config', {name: names},
      names + ' 登录需要管理员先配置 OAuth 后才能使用');
    // 更新预置 DOM：文案 span（保 data-i18n 结构）+ 深链 href（按第一个未配置平台）
    var span = el.querySelector('span[data-i18n="app.login.oauth_needs_config"], span[data-i18n="app.login.oauth_needs_config_generic"]');
    if (span) {
      // 预置是 generic key（不点名）；拿到真实名单后切到带 {name} 的 key 并设 vars，
      // 后续语言切换时 applyI18nToDOM 会用新 key + vars 渲染精确文案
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

  // 内测申请「平台」下拉：选项 = 运行时登录渠道目录（服务端注入的 __OAUTH_PROVIDERS__，
  // 与登录页按钮同源），不再写死 gitcode/github——渠道增删（gitee/华为/将来其它）自动跟随。
  function _betaPlatformOptionsHtml() {
    // 目录缺失 = 空壳（与引导页 T4 同口径：不写死 gitcode/github 兜底），
    // 由 openBetaApply 里的 /auth/providers 对账回填。
    var list = (Array.isArray(window.__OAUTH_PROVIDERS__) && window.__OAUTH_PROVIDERS__.length)
      ? window.__OAUTH_PROVIDERS__
      : [];
    // Issue #5297：只列已配置渠道（configured=false 的渠道未接登录，选了也无法提交）。
    return list.filter(function(p) { return p && p.provider && p.configured !== false; }).map(function(p) {
      return '<option value="' + _esc(p.provider) + '">' + _esc(p.name || p.provider) + '</option>';
    }).join('');
  }

  // 内测申请表单
function openBetaApply() {
    var isZh = _langSafe() === 'zh';
    var overlay = document.createElement('div');
    overlay.id = 'betaApplyModal';
    overlay.style.cssText = 'position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.25);backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);display:flex;align-items:center;justify-content:center;overflow-y:auto;padding:20px';
    var z = isZh;
    overlay.innerHTML = `
      <div style="background:var(--c,#fff);border-radius:16px;padding:32px;width:480px;max-width:90vw;box-shadow:0 12px 48px rgba(0,0,0,0.15);max-height:90vh;overflow-y:auto">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:20px">
          <h2 style="font-size:20px;font-weight:600">${_tSafe('app.login.beta_form_title')}</h2>
          <span onclick="app.closeBetaApply()" style="cursor:pointer;font-size:20px;color:var(--t3,#86868b);line-height:1">×</span>
        </div>
        <div style="font-size:13px;font-weight:600;color:var(--t2,#5b667b);margin-bottom:10px;padding-bottom:6px;border-bottom:1px solid var(--b,#f0f1f5)">${_tSafe('app.login.beta_form_basic_info')}</div>
        <div style="display:flex;flex-direction:column;gap:12px">
          <div>
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_platform')}</label>
            <select id="betaPlatform" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
              ${_betaPlatformOptionsHtml()}
            </select>
          </div>
          <div>
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_username')}</label>
            <div style="display:flex;gap:8px;align-items:stretch">
              <input id="betaAccountName" type="text" placeholder="${_tSafe('app.login.beta_form_username_placeholder')}" style="flex:1;min-width:0;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
              <button id="betaVerifyBtn" type="button" onclick="app.baVerifyAccount()" style="flex-shrink:0;white-space:nowrap;padding:0 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;background:var(--bg2,#f5f6f8);color:var(--a,#3168e0);font-size:12px;font-weight:600;cursor:pointer">${_tSafe('app.login.beta_verify_short', null, '自动回填')}</button>
            </div>
            <div id="betaAccountHint" style="font-size:11px;margin-top:4px"></div>
          </div>
          <div>
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_email')}</label>
            <input id="betaEmail" type="email" placeholder="user@example.com" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
          </div>
          <div id="betaCodeWrap" style="display:none">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_email_code')}</label>
            <div style="display:flex;gap:8px">
              <input id="betaCode" type="text" inputmode="numeric" maxlength="6" autocomplete="one-time-code" placeholder="${_tSafe('app.login.beta_form_email_code_placeholder')}" style="flex:1;min-width:0;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
              <button id="betaSendCodeBtn" type="button" onclick="app.sendBetaApplyCode()" style="flex-shrink:0;white-space:nowrap;padding:0 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;background:var(--c,#fff);color:#3168e0;font-size:12px;font-weight:600;cursor:pointer">${_tSafe('app.login.beta_form_send_code')}</button>
            </div>
            <div id="betaCodeMsg" style="display:none;font-size:11px;color:var(--r,#dc2828);margin-top:4px"></div>
            <div style="font-size:11px;color:var(--t3,#86868b);margin-top:4px">${_tSafe('app.login.beta_form_email_code_hint')}</div>
          </div>
          <div id="betaCodeSkipped" style="display:none;font-size:11px;color:var(--t3,#86868b)">${_tSafe('app.login.beta_form_email_code_skipped')}</div>
          <div>
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_phone')} <span style="font-size:10px;color:var(--t3,#a0a0a0)">(${_tSafe('app.login.beta_form_optional_lower')})</span></label>
            <input id="betaPhone" type="text" placeholder="${_tSafe('app.login.beta_form_optional')}" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
          </div>
        </div>
        <div style="font-size:13px;font-weight:600;color:var(--t2,#5b667b);margin:16px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--b,#f0f1f5)">${_tSafe('app.login.beta_form_identity')}</div>
        <div>
          <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:8px">${_tSafe('app.login.beta_form_identity_question')}</label>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
            <div class="ba-id-card" onclick="app.baSelectIdentity('student')" data-id="student" style="display:flex;align-items:center;gap:8px;padding:10px;border:2px solid var(--b,#e3e6ee);border-radius:10px;cursor:pointer;transition:all .15s"><span style="font-size:18px">🎓</span><div><div style="font-size:12px;font-weight:600;color:var(--t,#1d1d1f)">${_tSafe('app.login.beta_form_student')}</div><div style="font-size:10px;color:var(--t3,#86868b)">${_tSafe('app.login.beta_form_student_desc')}</div></div></div>
            <div class="ba-id-card" onclick="app.baSelectIdentity('enterprise')" data-id="enterprise" style="display:flex;align-items:center;gap:8px;padding:10px;border:2px solid var(--b,#e3e6ee);border-radius:10px;cursor:pointer;transition:all .15s"><span style="font-size:18px">🏢</span><div><div style="font-size:12px;font-weight:600;color:var(--t,#1d1d1f)">${_tSafe('app.login.beta_form_enterprise')}</div><div style="font-size:10px;color:var(--t3,#86868b)">${_tSafe('app.login.beta_form_enterprise_desc')}</div></div></div>
            <div class="ba-id-card" onclick="app.baSelectIdentity('opc')" data-id="opc" style="display:flex;align-items:center;gap:8px;padding:10px;border:2px solid var(--b,#e3e6ee);border-radius:10px;cursor:pointer;transition:all .15s"><span style="font-size:18px">💼</span><div><div style="font-size:12px;font-weight:600;color:var(--t,#1d1d1f)">OPC</div><div style="font-size:10px;color:var(--t3,#86868b)">${_tSafe('app.login.beta_form_opc_desc')}</div></div></div>
            <div class="ba-id-card" onclick="app.baSelectIdentity('other')" data-id="other" style="display:flex;align-items:center;gap:8px;padding:10px;border:2px solid var(--b,#e3e6ee);border-radius:10px;cursor:pointer;transition:all .15s"><span style="font-size:18px">📋</span><div><div style="font-size:12px;font-weight:600;color:var(--t,#1d1d1f)">${_tSafe('app.login.beta_form_other')}</div><div style="font-size:10px;color:var(--t3,#86868b)">${_tSafe('app.login.beta_form_other_identity_desc')}</div></div></div>
          </div>
        </div>
        <div id="baBranchStudent" style="overflow:hidden;max-height:0;opacity:0;transition:all .3s">
          <div style="margin-top:12px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_education')}</label>
            <div id="baEdu" style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${_tSafe('app.login.beta_form_edu_undergraduate')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_edu_undergraduate')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${_tSafe('app.login.beta_form_edu_master')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_edu_master')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${_tSafe('app.login.beta_form_edu_phd')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_edu_phd')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${_tSafe('app.login.beta_form_edu_teacher')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_edu_teacher')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baEdu" value="${_tSafe('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${_tSafe('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_major')}</label>
            <div style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baMajor" value="${_tSafe('app.login.beta_form_major_cs')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_major_cs')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${_tSafe('app.login.beta_form_major_ai')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_major_ai')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${_tSafe('app.login.beta_form_major_data_science')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_major_data_science')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${_tSafe('app.login.beta_form_major_ee')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_major_ee_short')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${_tSafe('app.login.beta_form_major_other_stem')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_major_other_stem')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${_tSafe('app.login.beta_form_major_business')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_major_business')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="radio" name="baMajor" value="${_tSafe('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${_tSafe('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
        </div>
        <div id="baBranchEnterprise" style="overflow:hidden;max-height:0;opacity:0;transition:all .3s">
          <div style="margin-top:12px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_company_size')}</label>
            <div id="baSize" style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="1-10人" onchange="app.baToggleOther(this)"> 1-10人</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="11-50人" onchange="app.baToggleOther(this)"> 11-50人</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="51-200人" onchange="app.baToggleOther(this)"> 51-200人</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="201-1000人" onchange="app.baToggleOther(this)"> 201-1000人</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baSize" value="1000人以上" onchange="app.baToggleOther(this)"> 1000人+</label>
            </div>
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_role')}</label>
            <div id="baRole" style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${_tSafe('app.login.beta_form_role_developer')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_role_developer')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${_tSafe('app.login.beta_form_role_tech_lead')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_role_tech_lead')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${_tSafe('app.login.beta_form_role_pm')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_role_pm')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${_tSafe('app.login.beta_form_role_project_manager')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_role_project_manager')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${_tSafe('app.login.beta_form_role_manager')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_role_manager')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baRole" value="${_tSafe('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${_tSafe('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_use_cases_multi')}</label>
            <div style="display:flex;flex-wrap:wrap;gap:6px">
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${_tSafe('app.login.beta_form_case_software_dev')}"> ${_tSafe('app.login.beta_form_case_software_dev')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${_tSafe('app.login.beta_form_case_ai_agent')}"> ${_tSafe('app.login.beta_form_case_ai_agent')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${_tSafe('app.login.beta_form_case_automation_office')}"> ${_tSafe('app.login.beta_form_case_automation_office')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${_tSafe('app.login.beta_form_case_internal_tools')}"> ${_tSafe('app.login.beta_form_case_internal_tools')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${_tSafe('app.login.beta_form_case_data_analysis')}"> ${_tSafe('app.login.beta_form_case_data_analysis')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${_tSafe('app.login.beta_form_case_devops')}"> ${_tSafe('app.login.beta_form_case_devops')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baEntCase" value="${_tSafe('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${_tSafe('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
        </div>
        <div id="baBranchOpc" style="overflow:hidden;max-height:0;opacity:0;transition:all .3s">
          <div style="margin-top:12px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_occupation')}</label>
            <div id="baOcc" style="display:flex;flex-direction:column;gap:6px">
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${_tSafe('app.login.beta_form_occ_software_it')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_occ_software_it')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="AI/Agent" onchange="app.baToggleOther(this)"> AI/Agent</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${_tSafe('app.login.beta_form_occ_ecommerce')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_occ_ecommerce')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${_tSafe('app.login.beta_form_occ_content_creation')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_occ_content')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="SaaS" onchange="app.baToggleOther(this)"> SaaS</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${_tSafe('app.login.beta_form_occ_consulting')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_occ_consulting')}</label>
              <label style="display:flex;align-items:center;gap:6px;padding:8px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px"><input style="align-self:center" type="radio" name="baOcc" value="${_tSafe('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${_tSafe('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_solve_cases_multi')}</label>
            <div style="display:flex;flex-wrap:wrap;gap:6px">
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${_tSafe('app.login.beta_form_case_product_dev')}"> ${_tSafe('app.login.beta_form_case_product_dev')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${_tSafe('app.login.beta_form_case_coding')}"> ${_tSafe('app.login.beta_form_case_coding')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${_tSafe('app.login.beta_form_case_agent_dev')}"> ${_tSafe('app.login.beta_form_case_agent_dev')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${_tSafe('app.login.beta_form_case_automation')}"> ${_tSafe('app.login.beta_form_case_automation')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${_tSafe('app.login.beta_form_case_content_prod')}"> ${_tSafe('app.login.beta_form_case_content_prod')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${_tSafe('app.login.beta_form_case_data')}"> ${_tSafe('app.login.beta_form_case_data')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${_tSafe('app.login.beta_form_case_operations')}"> ${_tSafe('app.login.beta_form_case_operations')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOpcCase" value="${_tSafe('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${_tSafe('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
        </div>
        <div id="baBranchOther" style="overflow:hidden;max-height:0;opacity:0;transition:all .3s">
          <div style="margin-top:12px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_desc')}</label>
            <input id="baOtherDesc" type="text" placeholder="${_tSafe('app.login.beta_form_desc_placeholder')}" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none">
          </div>
          <div style="margin-top:10px">
            <label style="display:block;font-size:12px;color:var(--t2,#5b667b);margin-bottom:4px">${_tSafe('app.login.beta_form_use_cases_multi')}</label>
            <div style="display:flex;flex-wrap:wrap;gap:6px">
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${_tSafe('app.login.beta_form_case_learning')}"> ${_tSafe('app.login.beta_form_case_learning')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${_tSafe('app.login.beta_form_case_work')}"> ${_tSafe('app.login.beta_form_case_work')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${_tSafe('app.login.beta_form_case_programming')}"> ${_tSafe('app.login.beta_form_case_programming')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${_tSafe('app.login.beta_form_case_startup')}"> ${_tSafe('app.login.beta_form_case_startup')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${_tSafe('app.login.beta_form_occ_content')}"> ${_tSafe('app.login.beta_form_occ_content')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${_tSafe('app.login.beta_form_case_data_short')}"> ${_tSafe('app.login.beta_form_case_data_short')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${_tSafe('app.login.beta_form_case_automation')}"> ${_tSafe('app.login.beta_form_case_automation')}</label>
              <label style="display:flex;align-items:center;gap:4px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap"><input style="align-self:center" type="checkbox" class="baOtherCase" value="${_tSafe('app.login.beta_form_other')}" onchange="app.baToggleOther(this)"> ${_tSafe('app.login.beta_form_other')} <input type="text" class="ba-other-text" placeholder="${_tSafe('app.login.beta_form_input_placeholder')}" style="display:none;width:160px;padding:6px 10px;border:1px solid var(--b,#e3e6ee);border-radius:6px;font-size:12px;outline:none;margin-left:4px"></label>
            </div>
          </div>
        </div>
        <div style="font-size:13px;font-weight:600;color:var(--t2,#5b667b);margin:16px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--b,#f0f1f5)">${_tSafe('app.login.beta_form_reason')} <span style="color:var(--r,#dc2828)">*</span></div>
        <textarea id="betaReason" rows="2" placeholder="${_tSafe('app.login.beta_form_reason_placeholder')}" style="width:100%;padding:10px 12px;border:1px solid var(--b,#e3e6ee);border-radius:8px;font-size:13px;background:var(--c,#fff);color:var(--t1,#1d1d1f);outline:none;resize:vertical;font-family:inherit"></textarea>
        <button id="betaSubmitBtn" onclick="app.submitBetaApply()" style="width:100%;padding:12px;border:none;border-radius:10px;background:linear-gradient(135deg,#3168e0,#4f46e5);color:#fff;font-size:14px;font-weight:600;cursor:pointer;margin-top:8px">${_tSafe('app.login.beta_form_submit')}</button>
      </div>`;
    document.body.appendChild(overlay);
    
    _baConsumeVerifyParams();
    _baRestoreVerifyInModal();
    _baHookVerifyMessage();
    // 注入缺失（非常规入口）时用接口对账一次，回填仍在打开状态的弹窗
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
      }).catch(function() { /* 保留兜底两项 */ });
    }
    // Issue #205: 移除遮罩点击关闭逻辑，仅通过 × 按钮关闭；表单数据 sessionStorage 持久化
    _baRestoreForm();
    // Issue #5297：打开即对已恢复/预填的账号做一次存在性探测
    _baAccountCheckStatus = '';
    _baRenderAccountHint();
    _baScheduleAccountCheck();
    // Issue #4481：系统邮件配置状态决定是否要求申请邮箱验证码（后端仍二次把关）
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
  // Issue #4481：null=未知（不阻塞提交，交给后端判定）、true=已配置、false=未配置
  var _baEmailConfigured = null;
  var _baCodeCooldown = null;
  // Issue #5297：账号存在性探测状态（'' 未探测 / checking / found / not_found / unknown）。
  // 仅 not_found 禁用「申请」；unknown（超时/429/无匿名端点，如华为）fail-open 不禁用。
  var _baAccountCheckStatus = '';
  var _baAccountCheckTimer = null;
  var _baAccountCheckWatchdog = null;
  var _baAccountCheckSeq = 0;
  // 提交进行中标志：探测在提交返回前落地时不得把按钮重新启用（重复提交竞态）。
  var _baSubmitting = false;

  // 关闭弹窗时清掉探测防抖/超时与在途序号，避免关闭后回调再改状态。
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
        hint.textContent = _tSafe('app.login.beta_account_not_found',
          { platform: _baPlatformName(platEl ? platEl.value : '') });
      } else if (st === 'checking') {
        hint.style.color = 'var(--t3,#86868b)';
        hint.textContent = _tSafe('app.login.beta_account_checking');
      } else if (st === 'unknown') {
        hint.style.color = 'var(--t3,#86868b)';
        hint.textContent = _tSafe('app.login.beta_account_check_unknown');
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

  // Issue #5297 探测契约常量：与 BetaApply.vue 的 ACCOUNT_CHECK_* 同名同值（契约测试锁死）。
  var _BA_ACCOUNT_CHECK_DEBOUNCE_MS = 600;
  // 五源注释（pending-values 登记：docs/issue-5297/pending-values.md）：
  //   1. 取值来源：Issue #5297 beta-apply 账户探测超时，与 BetaApply.vue ACCOUNT_CHECK_TIMEOUT_MS 同值
  //   2. 上游约束：/settings/beta-apply/check-account 端点 p99 < 3s（观测口径）
  //   3. 影响面：账户探测超时后按 unknown fail-open，不阻断申请
  //   4. 回退路径：无 env 覆盖——改值须发版
  //   5. 定案证据：<undecided: 需要各部署环境 check-account p99/p999 实测来收敛>
  var _BA_ACCOUNT_CHECK_TIMEOUT_MS = (window.__GRAPE_CONFIG__ || {}).BA_ACCOUNT_CHECK_TIMEOUT_MS || null;  // null=无超时 // <undecided: pending-values>
  var _BA_ACCOUNT_CHECK_PATH = '/settings/beta-apply/check-account';

  // 探测失败/网络异常一律按 unknown 处理（fail-open），不阻断申请。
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
      // 网络挂起兜底：5s 未返回按 unknown 放行，避免 checking 永久禁用按钮。
      // 看门狗绑定到本次请求闭包（QA CS7-10）：陈旧响应/陈旧看门狗只能清自己的，
      // 否则「新请求已起、旧请求才返回」会把新请求的看门狗清掉 → 新请求挂起时
      // 状态永远停在 checking、提交按钮持续禁用。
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
    // 状态未取到前按「可能已配置」展示验证码输入（只是可见性，不阻塞提交）——
    // 若默认隐藏而目录请求失败，用户就再也拿不到发码入口。
    _baShowCodeWrap(true);
    API.get('/auth/providers').then(function(d) {
      if (!d || typeof d.email_configured !== 'boolean') return;
      _baEmailConfigured = d.email_configured;
      _baShowCodeWrap(d.email_configured);
    }).catch(function() { /* 取不到状态：不要求验证码，后端会按实际配置判定 */ });
  }

  function _baStartCodeCooldown(btn) {
    var left = 60;
    if (_baCodeCooldown) clearInterval(_baCodeCooldown);
    btn.disabled = true;
    btn.textContent = _tSafe('app.login.beta_form_resend_code').replace('{n}', left);
    _baCodeCooldown = setInterval(function() {
      left--;
      if (left <= 0) {
        clearInterval(_baCodeCooldown);
        _baCodeCooldown = null;
        btn.disabled = false;
        btn.textContent = _tSafe('app.login.beta_form_send_code');
        return;
      }
      btn.textContent = _tSafe('app.login.beta_form_resend_code').replace('{n}', left);
    }, 1000);
  }

  // 申请邮箱发码：未配置系统邮件时收起验证码要求并提示可直接提交
  function _baShowCodeMsg(msg) {
    var el = document.getElementById('betaCodeMsg');
    if (!el) return;
    el.textContent = msg || '';
    el.style.display = msg ? '' : 'none';
  }

  // #4481 补修：此前只弹底部 toast，点下去到响应回来（SMTP ~1s）之间界面毫无变化，
  // 用户无法判断是否发出去。现在点下即进「发送中…」，校验错误与发送失败都贴在按钮下方。
  function sendBetaApplyCode() {
    var emailEl = document.getElementById('betaEmail');
    var btn = document.getElementById('betaSendCodeBtn');
    var email = emailEl ? emailEl.value.trim() : '';
    var idleLabel = btn ? _tSafe('app.login.beta_form_send_code') : '';
    _baShowCodeMsg('');
    if (!email) {
      _baShowCodeMsg(_tSafe('app.login.beta_email_required'));
      showToast(_tSafe('app.login.beta_email_required'));
      if (emailEl) emailEl.focus();
      return;
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      _baShowCodeMsg(_tSafe('app.login.beta_email_invalid'));
      showToast(_tSafe('app.login.beta_email_invalid'));
      if (emailEl) emailEl.focus();
      return;
    }
    if (btn) {
      btn.disabled = true;
      btn.textContent = _tSafe('app.login.beta_form_sending', null, '发送中…');
    }
    API.post('/settings/beta-apply/send-code', { email: email }).then(function(d) {
      if (d && d.email_configured === false) {
        _baEmailConfigured = false;
        _baShowCodeWrap(false);
        if (btn) { btn.disabled = false; btn.textContent = idleLabel; }
        showToast(d.message || _tSafe('app.login.beta_form_email_code_skipped'));
        return;
      }
      _baEmailConfigured = true;
      _baShowCodeWrap(true);
      if (btn) _baStartCodeCooldown(btn);
      showToast((d && d.message) || _tSafe('app.login.beta_form_code_sent'));
    }).catch(function(e) {
      var msg = _tSafe('app.login.beta_form_send_code_failed') + (errMsg(e) || e);
      if (btn) { btn.disabled = false; btn.textContent = idleLabel; }
      _baShowCodeMsg(msg);
      showToast(msg);
    });
  }

  function _baCollectFormData() {
    var modal = document.getElementById('betaApplyModal');
    if (!modal) return null;
    var data = {};
    // 一次性验证码不进 sessionStorage：它 10 分钟有效且可换取验证通过，
    // 持久化只扩大取用面，恢复表单本来也不需要重放它。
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
  // Issue #6300 A 档：登录页申请内测弹窗的「自动回填」——当前页跳转 OAuth（mode=verify），
// 授权后回调 302 回站内（_build_redirect_url 指到 /static-vue/beta-apply，SPA 根承载）；
// 回页参数存 sessionStorage，openBetaApply 打开弹窗时消费并锁定输入。
var _baVerifyToken = '';

var _baVerifyMsgHooked = false;
function _baHookVerifyMessage() {
  // 只挂一次：监听 oauth-popup-callback.html 中继页的 postMessage（action=verify），
  // 弹窗授权完成后凭据直达当前弹窗，登录页不跳转、不卸载。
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
  if (!type) { showToast(_tSafe('app.login.beta_verify_need_platform', null, '请先选择平台')); return; }
  _baHookVerifyMessage();
  try { sessionStorage.setItem('ba_verify_pending', type); } catch (e) {}
  // 弹窗授权（popup=true）：回调走中继页 postMessage 回本窗，当前页不动
  API.get('/auth/login/' + encodeURIComponent(type) + '?mode=verify&popup=true').then(function(d) {
    // 不带 noopener：中继页要用 window.opener.postMessage 回传凭据，
    // noopener 会把 opener 置 null 导致回填静默失败（named window + 尺寸即可；
    // 弹窗由中继页 self-close 兜底）。
    if (d && d.redirect_url) window.open(d.redirect_url, 'baVerifyOAuth',
      'width=520,height=640');
    else showToast(_tSafe('app.login.beta_verify_start_failed', null, '无法发起验证，请手动填写'));
  }).catch(function() {
    showToast(_tSafe('app.login.beta_verify_start_failed', null, '无法发起验证，请手动填写'));
  });
}

function _baConsumeVerifyParams() {
  // 回页 URL 带 verify_token（登录页/SPA 根落地时）：存 sessionStorage 供弹窗消费，
  // 清 URL 参数防刷新重复消费。
  // 与 SPA（BetaApply.vue）同一消费口径：URLSearchParams 统一单次解码
  //（正则原串不解码，凭据带 %3D/%40 补齐字符时进 verify_token
  // 会被服务端判 malformed——两套实现分叉，此处收敛为同一读法）。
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
  // openBetaApply 渲染完弹窗后调用：凭据在 sessionStorage → 回填平台/账号名并锁定。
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
  if (!sel || !inp) return;  // 弹窗未开：保留 stash，openBetaApply 时再消费
  if (prov && sel) { for (var i = 0; i < sel.options.length; i++) { if (sel.options[i].value === prov) { sel.selectedIndex = i; break; } } }
  if (inp && login) inp.value = login;
  if (inp) inp.disabled = true;
  if (sel) sel.disabled = true;
  var btn = document.getElementById('betaVerifyBtn');
  if (btn) btn.style.display = 'none';
  var hint = document.getElementById('betaAccountHint');
  if (hint) hint.innerHTML = _tSafe('app.login.beta_verify_locked', null, '已核验：账号已锁定') + (login ? '（' + _esc(login) + '）' : '');
  try {
    sessionStorage.removeItem('ba_verify_token');
    sessionStorage.removeItem('ba_verify_provider');
    sessionStorage.removeItem('ba_verify_login');
  } catch (e) {}
}

function submitBetaApply() {
    var isZh = _langSafe() === 'zh';
    var accountType = document.getElementById('betaPlatform').value;
    var accountName = document.getElementById('betaAccountName').value.trim();
    var email = document.getElementById('betaEmail').value.trim();
    var phone = (document.getElementById('betaPhone')||{}).value ? document.getElementById('betaPhone').value.trim() : '';
    var reason = document.getElementById('betaReason').value.trim();
    if (!accountName) { showToast(_tSafe('app.login.beta_username_required')); return; }
    // Issue #5297：探测明确判定账号不存在时不允许提交（服务端另有同口径闸兜底）
    if (_baAccountCheckStatus === 'not_found') { showToast(_tSafe('app.login.beta_username_not_found')); return; }
    if (_baAccountCheckStatus === 'checking') { showToast(_tSafe('app.login.beta_account_checking')); return; }
    if (!email) { showToast(_tSafe('app.login.beta_email_required')); return; }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) { showToast(_tSafe('app.login.beta_email_invalid')); return; }
    // Issue #4481：确认「系统邮件已配置」时才在前端拦；状态未知交给后端判定
    // （后端未拿到验证码会回 400 CODE_INVALID，同样是显式失败而不是静默跳过）
    var codeEl = document.getElementById('betaCode');
    var emailCode = codeEl ? codeEl.value.trim() : '';
    if (_baEmailConfigured === true && !emailCode) { showToast(_tSafe('app.login.beta_email_code_required')); return; }
    if (!_baIdentity) { showToast(_tSafe('app.login.beta_select_identity')); return; }
    var survey = null;
    if (_baIdentity === 'student') {
      var edu = _baRadio('baEdu'), major = _baRadio('baMajor');
      if (edu === '其他' || edu === 'Other') { var _t = document.querySelector('input[name="baEdu"]:checked'); if (_t) { var _tt = _t.parentElement.querySelector('.ba-other-text'); edu = _tt && _tt.value.trim() ? _tt.value.trim() : ''; } if (!edu) { showToast(_tSafe('app.login.beta_enter_education')); return; } }
      if (!edu || !major) { showToast(_tSafe('app.login.beta_complete_education')); return; }
      if (major === '其他' || major === 'Other') { var _t2 = document.querySelector('input[name="baMajor"]:checked'); if (_t2) { var _tt2 = _t2.parentElement.querySelector('.ba-other-text'); major = _tt2 && _tt2.value.trim() ? _tt2.value.trim() : ''; } if (!major) { showToast(_tSafe('app.login.beta_enter_major')); return; } }
      survey = { identity: 'student', education: edu, major: major };
    } else if (_baIdentity === 'enterprise') {
      var size = _baRadio('baSize'), role = _baRadio('baRole'), cases = _baChecks('baEntCase');
      if (role === '其他' || role === 'Other') { var _t = document.querySelector('input[name="baRole"]:checked'); if (_t) { var _tt = _t.parentElement.querySelector('.ba-other-text'); role = _tt && _tt.value.trim() ? _tt.value.trim() : ''; } if (!role) { showToast(_tSafe('app.login.beta_enter_role')); return; } }
      if (!size || !role || cases.length === 0) { showToast(_tSafe('app.login.beta_complete_company')); return; }
      survey = { identity: 'enterprise', companySize: size, role: role, useCases: cases };
    } else if (_baIdentity === 'opc') {
      var occ = _baRadio('baOcc'), cases2 = _baChecks('baOpcCase');
      if (occ === '其他' || occ === 'Other') { var _t = document.querySelector('input[name="baOcc"]:checked'); if (_t) { var _tt = _t.parentElement.querySelector('.ba-other-text'); occ = _tt && _tt.value.trim() ? _tt.value.trim() : ''; } if (!occ) { showToast(_tSafe('app.login.beta_enter_occupation')); return; } }
      if (!occ || cases2.length === 0) { showToast(_tSafe('app.login.beta_complete_opc')); return; }
      survey = { identity: 'opc', occupation: occ, useCases: cases2 };
    } else if (_baIdentity === 'other') {
      var desc = (document.getElementById('baOtherDesc')||{}).value ? document.getElementById('baOtherDesc').value.trim() : '';
      var cases3 = _baChecks('baOtherCase');
      if (!desc || cases3.length === 0) { showToast(_tSafe('app.login.beta_complete_desc')); return; }
      survey = { identity: 'other', description: desc, useCases: cases3 };
    }
    // Issue #4961：申请理由必填——空/纯空格在发请求前拦截（与 /static-vue/beta-apply 页同口径；
    // 草稿恢复路径同样走这里，不豁免）。判定必须早于下方 API.post。
    if (!reason) { showToast(_tSafe('app.login.beta_form_reason_required')); return; }
    var btn = document.getElementById('betaSubmitBtn');
    _baSubmitting = true;
    btn.disabled = true; btn.textContent = _tSafe('app.login.beta_submitting');
    API.post('/settings/beta-apply/submit', {
      accountType: accountType, accountName: accountName, email: email,
      code: _baEmailConfigured === false ? '' : emailCode,
      identityType: _baIdentity, phone: phone, reason: reason, surveyData: survey,
      verifyToken: _baVerifyToken || ''
    }).then(function(d) {
      if (d.success) {
        _baSubmitting = false;
        showToast(d.message || _tSafe('app.login.beta_submitted'));
        _baClearForm();
        closeBetaApply();
      } else if (d.error) {
        _baSubmitting = false;
        showToast(d.error);
        btn.textContent = _tSafe('app.login.beta_submit');
        _baRenderAccountHint();
      } else {
        _baSubmitting = false;
        showToast(d.message || _tSafe('app.login.beta_submitted'));
        _baClearForm();
        closeBetaApply();
      }
    }).catch(function(e) {
      _baSubmitting = false;
      // Issue #4961/#5297：稳定 error_code 优先映射文案（handleResp 抛出的 Error 带 error_code；
      // 否则英文界面会直接吃后端中文 message）
      if (e && e.error_code === 'REASON_REQUIRED') {
        showToast(_tSafe('app.login.beta_form_reason_required'));
      } else if (e && e.error_code === 'BETA_APPLY_USERNAME_NOT_FOUND') {
        showToast(_tSafe('app.login.beta_username_not_found'));
      } else {
        showToast(_tSafe('app.login.beta_submit_failed_prefix') + (errMsg(e) || e));
      }
      btn.textContent = _tSafe('app.login.beta_submit');
      if (e && e.error_code === 'BETA_APPLY_USERNAME_NOT_FOUND') {
        _baAccountCheckStatus = 'not_found';
      }
      _baRenderAccountHint();
    });
  }

  // ── 登录/注册/忘记密码：独立页面跳转（不再用 display:none 切换）──
  // P1-9: 删除 togglePwdLogin/toggleRegisterForm/toggleForgotPassword 死代码
  // 这些函数已被独立页面（/register, /forgot）的 <a href> 替代，从未被调用

  // P1-9: 删除 _startCooldown 死代码 — 认证页面倒计时已由 Auth.startCountdown 统一处理

  // 以下函数仅在主应用 app.js 内保留兼容引用（独立页面有自己的实现）
  // 注册/忘记密码的交互逻辑已移到 register.html / forgot.html 内联 JS

  // 按钮加载态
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

  // 密码可见性切换（登录页面）
  var _loginEyeOpen = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
  var _loginEyeClosed = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';
  function _toggleLoginPwd(btn) {
    var el = $('loginPass');
    if (el.type === 'password') {
      el.type = 'text';
      btn.innerHTML = _loginEyeClosed;
      btn.setAttribute('aria-label', _tSafe('app.login.hide_password'));
    } else {
      el.type = 'password';
      btn.innerHTML = _loginEyeOpen;
      btn.setAttribute('aria-label', _tSafe('app.login.show_password'));
    }
  }

  // P-UX: oninput 清除错误 — 用户修改时给正反馈
  function _clearLoginError(fieldId) {
    var el = $(fieldId);
    if (!el) return;
    if (el.getAttribute('aria-invalid') === 'true') {
      var errEl = $(fieldId + 'Err');
      if (errEl) { errEl.textContent = ''; errEl.style.display = 'none'; }
      el.removeAttribute('aria-invalid');
    }
  }

  // P-UX: blur 验证 — 仅验证非空字段（空字段不报错，等 submit 统一验证）
  function _blurValidateLogin(fieldId) {
    var el = $(fieldId);
    if (!el) return true;
    var val = el.value.trim();
    if (!val) return true; // 空字段不报错
    _clearLoginError(fieldId);
    return true;
  }

  // P-UX: submit 验证 — 所有必填字段统一验证（空字段也报错）
  function _submitValidateLogin(fieldId) {
    var el = $(fieldId);
    var errEl = $(fieldId + 'Err');
    if (!el || !errEl) return true;
    var val = el.value.trim();
    var isZh = _langSafe() === 'zh';
    errEl.textContent = '';
    errEl.style.display = 'none';
    el.removeAttribute('aria-invalid');
    if (!val) {
      var label = fieldId === 'loginUser'
        ? _tSafe('app.login.login_user_required')
        : _tSafe('app.login.login_pass_required');
      errEl.textContent = label;
      errEl.style.display = 'block';
      el.setAttribute('aria-invalid', 'true');
      return false;
    }
    return true;
  }

  function pwdLogin() {
    // P-UX: submit 时统一验证（空字段也报错）
    var hasErr = false;
    if (!_submitValidateLogin('loginUser')) hasErr = true;
    if (!_submitValidateLogin('loginPass')) hasErr = true;
    if (hasErr) return;
    var u = $('loginUser').value.trim();
    var p = $('loginPass').value.trim();
    // 清除旧 token——避免 ensureTokenValid 尝试 refresh 旧 token 导致 20 秒等待
    localStorage.removeItem('token');
    localStorage.removeItem('user');
    localStorage.removeItem('current_org_id');
    // 清除旧仓库选择——切换账号登录时 sessionStorage 残留的 currentRepo 会导致新账号路由恢复到 dash 但无权限
    sessionStorage.removeItem('currentRepo');
    // 按钮加载态
    var btn = $('loginBtn');
    _setLoginBtnLoading(btn, true);
    API.post('/auth/login', {identifier: u, password: p, lang: _langSafe()}).then(d => {
      localStorage.setItem('token', d.token);
      localStorage.setItem('user', JSON.stringify(d.user));
      _setLoginBtnLoading(btn, false);
      API.scheduleProactiveRefresh();
      showApp();
    }).catch(e => {
      _setLoginBtnLoading(btn, false);
      var msg = e.message || 'Failed';
      var code = e.error_code || '';
      // 限流反馈 — use error_code or message keyword matching (backward compat)
      if (code === 'ACCOUNT_LOCKED' || msg.includes('锁定') || msg.includes('lock')) {
        showToast(_loginErrMsg(e));
      } else if (code === 'TOO_MANY_ATTEMPTS' || msg.includes('IP') || msg.includes('频繁')) {
        showToast(_loginErrMsg(e));
      } else if (msg.includes('验证码') || msg.includes('captcha') || msg.includes('人机')) {
        showToast(msg);
      } else if (msg.includes('白名单')) {
        _showWhitelistGuidance('gitcode', u);
      } else {
        showToast(_loginErrMsg(e));   // R3: no "登录失败:" prefix; R4: error_code i18n
      }
    });
  }

  // ===== 账号安全设置页函数 =====
  function saveProfile() {
    var nick = $('accNickname') ? $('accNickname').value.trim() : '';
    API.put('/auth/profile', {nickname: nick}).then(function() {
      showToast(_tSafe('app.login.save_success'));
    }).catch(function(e) { showToast(errMsg(e) || _tSafe('app.account.error_failed')); });
  }

  function showChangePassword() {
    var isZh = _langSafe()==='zh';
    var html = '<div style="display:flex;flex-direction:column;gap:8px">'
      + '<input class="obtn" id="cpCurr" type="password" placeholder="' + _tSafe('app.login.current_password') + '">'
      + '<input class="obtn" id="cpNew" type="password" placeholder="' + _tSafe('app.login.new_password') + '">'
      + '<input class="obtn" id="cpConfirm" type="password" placeholder="' + _tSafe('app.login.confirm_new_password') + '">'
      + '<button class="bt bt-p" onclick="app.doChangePassword()">' + _tSafe('app.login.confirm_change') + '</button>'
      + '</div>';
    showConfirm(html, null, {hideActions: true});
  }

  function doChangePassword() {
    var curr = $('cpCurr').value.trim();
    var np = $('cpNew').value.trim();
    var cp = $('cpConfirm').value.trim();
    if (!curr || !np || !cp) return showToast(_tSafe('app.login.fill_all_fields'));
    if (np !== cp) return showToast(_tSafe('app.login.password_mismatch'));
    // 弱密码黑名单前端预检（复核 #3，2026-10-28）：改密与注册同源消费——
    // 消除"前端全绿、后端拒绝"的不一致（后端 /auth/change-password 有同名单校验）
    if (window.isWeakPassword(np)) {
      return showToast(_tSafe('app.login.err_password_blocklist'));
    }
    API.post('/auth/change-password', {current_password: curr, new_password: np}).then(function(d) {
      if (d.token) { localStorage.setItem('token', d.token); API.setToken(d.token); }
      closeConfirm();
      showToast(_tSafe('app.login.password_changed'));
    }).catch(function(e) { showToast(errMsg(e) || _tSafe('app.account.error_failed')); });
  }

  function showSetPassword() {
    var isZh = _langSafe()==='zh';
    var html = '<div style="display:flex;flex-direction:column;gap:8px">'
      + '<p style="font-size:12px;color:var(--t2)">' + _tSafe('app.login.code_sent_to_email') + '</p>'
      + '<button class="bt bt-p" id="spSendBtn" onclick="app.sendSetPasswordCode()">' + _tSafe('app.login.send_code') + '</button>'
      + '<div id="spStep2" style="display:none;flex-direction:column;gap:8px">'
      + '<input class="obtn" id="spCode" type="text" placeholder="' + _tSafe('app.login.verification_code_short') + '">'
      + '<input class="obtn" id="spPwd" type="password" placeholder="' + _tSafe('app.login.new_password') + '">'
      + '<button class="bt bt-p" onclick="app.doSetPassword()">' + _tSafe('app.login.confirm_set') + '</button>'
      + '</div>'
      + '</div>';
    showConfirm(html, null, {hideActions: true});
  }

  function sendSetPasswordCode() {
    API.post('/auth/set-password/send-code').then(function() {
      showToast(_tSafe('app.login.code_sent'));
      var step2 = document.getElementById('spStep2');
      if (step2) step2.style.display = 'flex';
      var sendBtn = document.getElementById('spSendBtn');
      if (sendBtn) sendBtn.disabled = true;
    }).catch(function(e) { showToast(errMsg(e) || _tSafe('app.account.error_failed')); });
  }

  function doSetPassword() {
    var code = $('spCode').value.trim();
    var pwd = $('spPwd').value.trim();
    if (!code || !pwd) return showToast(_tSafe('app.login.fill_all_fields'));
    // 弱密码黑名单前端预检（复核 #3）：设密与注册同源消费（谓词见 pwd-blocklist.js）
    if (window.isWeakPassword(pwd)) {
      return showToast(_tSafe('app.login.err_password_blocklist'));
    }
    API.post('/auth/set-password', {code: code, new_password: pwd}).then(function() {
      closeConfirm();
      showToast(_tSafe('app.login.password_set'));
      renderSettings('account');
    }).catch(function(e) { showToast(errMsg(e) || _tSafe('app.account.error_failed')); });
  }

  // Issue #3469 P：改绑链的 400 一律带 error_code（EMAIL_FORMAT / EMAIL_SAME /
  // EMAIL_TAKEN / CODE_INVALID / CODE_EXPIRED / NEED_SECOND_FACTOR / PASSWORD_INVALID）。
  // 原来弹层只 showToast(e.message)，四种失败原因被压成一句，用户分不清「邮箱被占」
  // 和「验证码过期」。命中已知码走 I18N 文案，未知码回落 errMsg（保留后端 message）。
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
      var localized = (window.I18N && I18N.t) ? I18N.t(full) : _tSafe(full);
      if (localized && localized !== full) return localized;
    }
    if (typeof I18N !== 'undefined' && I18N && I18N.t) {
      return errMsg(e) || I18N.t('app.account.error_failed');
    }
    return errMsg(e) || _tSafe('app.account.error_failed', null, _langFb('操作失败', 'Failed'));
  }

  // Issue #3469 G：改绑前必须二次认证，因子由 send-code 返回的 require_factor 决定：
  //   password      → 当前密码框
  //   old_email_code → 原邮箱验证码框（后端已把确认码发到原邮箱，scene=change_email_confirm）
  //   none          → 不渲染任何因子框（无密码且原邮箱不可投递的账号靠这条自救，
  //                   前端不得因为「没因子可填」把改绑堵死）
  // 幂等：同一因子重复调用不重复插入，按容器 data-factor 判断。
  function _ceRenderFactor(factor) {
    var host = document.getElementById('ceFactor');
    if (!host) return;
    factor = factor || 'none';
    if (host.getAttribute('data-factor') === factor) return;
    host.setAttribute('data-factor', factor);
    if (factor === 'password') {
      host.innerHTML = '<input class="obtn" id="ceCurPwd" type="password" autocomplete="current-password" placeholder="'
        + ((typeof I18N !== 'undefined' && I18N && I18N.t) ? I18N.t('app.login.current_password') : _langFb('当前密码', 'Current password')) + '">';
    } else if (factor === 'old_email_code') {
      host.innerHTML = '<input class="obtn" id="ceOldCode" type="text" maxlength="6"'
        + ' placeholder="' + ((typeof I18N !== 'undefined' && I18N && I18N.t) ? I18N.t('app.login.old_email_code') : _langFb('原邮箱验证码', 'Code sent to old email')) + '">';
    } else {
      host.innerHTML = '';
    }
  }

  function showChangeEmail() {
    var isZh = _langSafe()==='zh';
    var html = '<div style="display:flex;flex-direction:column;gap:8px">'
      + '<div id="ceStep1" style="display:flex;flex-direction:column;gap:8px">'
      + '<input class="obtn" id="ceEmail" type="text" placeholder="' + _tSafe('app.login.new_email') + '">'
      + '<button class="bt bt-p" id="ceSendBtn" onclick="app.sendChangeEmailCode()">' + _tSafe('app.login.send_code') + '</button>'
      + '</div>'
      + '<div id="ceStep2" style="display:none;flex-direction:column;gap:8px">'
      + '<p style="font-size:12px;color:var(--t2)" id="ceHint">' + _tSafe('app.login.code_sent_new_email') + '</p>'
      + '<input class="obtn" id="ceCode" type="text" placeholder="' + _tSafe('app.login.verification_code_short') + '" maxlength="6">'
      // Issue #3469 G：二次认证因子输入框的挂载点（send-code 返回 require_factor 后再渲染）
      + '<div id="ceFactor" style="display:flex;flex-direction:column;gap:8px"></div>'
      + '<button class="bt bt-p" onclick="app.doChangeEmail()">' + _tSafe('app.login.confirm_change_email') + '</button>'
      + '</div>'
      + '</div>';
    showConfirm(html, null, {hideActions: true});
  }

  function sendChangeEmailCode() {
    var email = $('ceEmail').value.trim();
    if (!email) return showToast(_tSafe('app.login.enter_email'));
    API.post('/auth/change-email/send-code', {new_email: email}).then(function(d) {
      showToast(_tSafe('app.login.code_sent'));
      var step1 = document.getElementById('ceStep1');
      var step2 = document.getElementById('ceStep2');
      if (step1) step1.style.display = 'none';
      if (step2) step2.style.display = 'flex';
      // Issue #3469 G：按后端 require_factor 渲染二次认证输入（none 时什么都不渲染）
      _ceRenderFactor(d && d.require_factor);
    }).catch(function(e) { showToast(changeEmailErrMsg(e)); });
  }

  function doChangeEmail() {
    var email = $('ceEmail').value.trim();
    var code = $('ceCode').value.trim();
    if (!email || !code) return showToast(_tSafe('app.login.fill_all_fields'));
    var body = {new_email: email, code: code};
    // Issue #3469 G：只有真正渲染出的因子框才提交对应字段（none 时 body 里两者都不出现）
    var pwdEl = document.getElementById('ceCurPwd');
    if (pwdEl) {
      var curPwd = pwdEl.value.trim();
      if (!curPwd) return showToast(_tSafe('app.login.fill_all_fields'));
      body.password = curPwd;
    }
    var oldCodeEl = document.getElementById('ceOldCode');
    if (oldCodeEl) {
      var oldCode = oldCodeEl.value.trim();
      if (!oldCode) return showToast(_tSafe('app.login.fill_all_fields'));
      body.old_email_code = oldCode;
    }
    API.post('/auth/change-email', body).then(function() {
      closeConfirm();
      showToast(_tSafe('app.login.email_changed'));
      renderSettings('account');
    }).catch(function(e) {
      // 后端回 NEED_SECOND_FACTOR 时带 require_factor：补渲染缺的因子框，让用户就地补，
      // 不用重新走一遍 send-code（也避免「因子档位与前端渲染不一致」时用户卡死）。
      if (e && e.error_code === 'NEED_SECOND_FACTOR') {
        _ceRenderFactor((e.detail && e.detail.require_factor) || e.require_factor);
      }
      showToast(changeEmailErrMsg(e));
    });
  }

  // ══ 绑定弹层：已组件化（app/src/components/BindDialog.vue）══
  // 引导页 / 账号页的绑定弹层都由 Vue 组件实现（allowPat 控制双模式或纯 OAuth），
  // shell 侧只保留一个兼容入口：点击引导页卡片 → 组件内的 openBind。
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
    // 引导高亮：用户点击绑定卡片后停止光圈/箭头/气泡（交互已达成）
    try {
      document.querySelectorAll('.ob-bind-card').forEach(function(c) { c.classList.add('bound'); });
      var _h = document.querySelector('.ob-hero');
      if (_h) _h.classList.add('ob-bound-done');
    } catch (e) {}
    // 引导页绑定 = Vue BindDialog（allowPat=true：OAuth 授权 + PAT 表单；未配 OAuth → PAT 直达）
    _openBindModal(provider, true);
  }


  function _shellEmailDeliverable() {
    // Issue #3469 验收 11 / N4：判据以后端为准——/auth/profile 与 /auth/me 都返回
    // email_deliverable（同一 ProviderEmailPolicy 来源）；下面的域名表只在老后端
    // 没有该字段时兜底，避免两处判据长期漂移。
    var p = (window.__grapeProfile || (window.G && G.user) || null);
    if (!p) {
      try { p = JSON.parse(localStorage.getItem('user') || 'null'); } catch (e) { p = null; }
    }
    if (p && typeof p.email_deliverable === 'boolean') return p.email_deliverable;
    var e = (p && p.email) || '';
    if (!e) return false;
    // 形态 + 私有中转（与 identity_email.PRIVATE_EMAIL_DOMAINS 对齐）
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(String(e).toLowerCase())) return false;
    var d = String(e).toLowerCase().split('@')[1] || '';
    var priv = ['noreply.gitcode.com','no-reply.gitcode.com','noreply.github.com','noreply.gitee.com','noreply.gitlab.com','noreply.gitee.io','privaterelay.appleid.com'];
    for (var i = 0; i < priv.length; i++) {
      if (d === priv[i] || d.slice(-(priv[i].length + 1)) === '.' + priv[i] || d.slice(-priv[i].length) === priv[i]) return false;
    }
    return true;
  }

  function deleteAccount() {
    var isZh = _langSafe()==='zh';
    var html = '<div style="display:flex;flex-direction:column;gap:8px">'
      + '<p style="color:var(--r);font-size:12px">' + _tSafe('app.login.delete_account_warning') + '</p>'
      + '<div id="daStep1" style="display:flex;flex-direction:column;gap:8px">'
      + '<p style="font-size:12px;color:var(--t2)">' + _tSafe('app.login.choose_verify_method') + '</p>'
      + '<button class="bt bt-p" onclick="app._daChoosePwd()">' + _tSafe('app.login.verify_with_password') + '</button>'
      // Issue #3469 验收 11：不可投递邮箱（noreply.*/私有中转）不提供"邮箱验证码"方式
      + ((_shellEmailDeliverable())
          ? '<button class="bt bt-s" onclick="app._daChooseCode()">' + _tSafe('app.login.verify_with_code') + '</button>'
          : '')
      + '</div>'
      + '<div id="daStepPwd" style="display:none;flex-direction:column;gap:8px">'
      + '<input class="obtn" id="daPwd" type="password" placeholder="' + _tSafe('app.login.enter_password') + '">'
      + '<button class="bt bt-p" style="background:var(--r)" onclick="app.doDeleteAccount()">' + _tSafe('app.login.confirm_delete_account') + '</button>'
      + '</div>'
      + '<div id="daStepCode" style="display:none;flex-direction:column;gap:8px">'
      + '<div style="display:flex;gap:8px"><button class="bt bt-s" onclick="app.sendDeleteAccountCode()">' + _tSafe('app.login.send_code') + '</button></div>'
      + '<input class="obtn" id="daCode" type="text" placeholder="' + _tSafe('app.login.verification_code_short') + '" maxlength="6">'
      + '<button class="bt bt-p" style="background:var(--r)" onclick="app.doDeleteAccount()">' + _tSafe('app.login.confirm_delete_account') + '</button>'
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
      showToast(_tSafe('app.login.code_sent'));
    }).catch(function(e) { showToast(errMsg(e) || _tSafe('app.account.error_failed')); });
  }

  function doDeleteAccount() {
    var pwd = $('daPwd').value.trim();
    var code = $('daCode').value.trim();
    if (!pwd && !code) return showToast(_tSafe('app.login.enter_password_or_code'));
    API.post('/auth/delete-account', {password: pwd, code: code}).then(function() {
      localStorage.removeItem('token');
      localStorage.removeItem('user');
      closeConfirm();
      showLogin();
      showToast(_tSafe('app.login.account_deleted'));
    }).catch(function(e) { showToast(errMsg(e) || _tSafe('app.account.error_failed')); });
  }

  // P0-1（Issue #3054）：?oauth_error= 反射型 DOM XSS 防护。
  // 静态兜底集合 = 渠道配置里的已知 key；运行时再叠加服务端注入的渠道目录
  // （window.__OAUTH_PROVIDERS__）。URL 里带的 provider 只允许取这些值，其余一律丢弃。
  var _STATIC_OAUTH_PROVIDERS = ['gitcode', 'github', 'gitee', 'gitlab', 'huawei', 'codearts'];
  // 渠道 key 形态白名单：先钉死字符集，任何 HTML/JS 元字符都不可能进 DOM。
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

  // P0-3（Issue #3054）：URL 参数解码兜底——decodeURIComponent('100%') 会抛 URIError，
  // 异常冒到顶层会中断 init（弹窗版则永久停在 Processing）。失败返回 null，调用方按
  // “参数无效”处理。
  function _safeDecodeParam(v) {
    if (v === null || v === undefined) return null;
    try {
      return decodeURIComponent(v);
    } catch (e) {
      return null;
    }
  }

  // P0-1/P0-3（Issue #3054）：?oauth_error= 统一处理入口（init 与测试共用）。
  //   - 解码失败（?oauth_error=100%25）按“参数无效”提示，不中断初始化；
  //   - WHITELIST:<provider>[:<username>] 走引导弹窗，provider 必须过已知 key 白名单；
  //   - 其它值按错误码走 I18N，不直接回显后端/第三方原文。
  function _handleOAuthErrorParam(params) {
    var _lt = function (key, vars, fallback) {
      try {
        if (typeof I18N !== 'undefined' && I18N && typeof I18N.t === 'function') {
          var _v = I18N.t(key, vars, fallback);
          if (_v !== undefined && _v !== null) return _v;
        }
      } catch (e) {}
      return fallback !== undefined ? fallback : '';
    };
    var oauthError = params && typeof params.get === 'function' ? params.get('oauth_error') : null;
    if (!oauthError) return;
    var decoded = _safeDecodeParam(oauthError);
    if (decoded === null) {
      showToast(_lt('app.login.oauth_error_invalid_param', null, '授权回调参数无效'), 6000);
      return;
    }
    if (decoded.indexOf('WHITELIST:') === 0) {
      var parts = decoded.split(':');
      _showWhitelistGuidance(parts[1] || 'gitcode', parts[2] || '');
      return;
    }
    if (decoded === 'signup_closed') {
      showToast(_lt('app.login.oauth_error_signup_closed', null,
        _langSafe() === 'en'
          ? 'Account not activated yet; contact the administrator or apply for beta access.'
          : '该账号尚未开通，请联系管理员或提交内测申请'), 6000);
      return;
    }
    var errorKey = 'app.login.oauth_error_' + decoded;
    var errorFallback = decoded === 'email_not_allowed'
      ? 'Current mailbox is not allowed for registration; an account cannot be created automatically'
      : decoded === 'policy_unavailable'
        ? 'Registration policy is temporarily unavailable; retry later or contact the administrator'
        : '';
    var translated = _lt(errorKey);
    showToast(translated && translated !== errorKey ? translated : (errorFallback || decoded), 6000);
  }

  function _showWhitelistGuidance(platform, prefillTicket) {
    var _lt = function (key, vars, fallback) {
      try {
        if (typeof I18N !== 'undefined' && I18N && typeof I18N.t === 'function') {
          var _v = I18N.t(key, vars, fallback);
          if (_v !== undefined && _v !== null) return _v;
        }
      } catch (e) {}
      return fallback !== undefined ? fallback : '';
    };
    var _fb = function (zh, en) {
      try {
        var l = (typeof localStorage !== 'undefined' && localStorage) ? localStorage.getItem('grapeLang') : null;
        if (!l) l = (typeof location !== 'undefined' && location && typeof location.pathname === 'string' && location.pathname.indexOf('/en') === 0) ? 'en' : 'zh';
        return l === 'en' ? en : zh;
      } catch (e) { return zh; }
    };
    // P0-1：platform 未转义时会被拼进 innerHTML 与 onclick 的 JS 字符串，未知 key 直接丢弃。
    if (!_isKnownOAuthProvider(platform)) return;
    var overlay = document.createElement('div');
    overlay.id = 'whitelistModal';
    overlay.style.cssText = 'position:fixed;inset:0;z-index:10001;background:rgba(0,0,0,0.35);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);display:flex;align-items:center;justify-content:center';
    var platName = (typeof window.platformLabel === 'function' && window.platformLabel(platform)) || platform;
    // onclick 里的字符串：encodeURIComponent 不转义单引号，补 %27 防止跳出 JS 串
    var _platQ = encodeURIComponent(platform).replace(/'/g, '%27');
    // #3054：第三方用户名不进 URL（XSS 面）；改带服务端一次性票据，申请页
    // 凭票调 /auth/beta-apply/prefill 换 platform/username（自动填充恢复）。
    // token_urlsafe 字符集 [A-Za-z0-9_-] 无 HTML/JS 元字符；仍防御性补 %27。
    var _ticketQ = prefillTicket ? ('&prefill_ticket=' + encodeURIComponent(prefillTicket).replace(/'/g, '%27')) : '';
    // 内测申请入口只在配了外部审核控制台时出现（判据见 api/frontend_flags.py
    // beta_apply_enabled）：私有化/内网部署未配置 ADMIN_CONSOLE_URL，申请内容本就
    // 不应离开内网，入口点进去只会 503，所以这里连按钮都不渲染。
    var _betaApplyOn = true;
    try {
      if (window.__FEATURES__ && window.__FEATURES__.beta_apply === false) _betaApplyOn = false;
    } catch (e) {}
    overlay.innerHTML =
      '<div style="background:var(--c,#fff);border-radius:20px;padding:40px;text-align:center;width:400px;max-width:90vw;box-shadow:0 16px 64px rgba(0,0,0,0.25)">'
        + '<div style="font-size:48px;margin-bottom:16px">🔒</div>'
        + '<h2 style="font-size:18px;font-weight:700;color:var(--t,#1d1d1f);margin-bottom:8px">' + (_betaApplyOn
          ? _lt('app.login.whitelist_title', null, _fb('账号尚未开通内测权限', 'Beta Access Required'))
          : _lt('app.login.whitelist_title_managed', null, _fb('账号尚未开通', 'Account Not Activated'))) + '</h2>'
        + '<p style="font-size:14px;color:var(--t2,#86868b);margin-bottom:6px">' + (_betaApplyOn
          ? _lt('app.login.whitelist_desc', {platform: _esc(platName), username: ' '}, _fb('您的{{platform}}账号{{username}}尚未获得内测权限。', 'Your {{platform}} account{{username}} does not have beta access yet.'))
          : _lt('app.login.whitelist_desc_managed', {platform: _esc(platName), username: ' '}, _fb('您的{{platform}}账号{{username}}尚未开通。', 'Your {{platform}} account{{username}} is not activated.'))) + '</p>'
        + (_betaApplyOn
          ? '<p style="font-size:14px;color:var(--t2,#86868b);margin-bottom:24px">' + _lt('app.login.whitelist_apply_hint', null, _fb('请先申请内测，审核通过后即可登录。', 'Please apply for beta access first. You can log in after approval.')) + '</p>'
          : '<p style="font-size:14px;color:var(--t2,#86868b);margin-bottom:24px">' + _lt('app.login.whitelist_managed_hint', null, _fb('本环境不提供在线申请，请联系管理员为您开通账号。', 'Online application is not available here. Contact your administrator to have an account provisioned.')) + '</p>')
        + '<div style="display:flex;gap:8px;justify-content:center">'
          + (_betaApplyOn
            ? '<button onclick="window.location.href=\'/static/beta-apply.html?platform=' + _platQ + _ticketQ + '\'" style="padding:12px 32px;border:none;border-radius:12px;background:linear-gradient(135deg,#3168e0,#4f46e5);color:#fff;font-size:14px;font-weight:600;cursor:pointer">' + _lt('app.login.whitelist_apply_btn', null, _fb('申请内测', 'Apply for Beta')) + '</button>'
            : '')
          + '<button onclick="document.getElementById(\'whitelistModal\').remove()" style="padding:12px 24px;border:1px solid var(--b,#e3e6ee);border-radius:12px;background:transparent;color:var(--t,#1d1d1f);font-size:14px;font-weight:500;cursor:pointer">' + _lt('common.close', null, _fb('关闭', 'Close')) + '</button>'
        + '</div>'
      + '</div>';
    document.body.appendChild(overlay);
    overlay.addEventListener('click', function(e) { if (e.target === overlay) overlay.remove(); });
  }

  function logout() {
    // 用原生 fetch 调 logout API——不经过 ensureTokenValid（token 已清，会触发 refresh → 导航到 /login）
    const _token = localStorage.getItem('token');
    if (_token) {
      fetch('/api/auth/logout', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + _token},
        credentials: 'same-origin',
      }).catch(() => {});
    }
    // 清除所有用户相关缓存——防止切换账号后看到上一个用户的仓库/事件
    localStorage.removeItem('token');
    localStorage.removeItem('user');
    localStorage.removeItem('currentRepo');
    localStorage.removeItem('current_org_id');
    sessionStorage.removeItem('currentRepo');
    localStorage.removeItem(REPO_CACHE_KEY);
    // 清除 URL hash——logout 不 reload 页面，残留 hash 会导致重新登录时路由恢复到错误页面
    if (window.location.hash && window.location.hash.length > 1) {
      if (window.history.replaceState) {
        window.history.replaceState(null, '', window.location.pathname);
      }
    }
    API.scheduleProactiveRefresh();  // Issue #86: token 已清——clearTimeout + return
    // refresh_token cookie 由服务端 logout 清除
    showLogin();
  }

  // R4: Map error_code to localized login error message.
  // Falls back to errMsg(e) if error_code is absent or unrecognized.
  function _loginErrMsg(e) {
    var code = (e && e.error_code) || '';
    // P41: ACCOUNT_LOCKED uses different key based on email_configured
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
      var msg = _tSafe(key);
      if (msg.indexOf('{{minutes}}') >= 0) {
        var minutes = _extractMinutes(e.message || '');
        msg = msg.replace('{{minutes}}', minutes);
      }
      return msg;
    }
    return errMsg(e);  // fallback: use generic error_code mapping or raw message
  }

  // R4: Extract minutes number from backend message string.
  function _extractMinutes(msg) {
    var m = msg.match(/(\d+)\s*分钟/);
    return m ? m[1] : '15';  // default fallback
  }

// Issue #372: error_code → i18n mapping; raw message goes to console only
  function errMsg(e) {
    var code = (e && e.error_code) || '';
    if (code) {
      var localized = (typeof I18N !== 'undefined' && I18N && I18N.t) ? I18N.t('app.error.' + code) : _tSafe('app.error.' + code);
      if (localized && localized !== ('app.error.' + code)) return localized;
    }
    if (e && e.message) {
      console.error('[app] raw error:', e.message, 'code:', code || 'NONE');
      return e.message;
    }
    return _tSafe('common.request_failed', {status: (e && e.status) || 0}, 'Request failed');
  }

  function showToast(msg, desc, duration, link) {
    // Permission denials must stay visible long enough to read, in a prominent style.
    var permissionNotice = /权限不足|无权|无权限|没有权限|permission denied|no permission|not authorized/i.test(String(msg || ''));
    // Issue #199: 先移除已有 Toast，避免连续提示叠加
    var existing = document.querySelector('.app-toast');
    if (existing) existing.remove();
    // desc 可以是数字（旧调用兼容：showToast(msg, 3000)）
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
    // 有描述时显示主文案(粗体) + 描述(小字)
    if (desc) {
      var _linkHtml = '';
      if (link && link.url) {
        // 可选操作链接（如「查看配置帮助」）——挂在 desc 区，点击不关闭 Toast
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
    // Apple 风格淡入 + 上移
    requestAnimationFrame(function() {
      t.style.opacity = '1';
      t.style.transform = 'translateX(-50%) translateY(0)';
    });
    // 淡出后移除
    var removeTimer = setTimeout(function() {
      t.style.opacity = '0';
      t.style.transform = 'translateX(-50%) translateY(10px)';
      setTimeout(function() { t.remove(); }, 300);
    }, ms - 300);
    // 点击 Toast 提前关闭
    t.addEventListener('click', function() {
      clearTimeout(removeTimer);
      t.style.opacity = '0';
      t.style.transform = 'translateX(-50%) translateY(10px)';
      setTimeout(function() { t.remove(); }, 300);
    });
  }

  // ── 通用确认对话框（Issue #125: 替换原生 confirm）──
  // 复用 .create-repo-overlay + .confirm-modal CSS，居中显示，防滚动
  function showConfirm(message, onConfirm, opts) {
    closeConfirm();
    var o = opts || {};
    var danger = !!o.danger;
    var hideActions = !!o.hideActions;
    // 抽屉/浮层页内的确认框需要压过页面弹层（组件层 z-index 最高 2100）。
    var CONFIRM_Z_TOP = 2200;
    var confirmText = o.confirmText || (_tSafe('common.confirm', null, '确认'));
    var cancelText = o.cancelText || (_tSafe('common.cancel', null, '取消'));
    var overlay = document.createElement('div');
    overlay.id = 'grapeConfirmOverlay';
    overlay.className = 'create-repo-overlay';
    if (o.top) overlay.style.zIndex = String(CONFIRM_Z_TOP);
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
  // 跨模块确认弹窗契约：IssuesView 挂载时会覆盖为它的完整实现；但组织页/反馈页
  // 不依赖 Issues 先挂载，必须在这里先兜底。否则 window._grapeConfirm 为 undefined，
  // 组织页「解绑仓库 / 删除组织」等按钮点击直接 TypeError——弹窗不出、请求不发，
  // 表现就是“点了没反应”（2026-11-19 实测）。
  if (typeof window._grapeConfirm !== 'function') {
    window._grapeConfirm = function (opts, event) {
      var o = opts || {};
      showConfirm(o.message || o.title || '', function () {
        if (typeof o.onConfirm === 'function') o.onConfirm();
      }, { danger: !!o.danger, confirmText: o.confirmText, cancelText: o.cancelText, top: !!o.top });
    };
  }

  // ── 统一模态弹层（R13-4: z=1001，压过 .tb 1000，低于 toast 10000 / warn 9999）──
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

  // ── 统一输入弹层（R13-4: 替代原生 prompt()）──
  function showPrompt(opts) {
    var o = opts || {};
    var box = showModal(
      '<div class="wb-app-prompt-head"><h3>' + _esc(o.title || '') + '</h3></div>' +
      '<div class="wb-app-prompt-body"><input type="text" id="grapePromptInput" class="kb-input wb-app-prompt-input" placeholder="' +
      _esc(o.placeholder || '') + '" value="' + _esc(o.value || '') + '"></div>' +
      '<div class="wb-app-prompt-foot">' +
      '<button type="button" class="bt bt-o" id="grapePromptCancel">' + _esc(o.cancelText || _tSafe('common.cancel', null, '取消')) + '</button>' +
      '<button type="button" class="bt bt-p" id="grapePromptOk">' + _esc(o.confirmText || _tSafe('common.confirm', null, '确认')) + '</button>' +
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

  // ── 帮助抽屉 ──
  // Issue #6239：帮助入口统一跳转到当前维护的文档站（跨域站点不能用 iframe 内嵌）
  const HELP_DOC_URL = 'https://www.grapedev.cn/docs/01-get-started/intro.html';
  function openHelp() {
    window.open(HELP_DOC_URL, '_blank', 'noopener');
  }
  // Issue #2089: 全屏/还原切换——只切换 CSS 类，不重建 iframe，保留阅读位置
  function toggleHelpFullscreen() {
    const drawer = document.getElementById('helpDrawer');
    if (!drawer) return;
    const on = drawer.classList.toggle('fullscreen');
    const btn = document.getElementById('helpFullscreenBtn');
    if (btn) {
      btn.textContent = on ? '⇲' : '⛶';
      btn.title = _tSafe(on ? 'app.help.exit_fullscreen' : 'app.help.fullscreen', null, (on ? '退出全屏' : '全屏'));
      btn.setAttribute('aria-label', btn.title);
    }
  }
  // Issue #2089 / #6239: 新标签页打开帮助（统一复用 HELP_DOC_URL）
  function openHelpNewTab() {
    window.open(HELP_DOC_URL, '_blank', 'noopener');
  }
  function closeHelp() {
    const overlay = document.getElementById('helpOverlay');
    const drawer = document.getElementById('helpDrawer');
    // Issue #2089: 关闭前先退出全屏态（fullscreen 类若残留，抽屉下次打开直接铺满）
    if (drawer) drawer.classList.remove('fullscreen');
    const fsBtn = document.getElementById('helpFullscreenBtn');
    if (fsBtn) {
      fsBtn.textContent = '⛶';
      fsBtn.title = _tSafe('app.help.fullscreen', null, '全屏');
    }
    if (overlay) overlay.classList.remove('show');
    if (drawer) drawer.classList.remove('show');
  }

  // P0-2（Issue #3054）：popup 结果消费方——origin + source 双校验后处理
  // oauth_result。只认本页亲自打开的 popup（window.__oauthPopupWin），
  // 同源其它窗口的伪造消息在这里被丢弃。
  //
  // 休眠说明（勿当垃圾删除）：登录场景走全页重定向（见 oauthLogin），从不打开 popup，
  // 因此本监听当前收不到 action='login' 的消息；__oauthPopupWin 也只有绑定场景
  // （AccountView.registerOAuthPopup）会赋值。它保留的理由是这份 origin+source 双校验
  // 是 P0-2 的唯一实现——将来登录若改回 popup 模式，删除后必须重写（且容易只校验
  // origin 而漏掉 source，退回被同源窗口伪造 oauth_result 的洞）。
  function _onOAuthPopupMessage(event) {
    var _lt = function (key, vars, fallback) {
      try {
        if (typeof I18N !== 'undefined' && I18N && typeof I18N.t === 'function') {
          var _v = I18N.t(key, vars, fallback);
          if (_v !== undefined && _v !== null) return _v;
        }
      } catch (e) {}
      return fallback !== undefined ? fallback : '';
    };
    // origin + source 双校验：同源任意窗口都能伪造 oauth_result（伪登录成功 /
    // 提交任意 exchange_code）。未记录 popup 引用时一律丢弃。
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
        // UC15g（外审发现）：保留 /en 语言前缀——硬编码 '/' 会把英文用户
        // 打回中文首页。与原 exchangeCode 分支 lang0/prefix0 同款逻辑。
        var _lg = (typeof I18N !== 'undefined' && I18N && typeof I18N.getLang === 'function') ? I18N.getLang() : (localStorage.getItem('grapeLang') || 'zh');
        location.replace((_lg === 'en' ? '/en' : '') + '/');
      }).catch(function(e) {
        showToast((e && e.message) || _lt('app.login.oauth_exchange_failed', null, 'OAuth login failed, please retry'), 6000);
      });
    } else if (d.error) {
      showToast(_safeDecodeParam((d.error + '').replace(/\+/g, ' ')) || _lt('app.login.oauth_exchange_failed', null, 'OAuth login failed, please retry'), 6000);
    }
  }

  // Issue #4962 现场：某些启动路由（如直接打开 /#dash）走不到「仓库清单 → 侧边栏」的
  // 正常路径，下拉会一直是空的。这里做一个兜底看门狗：启动后若下拉仍只有占位项，
  // 就再跑一次 initSidebarRepos（次数/间隔由服务端下发的 _SB_FILL 决定），
  // 不改任何组织口径。
  function _watchSidebarFill() {
    var _tries = 0;
    function _step() {
      _tries++;
      var _n = 0;
      try { _n = document.querySelectorAll('#repoSelect option').length; } catch (_) {}
      if (_n > 1) return;
      // 评审：0 托管仓库的账号不必每轮重试一次 /orgs + /repos/managed
      if (_sidebarEmptyConfirmed) return;
      try { initSidebarRepos(); } catch (_) {}
      if (_tries < _SB_FILL.maxTries) setTimeout(_step, _SB_FILL.intervalMs);
    }
    setTimeout(_step, _SB_FILL.firstDelayMs);
  }

  function init() {
    try { _watchSidebarFill(); } catch (_) {}
    // 权限页 path 路由：/app/permissions/<tab>，不写 hash
    try {
      var _pm = (window.location.pathname || '').match(/^\/(?:en\/)?app\/permissions\/(org|personal)(?:\/(roles|members))?\/?$/);
      if (_pm) {
        window.__PERM_TAB = _pm[1];
        sessionStorage.removeItem('currentRepo');
      }
    } catch (_) {}
    // Issue #231: 最先执行 currentRepo 迁移（localStorage → sessionStorage），
    // 必须在 cache 版本检查之前，避免 localStorage.clear() 抹掉待迁移值，保证已有用户无感知。
    _migrateCurrentRepo();
    console.log("[init] start", JSON.stringify({
      hasToken: !!localStorage.getItem('token'),
      cacheVer: localStorage.getItem('app_cache_ver'),
      currentRepo: sessionStorage.getItem('currentRepo'),
      url: window.location.href
    }));
    // 同步可折叠分组的持久化状态（Issue #66）
    initGroupCollapse();
    // 同步 sidebar 折叠/展开持久化状态（Issue #207）
    initSidebarState();
    // Check for OAuth token in URL first
    const p = new URLSearchParams(window.location.search);
    // Check for OAuth error in URL (e.g. github.com timeout)
    if (p.get('oauth_error')) {
      _handleOAuthErrorParam(p);
      if (window.history.replaceState) {
        window.history.replaceState(null, '', window.location.pathname);
      }
    }

    // 绑定/解绑回调检测（全局，不依赖 nav('account')）
    _checkBindSuccess();

    // UC15d（#535）：popup 登录消息消费方——此前 /login/{provider}?popup=true 的
    // 回调经 oauth-popup-callback.html postMessage {type:'oauth_result',
    // action:'login'} 但 app.js 无监听（休眠路径）。此处补齐：成功→用
    // exchange_code 兑票、存 token、整页重载走回访用户路径；失败→toast。
    // 默认登录仍是全页重定向（oauthLogin 不带 popup），本监听只激活休眠路径，
    // 不改变默认 UX。幂等守卫防止 init 重复注册。
    if (!window.__oauthPopupLoginListener) {
      window.__oauthPopupLoginListener = true;
      window.addEventListener('message', _onOAuthPopupMessage);
    }

    // P0-3: Check for exchange_code in URL (new secure flow)
    const exchangeCode = p.get('exchange_code');
    // UC15f（#535 竞态修复）：内联兑票 fetch 进行中而 app.js init 先到——
    // URL 已被 strip、接力 flag 未落，直接走默认路径会把已入库的 token 孤立
    // 在登录页。见 pending 标记则轮询等待终态 flag（上限 5s，终态必到：
    // 内联脚本成败都会摘 pending + 置对应 flag）。
    if (!exchangeCode && sessionStorage.getItem('__oauth_inline_pending__')) {
      var _pf = null;
      var _pfDone = false;  // 双重重入守卫：interval 与 5s 超时都可能触发，只放行一次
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
      // 五源注释：1.来源=Issue #535 OAuth 内联兑票后重入兜底 2.约束=DOM/I18N 模块就绪<5s 3.影响=登录流卡在过渡页 4.回退=无env覆盖 5.定案=<undecided: 需实测模块就绪p99>
      var _pfReenterDelayMs = (window.__GRAPE_CONFIG__ || {}).PF_REENTER_DELAY_MS || null; if (_pfReenterDelayMs) setTimeout(_pfReenter, _pfReenterDelayMs); else _pfReenter();  // null=立即重入 // <undecided: pending-values>
      return;
    }
    // UC15（#535）：内联兑票脚本（main.py 注入，HTML 解析期执行）已抢先兑票并
    // strip 了 URL——这里到不了 exchangeCode 分支，改由 sessionStorage flag 接力：
    // token/缓存清理内联脚本已做完，本块补上它做不了的（DOM/I18N/API 模块依赖）。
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
        $('pageTitle').textContent = _tSafe('app.current_project');
      }
      showApp();
      API.scheduleProactiveRefresh();
      return;
    }
    // UC15 失败兜底：内联兑票 401（过期/无效）→ 与原 app.js 兑票失败同款 UX；
    // UC15c：后端 detail（message/error_code）已由内联脚本解析存入
    // __oauth_exchange_failed_msg__，有则优先展示具体原因，无则回退通用文案
    if (!exchangeCode && sessionStorage.getItem('__oauth_exchange_failed__')) {
      sessionStorage.removeItem('__oauth_exchange_failed__');
      var _exMsg = sessionStorage.getItem('__oauth_exchange_failed_msg__') || '';
      if (_exMsg) sessionStorage.removeItem('__oauth_exchange_failed_msg__');
      showToast(_exMsg || _tSafe('app.login.oauth_exchange_failed', null, 'OAuth login failed, please retry'), 6000);
      if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
      return;
    }
    if (exchangeCode) {
      // 立即清除 URL 参数（不等待响应）
      if (window.history.replaceState) {
        const lang0 = (typeof I18N !== 'undefined') ? _langSafe() : (localStorage.getItem('grapeLang') || 'zh');
        const prefix0 = lang0 === 'en' ? '/en' : '';
        window.history.replaceState(null, '', prefix0 + '/');
      }
      // POST /auth/exchange 换 JWT
      // R5: Parse error response body to surface backend-specific message
      fetch('/api/auth/exchange', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({code: exchangeCode}),
      }).then(r => {
        if (!r.ok) {
          // R5: Parse error body to surface backend-specific message
          return r.json().catch(() => null).then(errBody => {
            var detail = (errBody && errBody.detail) || {};
            var msg = detail.message || detail.error_code || (_tSafe('app.login.oauth_exchange_failed', null, 'OAuth login failed, please retry'));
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
          $('pageTitle').textContent = _tSafe('app.current_project');
        }
        showApp();
        API.scheduleProactiveRefresh();
      }).catch(e => {
        showToast(_tSafe('app.login.oauth_exchange_failed', null, 'OAuth login failed, please retry'), 6000);
        if (typeof app !== 'undefined' && app.showLogin) app.showLogin();
      });
      return;
    }

    // Legacy: Check for OAuth token in URL (old flow, kept for transition)
    const urlToken = p.get('token');
    if (urlToken) {
      localStorage.setItem('token', urlToken);
      localStorage.setItem('app_cache_ver', '49');
      // 每次 OAuth 登录都清除上一个用户的仓库缓存+选择+组织上下文——防止切换账号后看到旧数据或 403
      localStorage.removeItem(REPO_CACHE_KEY);
      localStorage.removeItem('currentRepo');
      localStorage.removeItem('current_org_id');
      sessionStorage.removeItem('currentRepo');
      if (p.get('first_login') === '1') {
        sessionStorage.removeItem('currentRepo');
        // Immediately show repo selection layout, skip Dashboard flash
        $('sidebar').style.display = 'none';
        $('tb').style.display = 'none';
        $('mainView').style.display = 'flex';
        $('mainView').style.position = 'fixed';
        $('mainView').style.inset = '0';
        $('mainView').style.zIndex = '100';
        $('pageTitle').textContent = _tSafe('app.current_project');
      }
      showApp();
      API.scheduleProactiveRefresh();  // Issue #86: OAuth 登录后启动定时器
      // Remove token from URL without reload (preserve language prefix)
      if (window.history.replaceState) {
        const lang = (typeof I18N !== 'undefined') ? _langSafe() : (localStorage.getItem('grapeLang') || 'zh');
        const prefix = lang === 'en' ? '/en' : '';
        window.history.replaceState(null, '', prefix + '/');
      }
      return;
    }

    // Cache version check - only clear if version mismatch AND not in OAuth flow
    // 同版本比较（Issue #5326 升到 '49'；版本号写两侧一致，避免每次非 OAuth 加载都清一次 localStorage）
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
      API.scheduleProactiveRefresh();  // Issue #86: 页面恢复时启动定时器
      // hash 路由恢复由 showApp() → loadProfile() → _restoreNavAfterLogin() 统一处理
      // 不在这里重复路由恢复，避免和 showApp 异步链竞争
    } else {
      // 无 token = 未登录/已退出。清除可能残留的仓库选择和 URL hash，
      // 防止用户直接导航到 /login（非通过 app.logout() 退出）时状态残留
      sessionStorage.removeItem('currentRepo');
      if (window.location.hash && window.location.hash.length > 1) {
        if (window.history.replaceState) {
          window.history.replaceState(null, '', window.location.pathname);
        }
      }
      showLogin();
    }
  }

  // ── Theme Management (Apple Developer Theme) ──
  // Theme: 'apple' only（2026-11-12 默认风格退役第一步：老用户的 'default' 在读取时就地迁移）
  // Mode: 'light' | 'dark' | 'auto'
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
    // 只接受 'apple'：传 'default' 也落到 Liquid Glass（默认风格已退役）
    theme = 'apple';
    localStorage.setItem('grapeTheme', theme);
    const html = document.documentElement;
    html.setAttribute('data-theme', 'apple');
    // re-apply mode so dark-auto picks up
    setThemeMode(getThemeMode());
    // dispatch event so pages can react if needed
    window.dispatchEvent(new CustomEvent('themechange', {detail: {theme}}));
  }

  function setThemeMode(mode) {
    localStorage.setItem('grapeThemeMode', mode);
    const html = document.documentElement;
    if (getTheme() === 'apple') {
      html.setAttribute('data-theme-mode', mode);
    }
  }

  // 注：`search` 已随旧版顶栏搜索框一起移除（全仓无调用方），不要再挂进导出表——
  // 悬空引用会让 IIFE 求值即抛 ReferenceError，window.app 永不出现（壳整页空白）。
  _baConsumeVerifyParams();
  return {nav, baVerifyAccount, clearSidebarRepoSearch, clearRepoProviders, toggleRepoProvider, toggleRepoPin, pickSidebarRepo, closeRepoPicker, toggleRepoPicker, sendBetaApplyCode, _openOrgManagement, refreshRepoLinks, syncAppPath: _syncAppPath, oauthLogin, renderOAuthButtons, openBetaApply, closeBetaApply, submitBetaApply, baSelectIdentity, baToggleOther, logout, showToast, errMsg, openHelp, closeHelp, toggleHelpFullscreen, openHelpNewTab, switchRepo, filterSidebarRepos, setRepoContext: _applyRepoState, switchOrg, goToRepos, currentRepo, showLogin, init, loadRepos, ensureCurrentRepo, _restoreNavAfterLogin, _openOrgDemandCenter, _forceSyncRepos, _renderBindingGuide, _rerenderReposView, _clearCachedReposData, _clearSensitiveModals, initSidebarRepos, _updateSidebarRepos, loadProfile, getTheme, getThemeMode, setTheme, setThemeMode, toggleGroup, toggleSidebar, showConfirm, closeConfirm, showModal, closeModal, showPrompt, _toggleOrgDropdown, _closeOrgDropdown, _updateTbOrgName, _toggleLobbyOrgDropdown, _updateLobbyOrgName, _closeUserMenus, _toggleUserMenu, _toggleLobbyUserMenu, _toggleTbUserMenu, _loadTbUserMenu, _accountGoBack, pwdLogin, _toggleLoginPwd, _blurValidateLogin, _clearLoginError, _submitValidateLogin, saveProfile, showChangePassword, doChangePassword, showSetPassword, sendSetPasswordCode, doSetPassword, showChangeEmail, sendChangeEmailCode, doChangeEmail, bindProvider, _openBindModal, deleteAccount, _daChoosePwd, _daChooseCode, sendDeleteAccountCode, doDeleteAccount, _checkOAuthCompletion, _dismissOAuthCompletion, _copyEngineCmd, _dismissEngineBanner, _gotoEnginePage, _checkEngineBanner, _syncRepoPickerTrigger, _renderSidebarRepoOptions, _repoInScope, _scopedRepoList, _orgContext, _orgScopeEmpty, _syncOrgFromRepo, _enterOrgLinkedRepo, _upgradeLegacyOrgFromWorkbench};
})();

/** 根据 repo_key 生成 VCS 平台 URL（仓库/Issue 等通用）。 */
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
  // 等 i18n 语言包异步加载完成后初始化，避免刷新页面时 I18N.t() 返回 key
  if (typeof I18N !== 'undefined' && !I18N.isLangLoaded(I18N.getLang())) {
    // i18n.init 刚触发 loadPacks（异步），等待最多 3 秒
    var _waitI18n = function(attempts) {
      if (I18N.isLangLoaded(I18N.getLang()) || attempts <= 0) {
        app.init();
      } else {
        setTimeout(function() { _waitI18n(attempts - 1); }, 50);
      }
    };
    _waitI18n(60); // 60 * 50ms = 3s
  } else {
    app.init();
  }
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') app.closeHelp(); });

// Issue #67: 全局苹果风格确认 modal（knowledge.js / skills.js 共用）
function _showAppleConfirm(message, onConfirm, onCancel) {
  var modal = document.createElement('div');
  modal.id = 'appleConfirmModal';
  modal.style.cssText = 'position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,0.25);backdrop-filter:blur(4px);-webkit-backdrop-filter:blur(4px);display:flex;align-items:center;justify-content:center';
  modal.innerHTML = '<div class="cd" style="width:360px;padding:24px;border-radius:14px;text-align:center">' +
    '<p style="font-size:14px;color:var(--t);margin-bottom:20px;line-height:1.5">' + message + '</p>' +
    '<div style="display:flex;gap:10px">' +
    '<button id="appleConfirmCancel" style="flex:1;padding:10px 16px;font-size:13px;border:1px solid #d1d1d6;border-radius:10px;background:transparent;color:#1d1d1f;cursor:pointer">' + (_tSafe('common.cancel', null, '取消')) + '</button>' +
    '<button id="appleConfirmOk" style="flex:1;padding:10px 16px;font-size:13px;border:none;border-radius:10px;background:#ff3b30;color:#fff;cursor:pointer">' + (_tSafe('common.confirm', null, '确认')) + '</button>' +
    '</div></div>';
  document.body.appendChild(modal);
  modal.onclick = function(e) { if (e.target === modal) { modal.remove(); if (onCancel) onCancel(); } };
  document.getElementById('appleConfirmOk').onclick = function() { modal.remove(); if (onConfirm) onConfirm(); };
  document.getElementById('appleConfirmCancel').onclick = function() { modal.remove(); if (onCancel) onCancel(); };
}

window.app = app; // Vue view chunks bridge (batch 2)
window.fmtLocalTime = fmtLocalTime; window._vcsUrl = _vcsUrl; // Vue view chunks bridge (batch 6)
window.fmtTimestamp8 = fmtTimestamp8;
