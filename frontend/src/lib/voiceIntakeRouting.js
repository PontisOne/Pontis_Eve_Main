import { isVoiceIntakeCompleteStatus } from "./onboardingStorage";

const JOBS_VISIBILITY_DEBUG =
  import.meta.env.DEV || import.meta.env.VITE_DEBUG_JOBS_VISIBILITY === "true";

export function getVoiceIntakeCenterView(voiceIntakeResume) {
  const currentQuestion = voiceIntakeResume?.current_question || "";
  const isInProgress =
    voiceIntakeResume?.status === "in_progress" &&
    Boolean(voiceIntakeResume?.has_open_question) &&
    Boolean(currentQuestion);

  const result = isInProgress
    ? "chat"
    : isVoiceIntakeCompleteStatus(voiceIntakeResume?.status)
      ? "swipe"
      : null;
  if (JOBS_VISIBILITY_DEBUG) {
    console.debug("[jobs-visibility] getVoiceIntakeCenterView", {
      voice_intake_status: voiceIntakeResume?.status || null,
      result,
    });
  }
  return result;
}
