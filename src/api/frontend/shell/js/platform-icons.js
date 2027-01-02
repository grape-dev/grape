/* 平台图标与名称单一真源（classic script，defer 于 app.js 之前加载）。
 *
 * 背景（2026-11-14 实弹）：图标生成器只认 github / gitcode 两个 SVG，其余平台
 * （gitee / gitlab / 华为云）全部回落成 gitcode 的图形；名称又直接用服务端渠道名
 * （配置里写的是中文「华为」），英文界面下出现「华为 + Not linked」这种半汉半英。
 *
 * 约定：
 *  - window.platformIcon(provider, size[, color]) 立即可用（本文件先于 app.js 执行），
 *    不依赖任何 Vue 视图挂载；
 *  - window.platformLabel(provider) 返回当前语言的平台名（GitCode/GitHub/Gitee/GitLab/
 *    华为云|Huawei Cloud），未知平台回落自身 id；
 *  - gitee/gitlab/huawei 图形取自 simple-icons（CC0），github/gitcode 沿用仓库既有图形。
 */
(function () {
  var BRAND = {
    gitcode: '#F54A36', github: '#1F2328', gitee: '#C71D23',
    gitlab: '#FC6D26', gitea: '#609926', azuredevops: '#0078D4',
    huawei: '#CF0A2C', hwcloud: '#CF0A2C'
  };
  var ICONS = {
    github: { vb: '0 0 1024 1024', d: "M512 42.666667A464.64 464.64 0 0 0 42.666667 502.186667 460.373333 460.373333 0 0 0 363.52 938.666667c23.466667 4.266667 32-9.813333 32-22.186667v-78.08c-130.56 27.733333-158.293333-61.44-158.293333-61.44a122.026667 122.026667 0 0 0-52.053334-67.413333c-42.666667-28.16 3.413333-27.733333 3.413334-27.733334a98.56 98.56 0 0 1 71.68 47.36 101.12 101.12 0 0 0 136.533333 37.973334 99.413333 99.413333 0 0 1 29.866667-61.44c-104.106667-11.52-213.333333-50.773333-213.333334-226.986667a177.066667 177.066667 0 0 1 47.36-124.16 161.28 161.28 0 0 1 4.693334-121.173333s39.68-12.373333 128 46.933333a455.68 455.68 0 0 1 234.666666 0c89.6-59.306667 128-46.933333 128-46.933333a161.28 161.28 0 0 1 4.693334 121.173333A177.066667 177.066667 0 0 1 810.666667 477.866667c0 176.64-110.08 215.466667-213.333334 226.986666a106.666667 106.666667 0 0 1 32 85.333334v125.866666c0 14.933333 8.533333 26.88 32 22.186667A460.8 460.8 0 0 0 981.333333 502.186667 464.64 464.64 0 0 0 512 42.666667" },
    gitcode: { vb: '0 0 1024 1024', d: "M472.746667 896.853333c-72.533333-8.106667-151.466667-39.253333-200.106667-78.08-27.306667-21.76-72.533333-71.253333-89.6-97.706666-51.626667-80.213333-72.533333-179.626667-57.173333-269.653334 15.36-86.613333 50.773333-154.453333 113.92-216.32 109.653333-107.52 285.44-141.653333 425.813333-82.346666 46.08 19.626667 90.453333 46.933333 108.8 66.986666 35.84 39.68 22.613333 104.106667-25.173333 128-20.48 9.813333-58.453333 10.24-72.96 0.853334-14.933333-9.386667-28.16-35.84-32-62.293334-1.706667-12.8-3.84-23.04-4.266667-23.04-0.853333 0-11.946667 5.973333-23.893333 13.226667-40.106667 23.466667-51.626667 26.88-113.066667 30.72-32.426667 1.706667-67.84 4.693333-78.933333 6.4-20.053333 2.56-44.373333-0.853333-83.2-13.226667l-20.48-6.4 0.853333 42.24c0.426667 40.96 0 43.093333-17.493333 79.36-22.613333 46.933333-30.72 75.52-34.56 117.333334-8.106667 100.693333 46.506667 175.36 150.613333 205.226666 67.413333 19.2 179.2 15.36 239.36-8.533333 58.026667-23.04 108.8-76.8 108.8-114.773333 0-15.786667-20.053333-35.84-41.813333-40.96-8.96-2.56-43.946667-5.546667-77.226667-6.826667-69.973333-2.986667-119.04-9.386667-132.266667-18.346667-13.653333-8.533333-20.48-33.28-14.506666-51.2 5.973333-19.2 15.786667-27.306667 43.946666-37.973333 19.2-7.253333 33.28-8.533333 88.746667-8.533333 118.613333 0 174.08 14.933333 217.6 58.453333 49.92 50.346667 55.466667 127.146667 13.226667 194.986667-62.293333 99.84-135.68 156.586667-235.52 182.613333-33.706667 8.96-122.453333 14.933333-158.72 10.666667z" },
    gitee: { vb: "0 0 24 24", d: "M11.984 0A12 12 0 0 0 0 12a12 12 0 0 0 12 12 12 12 0 0 0 12-12A12 12 0 0 0 12 0a12 12 0 0 0-.016 0zm6.09 5.333c.328 0 .593.266.592.593v1.482a.594.594 0 0 1-.593.592H9.777c-.982 0-1.778.796-1.778 1.778v5.63c0 .327.266.592.593.592h5.63c.982 0 1.778-.796 1.778-1.778v-.296a.593.593 0 0 0-.592-.593h-4.15a.592.592 0 0 1-.592-.592v-1.482a.593.593 0 0 1 .593-.592h6.815c.327 0 .593.265.593.592v3.408a4 4 0 0 1-4 4H5.926a.593.593 0 0 1-.593-.593V9.778a4.444 4.444 0 0 1 4.445-4.444h8.296Z" },
    gitlab: { vb: "0 0 24 24", d: "m23.6004 9.5927-.0337-.0862L20.3.9814a.851.851 0 0 0-.3362-.405.8748.8748 0 0 0-.9997.0539.8748.8748 0 0 0-.29.4399l-2.2055 6.748H7.5375l-2.2057-6.748a.8573.8573 0 0 0-.29-.4412.8748.8748 0 0 0-.9997-.0537.8585.8585 0 0 0-.3362.4049L.4332 9.5015l-.0325.0862a6.0657 6.0657 0 0 0 2.0119 7.0105l.0113.0087.03.0213 4.976 3.7264 2.462 1.8633 1.4995 1.1321a1.0085 1.0085 0 0 0 1.2197 0l1.4995-1.1321 2.4619-1.8633 5.006-3.7489.0125-.01a6.0682 6.0682 0 0 0 2.0094-7.003z" },
    huawei: { vb: "0 0 24 24", d: "M3.67 6.14S1.82 7.91 1.72 9.78v.35c.08 1.51 1.22 2.4 1.22 2.4 1.83 1.79 6.26 4.04 7.3 4.55 0 0 .06.03.1-.01l.02-.04v-.04C7.52 10.8 3.67 6.14 3.67 6.14zM9.65 18.6c-.02-.08-.1-.08-.1-.08l-7.38.26c.8 1.43 2.15 2.53 3.56 2.2.96-.25 3.16-1.78 3.88-2.3.06-.05.04-.09.04-.09zm.08-.78C6.49 15.63.21 12.28.21 12.28c-.15.46-.2.9-.21 1.3v.07c0 1.07.4 1.82.4 1.82.8 1.69 2.34 2.2 2.34 2.2.7.3 1.4.31 1.4.31.12.02 4.4 0 5.54 0 .05 0 .08-.05.08-.05v-.06c0-.03-.03-.05-.03-.05zM9.06 3.19a3.42 3.42 0 00-2.57 3.15v.41c.03.6.16 1.05.16 1.05.66 2.9 3.86 7.65 4.55 8.65.05.05.1.03.1.03a.1.1 0 00.06-.1c1.06-10.6-1.11-13.42-1.11-13.42-.32.02-1.19.23-1.19.23zm8.299 2.27s-.49-1.8-2.44-2.28c0 0-.57-.14-1.17-.22 0 0-2.18 2.81-1.12 13.43.01.07.06.08.06.08.07.03.1-.03.1-.03.72-1.03 3.9-5.76 4.55-8.64 0 0 .36-1.4.02-2.34zm-2.92 13.07s-.07 0-.09.05c0 0-.01.07.03.1.7.51 2.85 2 3.88 2.3 0 0 .16.05.43.06h.14c.69-.02 1.9-.37 3-2.26l-7.4-.25zm7.83-8.41c.14-2.06-1.94-3.97-1.94-3.98 0 0-3.85 4.66-6.67 10.8 0 0-.03.08.02.13l.04.01h.06c1.06-.53 5.46-2.77 7.28-4.54 0 0 1.15-.93 1.21-2.42zm1.52 2.14s-6.28 3.37-9.52 5.55c0 0-.05.04-.03.11 0 0 .03.06.07.06 1.16 0 5.56 0 5.67-.02 0 0 .57-.02 1.27-.29 0 0 1.56-.5 2.37-2.27 0 0 .73-1.45.17-3.14z" }
  };
  // 注意语义：huawei = 登录/绑定渠道（华为，Huawei ID）；hwcloud = 华为云资源凭据。
  // 两者不是一回事，不能互相顶用（实弹：渠道行曾显示"华为云"，与登录渠道不符）。
  var ALIAS = { hwcloud: 'huawei' };          // 仅图标复用
  var LABELS = {
    gitcode: { zh: 'GitCode', en: 'GitCode' },
    github: { zh: 'GitHub', en: 'GitHub' },
    gitee: { zh: 'Gitee', en: 'Gitee' },
    gitlab: { zh: 'GitLab', en: 'GitLab' },
    gitea: { zh: 'Gitea', en: 'Gitea' },
    azuredevops: { zh: 'Azure DevOps', en: 'Azure DevOps' },
    huawei: { zh: '华为', en: 'Huawei' },
    hwcloud: { zh: '华为云', en: 'Huawei Cloud' }
  };

  window.PLATFORM_BRAND_COLOR = BRAND;

  window.platformIcon = function (provider, size, colorOverride) {
    var key = ALIAS[provider] || provider;
    var ic = ICONS[key];
    var color = colorOverride || BRAND[key] || 'var(--a)';
    var s = size || 14;
    if (!ic) {
      // 未知平台不再回落成 GitCode 的图形：新增平台卡（Gitea / CodeArts …）挂上 GitCode
      // 的 logo 是"画错牌子"，比留白更误导。改画品牌色淡底 + 首字母，语义上不撒谎。
      var letter = String(provider || '?').replace(/[^A-Za-z0-9]/g, '').charAt(0).toUpperCase() || '?';
      return '<svg width="' + s + '" height="' + s + '" viewBox="0 0 24 24" class="platform-icon"' +
        ' style="vertical-align:-2px;flex-shrink:0">' +
        '<circle cx="12" cy="12" r="11" style="fill:' + color + ';opacity:.14"></circle>' +
        '<text x="12" y="16.6" text-anchor="middle" font-size="12" font-weight="600"' +
        ' style="fill:' + color + '">' + letter + '</text></svg>';
    }
    return '<svg width="' + s + '" height="' + s + '" viewBox="' + ic.vb + '" fill="' + color +
      '" class="platform-icon" style="vertical-align:-2px;flex-shrink:0"><path d="' + ic.d + '"></path></svg>';
  };

  // 平台 Web 域名（仓库/Issue 链接用）：目录驱动，缺省返回空串让调用方自己决定兜底。
  var HOSTS = { gitcode: 'gitcode.com', github: 'github.com', gitee: 'gitee.com', gitlab: 'gitlab.com',
    gitea: 'gitea.com', azuredevops: 'dev.azure.com',
    codearts: 'devcloud.huaweicloud.com', huawei: 'devcloud.huaweicloud.com' };
  var DIALECTS = { gitcode: 'github', github: 'github', gitee: 'github', gitlab: 'gitlab',
    gitea: 'github', azuredevops: 'azuredevops', codearts: 'github', huawei: 'github' };
  var CATALOG = {};
  window.platformColor = function (provider) {
    var key = ALIAS[provider] || provider;
    return BRAND[key] || '';
  };

  function catalogEntry(provider) {
    var key = String(provider || '').toLowerCase();
    return (key && CATALOG[key]) || {};
  }

  window.platformSetCatalog = function (platforms) {
    CATALOG = {};
    (platforms || []).forEach(function (p) {
      if (p && p.provider) CATALOG[String(p.provider).toLowerCase()] = p;
    });
  };

  window.platformHost = function (provider) {
    var entry = catalogEntry(provider);
    if (entry.host) return entry.host;
    var key = ALIAS[provider] || provider;
    return HOSTS[key] || '';
  };

  window.platformScheme = function (provider) {
    var entry = catalogEntry(provider);
    if (entry.scheme === 'http' || entry.scheme === 'https') return entry.scheme;
    var key = ALIAS[provider] || provider;
    return HOSTS[key] ? 'https' : '';
  };

  window.platformDialect = function (provider) {
    var entry = catalogEntry(provider);
    if (entry.dialect) return String(entry.dialect).toLowerCase();
    var key = ALIAS[provider] || provider;
    return DIALECTS[key] || '';
  };

  window.platformRepoUrl = function (provider, repoPath) {
    var host = window.platformHost(provider);
    var scheme = window.platformScheme(provider);
    var path = String(repoPath || '').replace(/^\/+/, '');
    if (!host || !scheme || !path) return '';
    return scheme + '://' + host + '/' + path;
  };

  window.platformVcsUrl = function (provider, repoPath, path) {
    var base = window.platformRepoUrl(provider, repoPath);
    if (!base) return '';
    var suffix = String(path || '');
    if (window.platformDialect(provider) === 'gitlab') {
      if (suffix.indexOf('/issues/') === 0) {
        suffix = '/-/issues/' + suffix.slice('/issues/'.length);
      } else if (suffix.indexOf('/pull/') === 0) {
        suffix = '/-/merge_requests/' + suffix.slice('/pull/'.length);
      } else if (suffix.indexOf('/pulls/') === 0) {
        suffix = '/-/merge_requests/' + suffix.slice('/pulls/'.length);
      }
    }
    return base + suffix;
  };

  window.platformLabel = function (provider) {
    var lang = (window.I18N && typeof I18N.getLang === 'function' && I18N.getLang()) || 'zh';
    var e = LABELS[provider] || LABELS[ALIAS[provider]];
    return (e && (e[lang] || e.zh)) || provider;
  };
})();
