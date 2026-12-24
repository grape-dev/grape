import { createAdminApi, globalWorkersEndpoints } from './useAdminApi.js'

export { ADMIN_TOKEN_KEY, adminToken, humanizeAdminError, apiErrorPayload } from './useAdminApi.js'

export function useGlobalWorkersApi({ tr }) {
  const { api, humanizeErrorText } = createAdminApi(tr)
  const endpoints = globalWorkersEndpoints(api)
  return { api, humanizeErrorText, endpoints }
}