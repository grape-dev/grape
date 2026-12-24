(function (root, factory) {
  'use strict';
  var api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (root) root.GrapeDeepLink = api;
})(typeof window !== 'undefined' ? window : this, function () {
  'use strict';

  function _decode(seg) {
    try { return decodeURIComponent(seg); } catch (e) { return ''; }
  }

  function parseAppPath(pathname) {
    if (typeof pathname !== 'string' || !pathname) return null;
    var p = pathname.split('?')[0].split('#')[0];
    var m = /^(\/en)?\/app\/([^/]+)\/([^/]+)\/?$/.exec(p);
    if (!m) return null;
    var owner = _decode(m[2]).trim();
    var repo = _decode(m[3]).trim();
    if (!owner || !repo) return null;
    if (owner === '.' || owner === '..' || repo === '.' || repo === '..') return null;
    if (owner.indexOf('/') !== -1 || repo.indexOf('/') !== -1) return null;
    return { owner: owner, repo: repo, full: owner + '/' + repo,
             prefix: m[1] ? '/en' : '' };
  }

  function buildAppPath(owner, repo, prefix) {
    if (!owner || !repo) return '/';
    var pfx = prefix === '/en' ? '/en' : '';
    return pfx + '/app/' + encodeURIComponent(owner) + '/' + encodeURIComponent(repo) + '/';
  }

  function sameRepo(a, b) {
    return String(a || '').toLowerCase() === String(b || '').toLowerCase();
  }

  return { parseAppPath: parseAppPath, buildAppPath: buildAppPath, sameRepo: sameRepo };
});