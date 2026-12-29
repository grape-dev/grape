import { computed, ref } from 'vue'
import { normalizeSignupMode, signupNoticeKeys, reconcileSignupMode } from '../lib/signup-mode.js'

export function useSignupMode() {
  const signupMode = ref(normalizeSignupMode(window.__SIGNUP_MODE__))
  const signupClosed = computed(
    () => signupMode.value === 'closed' || signupMode.value === 'unknown'
  )
  const noticeKeys = computed(() => signupNoticeKeys(signupMode.value))
  const signupNoticeTitleKey = computed(() => noticeKeys.value.titleKey)
  const signupNoticeKey = computed(() => noticeKeys.value.key)
  function applySignupMode(mode) {
    signupMode.value = normalizeSignupMode(mode)
  }
  function reconcile(api, onProviders) {
    reconcileSignupMode(api, applySignupMode, onProviders)
  }
  return { signupMode, signupClosed, signupNoticeTitleKey, signupNoticeKey, applySignupMode, reconcileSignupMode: reconcile }
}
