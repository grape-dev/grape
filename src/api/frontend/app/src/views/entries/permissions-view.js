import { createApp } from 'vue'
import PermissionsView from '../PermissionsView.vue'

// Shell contract: app.js nav('permissions', 'org|personal') → renderPermissions(param)
let _app = null
function mount(tab) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) { /* ignore */ } _app = null }
  el.innerHTML = ''
  _app = createApp(PermissionsView, { initialTab: tab === 'personal' ? 'personal' : 'org' })
  _app.mount(el)
}
window.renderPermissions = function (tab) { mount(tab) }