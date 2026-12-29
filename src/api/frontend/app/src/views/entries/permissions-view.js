import { createApp } from 'vue'
import OrganizationPermissions from '../OrganizationPermissions.vue'

let _app = null
function mount() {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) { /* ignore */ } _app = null }
  el.innerHTML = ''
  _app = createApp(OrganizationPermissions, { initialTab: 'org' })
  _app.mount(el)
}
window.renderPermissions = function () {
  mount()
}