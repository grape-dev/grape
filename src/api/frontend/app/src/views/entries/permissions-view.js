import { createApp } from 'vue'
import OrganizationPermissions from '../OrganizationPermissions.vue'
import PersonalPermissions from '../PersonalPermissions.vue'

let _app = null
function mount(tab) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) { /* ignore */ } _app = null }
  el.innerHTML = ''
  const personal = tab === 'personal'
  _app = createApp(personal ? PersonalPermissions : OrganizationPermissions, { initialTab: personal ? 'personal' : 'org' })
  _app.mount(el)
}
window.renderPermissions = function (tab) { mount(tab === 'personal' ? 'personal' : 'org') }