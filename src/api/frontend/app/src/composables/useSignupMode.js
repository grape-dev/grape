import { computed, ref } from 'vue'
import { signupNoticeKeys, reconcileSignupMode, applySignupModeAttribute } from '../lib/signup-mode.js'

export function useSignupMode() {
  const signupMode = ref(applySignupModeAttribute(window.__SIGNUP_MODE__))
  const signupClosed = computed(
    () => signupMode.value === 'closed' || signupMode.value === 'unknown'
  )
  const noticeKeys = computed(() => signupNoticeKeys(signupMode.value))
  const signupNoticeTitleKey = computed(() => noticeKeys.value.titleKey)
  const signupNoticeKey = computed(() => noticeKeys.value.key)
  function applySignupMode(mode) {
    signupMode.value = applySignupModeAttribute(mode)
  }
  function reconcile(api, onProviders) {
    reconcileSignupMode(api, applySignupMode, onProviders)
  }
  return { signupMode, signupClosed, signupNoticeTitleKey, signupNoticeKey, applySignupMode, reconcileSignupMode: reconcile }
}
