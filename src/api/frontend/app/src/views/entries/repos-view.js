import { createApp } from 'vue'
import ReposView from '../ReposView.vue'
import SettingsView from '../SettingsView.vue'


let _app = null
let _root = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return null
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(ReposView, props || {})
  _root = _app.mount(el)
  return _app
}
let _lastVm = null

function mountAndGetVm(props) {
  mount(props)
  _lastVm = _root || null
  return _app
}

window.renderRepoSelection = function (repos) {
  mountAndGetVm({ initialRepos: repos || [] })
}

window.renderRepos = function () {
  mountAndGetVm({})
}

window.renderSettings = function (tab) {
  mountSettings(tab)
}

window.switchSidebarTab = function (tab) {
  if (tab === 'templates' && _lastVm && typeof _lastVm.showTemplatesTab === 'function') {
    _lastVm.showTemplatesTab()
    return
  }
  mountAndGetVm({ initialTabName: tab })
}

window.selectRepo = function (fullName, owner, name, repoKey) {
  const orgMap = (globalThis.window && globalThis.window._managedRepoOrgMap) || {}
  const orgId = orgMap[repoKey] || orgMap[fullName] || ''
  const state = { fullName, owner, name, repoKey: repoKey || '' }
  if (orgId) state.orgId = orgId
  sessionStorage.setItem('currentRepo', JSON.stringify(state))
  if (window.app && typeof window.app.syncAppPath === 'function') {
    window.app.syncAppPath(owner, name)
  }
  const sidebar = document.getElementById('sidebar')
  const mainView = document.getElementById('mainView')
  const tb = document.getElementById('tb')
  const title = document.getElementById('pageTitle')
  if (mainView) {
    mainView.style.position = ''
    mainView.style.inset = ''
    mainView.style.zIndex = ''
    mainView.style.display = 'flex'
  }
  if (sidebar) sidebar.style.display = 'flex'
  if (tb) tb.style.display = 'flex'
  if (title) title.textContent = globalThis.I18N.t('app.nav.dashboard')
  const showChat = () => globalThis.app.nav('chat')
  const ready = (globalThis.app && typeof globalThis.app.initSidebarRepos === 'function')
    ? globalThis.app.initSidebarRepos()
    : null
  if (ready && typeof ready.then === 'function') {
    ready.then(showChat).catch(function (e) {
      if (globalThis.console && typeof globalThis.console.warn === 'function') {
        globalThis.console.warn('[selectRepo] initSidebarRepos failed:', e)
      }
      showChat()
    })
  } else showChat()
}

window.platformIcon = function (provider, size) {
  if (_lastVm && typeof _lastVm.platformIcon === 'function')
    return _lastVm.platformIcon(provider, size)
  return window.platformIconFallback(provider, size)
}

window.platformIconFallback = function (provider, size) {
  return window.platformIcon(provider, size)
}

window.openCreateRepoModal = function () {
  if (_lastVm && typeof _lastVm.openCreateModal === 'function') _lastVm.openCreateModal()
}


let _sapp = null
function mountSettings(tab) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_sapp) _sapp.unmount()
  if (_app) {
    _app.unmount()
    _app = null
    _lastVm = null
  }
  _sapp = createApp(SettingsView, { initialTab: tab })
  _sapp.mount(el)
}
