const G = globalThis
const API = () => G.API

const state = { loaded: false, promise: null, metas: [], dot: {}, icon: {} }

export function loadEngineMeta() {
  if (state.loaded) return Promise.resolve()
  if (state.promise) return state.promise
  state.promise = API()
    .get('/engines/meta')
    .then(function (d) {
      const metas = (d && d.engines) || []
      state.metas = metas
      state.dot = {}
      state.icon = {}
      metas.forEach(function (m) {
        state.dot[m.canonical] = (m.display && m.display.dot_color) || ''
        state.icon[m.page_type || m.canonical] = (m.display && m.display.icon) || ''
      })
      state.loaded = true
    })
    .catch(function () {
      state.promise = null
    })
  return state.promise
}

export function engineMetas() {
  return state.metas
}

export function engineTypeOf(name) {
  const l = (name || '').toLowerCase()
  if (!l) return ''
  for (let i = 0; i < state.metas.length; i++) {
    if (l.includes(state.metas[i].canonical)) return state.metas[i].canonical
  }
  for (let i = 0; i < state.metas.length; i++) {
    const aliases = state.metas[i].aliases || []
    for (let j = 0; j < aliases.length; j++) {
      if (l.includes(aliases[j])) return state.metas[i].canonical
    }
  }
  return ''
}

export function engineDotOf(name) {
  return state.dot[engineTypeOf(name)] || ''
}

export function engineWatermark(pageType) {
  return state.icon[pageType || ''] || ''
}
