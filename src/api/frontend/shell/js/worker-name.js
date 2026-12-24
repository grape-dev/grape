(function (global) {
  function unnamedWorker() {
    if (typeof I18N !== 'undefined' && I18N && typeof I18N.t === 'function') {
      return I18N.t('common.unnamed_worker');
    }
    return '未命名设备';
  }
  function workerDisplayName(wk) {
    var n = (wk && wk.name) || '';
    if (String(n).trim()) return String(n).trim();
    return unnamedWorker();
  }
  function engineDisplayName(rt) {
    var en = (rt && (rt.display_name || rt.engine_name || rt.name || rt.instance_name)) || '';
    en = String(en).trim();
    var wn = (rt && rt.worker_name) || '';
    wn = String(wn).trim();
    var wd = wn || unnamedWorker();
    return en ? en + '（' + wd + '）' : wd;
  }
  global.workerDisplayName = workerDisplayName;
  global.engineDisplayName = engineDisplayName;
  if (typeof window !== 'undefined') {
    window.workerDisplayName = workerDisplayName;
    window.engineDisplayName = engineDisplayName;
  }
})(typeof window !== 'undefined' ? window : globalThis);
