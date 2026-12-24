(function (root) {
  var FIELDS = ['name', 'full_name', 'repo_name', 'fullName', 'repo_key', 'repoKey'];

  function repoMatchesQuery(repo, q) {
    var needle = String(q == null ? '' : q).trim().toLowerCase();
    if (!needle) return true;
    if (!repo) return false;
    for (var i = 0; i < FIELDS.length; i++) {
      var v = repo[FIELDS[i]];
      if (v === null || v === undefined || v === '') continue;
      if (String(v).toLowerCase().indexOf(needle) >= 0) return true;
    }
    return false;
  }

  root.grapeRepoMatchesQuery = repoMatchesQuery;
  if (typeof module !== 'undefined' && module.exports) module.exports = repoMatchesQuery;
})(typeof window !== 'undefined' ? window : globalThis);