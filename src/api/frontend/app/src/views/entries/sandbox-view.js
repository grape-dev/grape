;(function () {
  ;['bridge.css', 'ag-ui.css'].forEach(function (f) {
    var link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = '/static-vue/assets/' + f + '?v=a1997810'
    document.head.appendChild(link)
  })
})()
import { createApp } from 'vue'
import SandboxView from '../SandboxView.vue'

let _app = null

const sbxHandle = {
  get _isAlive() {
    return !!_app && !!document.querySelector('.apple-card')
  },
  unmount() {
    if (_app) {
      try {
        _app.unmount()
      } catch (e) {
      }
    }
    _app = null
    window._sandboxVueApp = null
  },
}

window.renderSandbox = function () {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) {
    try {
      _app.unmount()
    } catch (e) {
    }
  }
  el.innerHTML = ''
  _app = createApp(SandboxView)
  _app.mount(el)
  window._sandboxVueApp = sbxHandle
}
