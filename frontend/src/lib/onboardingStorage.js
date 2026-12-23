// Simple, resilient localStorage wrapper for onboarding progress.
// File objects can't be serialized, so we only persist metadata + parsed profile.

const KEY = "eve_onboarding_v1";

const DEFAULT_STATE = {
  step: 1,
  countryCode: "US",
  phoneDigits: "",
  resumeMeta: null, // { name, size }
  certsMeta: [], // [{ name, size }]
  parsedProfile: null, // full backend response
  resumeProcessingStatus: null,
  candidateId: null, // UUID from the Dashboard candidate record
  candidateToken: null, // signed backend-issued candidate session token
  googleRegistrationToken: null, // short-lived credential for atomic Google registration
  newlyOnboarded: false,
  isFirstTime: false,
  welcomeSeen: false,
  jobSearchStatus: null,
  transcription: false,
  muted: false,
  voiceElapsedMs: 0, // how long the candidate stayed on the voice-intake step
  voiceIntakeCompleted: false,
  voiceIntakeProgress: 0, // last answered question index (0 = not started)
  voicePausePending: false,
  isOpenToMatches: true,
  authenticated: false,
  profile: null, // { name, email, picture, google_id }
  applicationContext: null,
};

export function loadOnboardingState() {
  try {
    const raw = localStorage.getItem(KEY);
    if (!raw) return { ...DEFAULT_STATE };
    const parsed = JSON.parse(raw);
    return { ...DEFAULT_STATE, ...parsed };
  } catch {
    return { ...DEFAULT_STATE };
  }
}

export function saveOnboardingState(state) {
  try {
    // Only persist serializable slice
    const slim = {
      step: state.step,
      countryCode: state.countryCode,
      phoneDigits: state.phoneDigits,
      resumeMeta: state.resumeMeta,
      certsMeta: state.certsMeta,
      parsedProfile: state.parsedProfile,
      resumeProcessingStatus: state.resumeProcessingStatus ?? null,
      candidateId: state.candidateId ?? null,
      candidateToken: state.candidateToken ?? null,
      googleRegistrationToken: state.googleRegistrationToken ?? null,
      newlyOnboarded: state.newlyOnboarded ?? false,
      isFirstTime: state.isFirstTime ?? false,
      welcomeSeen: state.welcomeSeen ?? false,
      jobSearchStatus: state.jobSearchStatus ?? null,
      transcription: state.transcription,
      muted: state.muted,
      voiceElapsedMs: state.voiceElapsedMs,
      voiceIntakeCompleted: state.voiceIntakeCompleted ?? false,
      voiceIntakeProgress: state.voiceIntakeProgress ?? 0,
      voicePausePending: state.voicePausePending ?? false,
      isOpenToMatches: state.isOpenToMatches ?? true,
      authenticated: state.authenticated ?? false,
      profile: state.profile ?? null,
      applicationContext: state.applicationContext ?? null,
      activeTab: state.activeTab ?? null,
    };
    localStorage.setItem(KEY, JSON.stringify(slim));
  } catch {
    // Quota / private mode — ignore silently
  }
}

export function clearOnboardingState() {
  try {
    localStorage.removeItem(KEY);
  } catch {
    // ignore
  }
}

export function isVoiceIntakeCompleteStatus(status) {
  const normalized = String(status || "").toLowerCase();
  // Accept the backend's success variants so onboarding never falls through to dashboard.
  return ["completed", "complete", "done", "finished", "duplicate"].includes(normalized);
}

/**
 * When restoring, clamp the step to something we can actually resume:
 * - If no parsedProfile yet → user must re-upload their resume, so cap at 2.
 * - If parsedProfile exists → user can resume anywhere from 3 onward.
 */
export function resumableStep(state) {
  const step = state?.step || 1;
  if (state?.parsedProfile || state?.resumeProcessingStatus) return Math.max(2, step);
  return Math.min(step, 2);
}
