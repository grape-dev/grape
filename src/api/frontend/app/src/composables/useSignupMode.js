import { computed, ref } from 'vue'
import { normalizeSignupMode, reconcileSignupMode } from '../lib/signup-mode.js'

export function useSignupMode() {
  const signupMode = ref(normalizeSignupMode(window.__SIGNUP_MODE__))
  const signupClosed = computed(
    () => signupMode.value === 'closed' || signupMode.value === 'unknown'
  )
  function applySignupMode(mode) {
    signupMode.value = normalizeSignupMode(mode)
  }
  function reconcile(api, onProviders) {
    reconcileSignupMode(api, applySignupMode, onProviders)
  }
  return { signupMode, signupClosed, applySignupMode, reconcileSignupMode: reconcile }
}
