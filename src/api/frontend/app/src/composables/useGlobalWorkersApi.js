// Global Workers 页的 API 组合式入口。
//
// 页面仍按原来的 `api(path, opts)` 形式调用；路径/参数不变，只是底层实现
// 与错误映射收敛到 useAdminApi.js（与 DevBox 等页面共享同一份错误口径）。
import { createAdminApi, globalWorkersEndpoints } from './useAdminApi.js'

export { ADMIN_TOKEN_KEY, adminToken, humanizeAdminError, apiErrorPayload } from './useAdminApi.js'

export function useGlobalWorkersApi({ tr }) {
  const { api, humanizeErrorText } = createAdminApi(tr)
  const endpoints = globalWorkersEndpoints(api)
  return { api, humanizeErrorText, endpoints }
}