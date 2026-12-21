/**
 * VoiceIntake — Step 4 of Eve onboarding.
 * Connects to Vapi, collects candidate voice intake, sends transcript to backend.
 */
import React from "react";
import axios from "axios";
import { motion } from "framer-motion";
import { Mic, MicOff, Radio, PhoneOff, RotateCcw } from "lucide-react";
import { toast } from "sonner";
import useVapi, { VAPI_STATES, buildTranscriptText, transcriptRevision } from "../../hooks/useVapi";
import { loadOnboardingState, saveOnboardingState, isVoiceIntakeCompleteStatus } from "../../lib/onboardingStorage";

export const VOICE_MINIMUM_DURATION_MS = 60_000;
import { API } from "../../lib/apiConfig";

const PUBLIC_KEY = import.meta.env.VITE_VAPI_PUBLIC_KEY;
const ASSISTANT_ID =
  import.meta.env.VITE_EVE_VAPI_ASSISTANT_ID;

// Resume parsing creates the candidate before this step and returns its ID in
// the parsed profile.  During the first onboarding render, React state can
// briefly lag that response, so retain the profile ID as the authoritative
// fallback.  Existing candidates continue to use the explicit prop.
export function resolveVoiceIntakeCandidateId(candidateId, candidateProfile) {
  return candidateId || candidateProfile?.candidate_id || candidateProfile?.candidateId || candidateProfile?.id || "";
}

export function isSuccessfulVoiceIntakeResponse(status) {
  return isVoiceIntakeCompleteStatus(status) || String(status || "").toLowerCase() === "in_progress";
}

export function canPersistVoiceProgress({ terminal, generation, currentGeneration }) {
  return !terminal && generation === currentGeneration;
}

export function buildVoiceIntakeAssistantOverrides({ firstName, candidateId, candidateProfile }) {
  const p = candidateProfile || {};
  const resolvedCandidateId = resolveVoiceIntakeCandidateId(candidateId, p);
  const mostRecentExp = Array.isArray(p.experience) && p.experience.length > 0 ? p.experience[0] : null;
  const skills = Array.isArray(p.keySkills) && p.keySkills.length > 0
    ? p.keySkills.slice(0, 15).join(", ")
    : (Array.isArray(p.skills) && p.skills.length > 0 ? p.skills.slice(0, 15).join(", ") : "");
  const workExp = Array.isArray(p.experience) && p.experience.length > 0
    ? p.experience.slice(0, 5).map((e) => `${e.title || ""} at ${e.company || ""}${e.dates ? " (" + e.dates + ")" : ""}`).join("; ")
    : "";
  const education = Array.isArray(p.education) && p.education.length > 0
    ? p.education.slice(0, 3).map((e) => `${e.degree || ""} at ${e.institution || ""}`).join("; ")
    : "";
  const preferredRoles = Array.isArray(p.preferred_roles) && p.preferred_roles.length > 0
    ? p.preferred_roles.join(", ") : "";
  const employmentTypes = Array.isArray(p.employment_types) && p.employment_types.length > 0
    ? p.employment_types.join(", ") : "";
  const certifications = Array.isArray(p.certifications) ? p.certifications : [];
  const projects = Array.isArray(p.projects) ? p.projects : [];
  const hobbies = Array.isArray(p.hobbies) ? p.hobbies : [];
  const vir = p.voice_intake_resume || {};
  const eveAi = p.eve_ai || {};

  // Build structured intake context for LLM — no hardcoded question numbers
  const completedTopics = (vir.known_topics || []).join(", ");
  const missingTopics = (vir.missing_topics || []).join(", ");
  const completedQA = Array.isArray(vir.completed_turns) && vir.completed_turns.length > 0
    ? vir.completed_turns.map((t) => `Q: ${t.question} A: ${t.answer}`).join(" | ")
    : "";
  const currentQuestion = vir.current_question || vir.next_question || "";
  const isResume = vir.status === "in_progress" && Boolean(currentQuestion);

  const overrides = {
    variableValues: {
      candidate_name: p.display_name || p.name || firstName || "",
      candidate_id: resolvedCandidateId,
      candidate_email: p.email || "",
      candidate_phone: p.phone || "",
      candidate_location: p.location || "",
      experience_years: p.experience_years != null ? String(p.experience_years) : "",
      current_role: p.current_role || p.headline || "",
      current_company: p.current_company || mostRecentExp?.company || "",
      skills,
      work_experience: workExp,
      education,
      preferred_roles: preferredRoles,
      salary_expectation: p.salary_expectation || "",
      notice_period: p.notice_period || "",
      availability: p.availability || "",
      work_type: employmentTypes,
      candidate_bio: p.bio || "",
      certifications,
      projects,
      additional_information: p.additional_information || "",
      hobbies,
      employment_types: employmentTypes,
      job_search_status: p.job_search_status || "",
      willing_to_relocate: p.willing_to_relocate ?? "",
      voice_intake_status: vir.status || "",
      voice_intake_completed_topics: completedTopics,
      voice_intake_missing_topics: missingTopics,
      voice_intake_answers: completedQA,
      voice_intake_current_question: currentQuestion,
      career_gap_detected: p.career_gap_detected === true,
      career_gap_start: p.career_gap_start || "",
      career_gap_end: p.career_gap_end || "",
      career_gap_context: p.career_gap_context || "",
      // Prompt-first context for the Vapi assistant prompt.
      resumeText: eveAi.resume_text || "",
      linkedinText: eveAi.linkedin_text || "",
      resumeNotes: eveAi.resume_notes || "",
      alreadyCovered: eveAi.already_covered || "",
      returningCaller: isResume || isVoiceIntakeCompleteStatus(vir.status) ? "yes" : "no",
    },
    metadata: {
      candidateId: resolvedCandidateId,
      source: "eve_candidate_voice_intake",
    },
  };

  // A fresh call uses the assistant's own opening from the Vapi prompt, which
  // already has the resume. Only returning callers get a short welcome back;
  // the prompt's alreadyCovered context stops Eve repeating earlier answers.
  const returningName = (p.display_name || p.name) ? (p.display_name || p.name).split(" ")[0] : (firstName || "");
  if (isResume) {
    overrides.firstMessage =
      `Welcome back${returningName ? `, ${returningName}` : ""}. Let's pick up where we left off. ${currentQuestion}`;
  } else if (isVoiceIntakeCompleteStatus(vir.status)) {
    overrides.firstMessage = `Welcome back${returningName ? `, ${returningName}` : ""}. How can I help you improve your profile?`;
  }

  return overrides;
}

/* ---- Visual ring ---- */
function VoiceRing({ state }) {
  const active = state === VAPI_STATES.LISTENING || state === VAPI_STATES.SPEAKING;
  const ringColor = active ? "rgba(45,212,191,0.28)" : "rgba(154,154,152,0.20)";
  const coreGradient = active
    ? "linear-gradient(135deg, #5EEAD4 0%, #2DD4BF 60%, #14B8A6 100%)"
    : "linear-gradient(135deg, #B5B5B3 0%, #9A9A98 100%)";

  return (
    <div className="relative w-44 h-44 flex items-center justify-center">
      {[0, 1, 2].map((i) => (
        <div
          key={i}
          className="absolute w-32 h-32 rounded-full"
          style={{
            background: ringColor,
            animation: active
              ? `pulse-ring 2.6s cubic-bezier(0.4,0,0.6,1) ${i * 0.85}s infinite`
              : "none",
          }}
        />
      ))}
      <div
        className="relative w-24 h-24 rounded-full flex items-center justify-center shadow-[0_10px_30px_rgba(20,184,166,0.25)]"
        style={{ background: coreGradient }}
        data-testid="voice-visualizer-core"
      >
        {state === VAPI_STATES.SPEAKING ? (
          <Radio className="w-8 h-8 text-white" strokeWidth={1.75} />
        ) : state === VAPI_STATES.CONNECTING ? (
          <div className="w-6 h-6 border-2 border-white border-t-transparent rounded-full animate-spin" />
        ) : (
          <Mic className="w-8 h-8 text-white" strokeWidth={1.75} />
        )}
      </div>
    </div>
  );
}

/* ---- Status label ---- */
const STATE_LABELS = {
  [VAPI_STATES.IDLE]: "Ready to start",
  [VAPI_STATES.CONNECTING]: "Connecting…",
  [VAPI_STATES.LISTENING]: "Listening",
  [VAPI_STATES.SPEAKING]: "Eve is speaking",
  [VAPI_STATES.PROCESSING]: "Processing your intake…",
  [VAPI_STATES.COMPLETED]: "Voice intake complete",
  [VAPI_STATES.ERROR]: "Something went wrong",
};

const NOT_CONFIGURED_MSG = "Voice intake is not configured. Please contact support.";
const VOICE_TIMING_KEY = "eve_voice_intake_timing";
const VOICE_FINAL_SUBMISSION_TIMEOUT_MS = 60_000;

function newVoiceRequestId() {
  return globalThis.crypto?.randomUUID?.() || `voice-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

/**
 * Send the newest unsaved progress snapshot while the page is unloading
 * (refresh, tab close). Axios requests are cancelled on unload; a keepalive
 * fetch is allowed to finish, so the candidate's last answer is saved and a
 * resumed call starts from the newest open question.
 */
export function sendVoiceProgressOnUnload({ payload, requestId }) {
  if (typeof fetch !== "function") return false;
  try {
    const token = loadOnboardingState().candidateToken;
    fetch(`${API}/voice/candidate-intake/progress`, {
      method: "POST",
      keepalive: true,
      credentials: "include",
      headers: {
        "Content-Type": "application/json",
        "X-Request-ID": requestId,
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify(payload),
    }).catch(() => {});
    return true;
  } catch (_) {
    // A keepalive body over the browser limit throws synchronously; the
    // earlier snapshots and Vapi's end-of-call report still cover the call.
    return false;
  }
}

function recordVoiceTiming(update) {
  try {
    const prior = JSON.parse(sessionStorage.getItem(VOICE_TIMING_KEY) || "{}");
    sessionStorage.setItem(VOICE_TIMING_KEY, JSON.stringify({ ...prior, ...update }));
  } catch (_) {
    // Timing is diagnostic only; storage restrictions must not affect intake.
  }
}

export default function VoiceIntake({ firstName, candidateId, onComplete, onPause, candidateProfile, autoStart = false, unrestrictedEndCall = false }) {
  const [showTranscript, setShowTranscript] = React.useState(true);
  const [submitting, setSubmitting] = React.useState(false);
  const [retryCount, setRetryCount] = React.useState(0);
  const [profileFetchError, setProfileFetchError] = React.useState(null);
  const profileFetchRef = React.useRef(null);
  const startInFlightRef = React.useRef(false);
  const progressTimerRef = React.useRef(null);
  const progressGenerationRef = React.useRef(0);
  const terminalRef = React.useRef(false);
  const terminalRequestIdRef = React.useRef(null);
  const finalSubmissionStartedRef = React.useRef(false);
  const terminalTimerRef = React.useRef(null);
  const transcriptRef = React.useRef([]);
  const progressRequestRef = React.useRef({ active: false, pending: null, controller: null });
  const progressFlushRef = React.useRef(null);
  const unmountedRef = React.useRef(false);
  const voiceCallStartedAtRef = React.useRef(null);
  const manualEndRequestedRef = React.useRef(false);
  const autoStartTriggeredRef = React.useRef(false);
  const [voiceElapsedMs, setVoiceElapsedMs] = React.useState(0);
  const resolvedCandidateId = resolveVoiceIntakeCandidateId(candidateId, candidateProfile);

  // Vapi can deliver the final transcript message just after call-end. Keep
  // the latest transcript available to terminal finalization instead of
  // freezing the first processing render's snapshot.
  // Persist progress (number of candidate turns answered) so it survives refresh/logout
  const persistProgress = React.useCallback((turns) => {
    const candidateTurns = turns.filter((t) => t.role === "user" && t.final !== false).length;
    const s = loadOnboardingState();
    if (candidateTurns > (s.voiceIntakeProgress ?? 0)) {
      saveOnboardingState({ ...s, voiceIntakeProgress: candidateTurns });
    }
  }, []);

  const assistantOverrides = React.useMemo(
    () => buildVoiceIntakeAssistantOverrides({ firstName, candidateId: resolvedCandidateId, candidateProfile }),
    [firstName, resolvedCandidateId, candidateProfile]
  );

  const { callState, transcript, error, terminationReason, startCall, stopCall, resetCall, isMuted, toggleMute, callId } = useVapi({
    publicKey: PUBLIC_KEY,
    assistantId: ASSISTANT_ID,
    assistantOverrides,
  });

  const startWithFreshProfile = React.useCallback(async () => {
    if (startInFlightRef.current || !resolvedCandidateId) return;
    startInFlightRef.current = true;
    setProfileFetchError(null);
    try {
      const token = loadOnboardingState().candidateToken;
      if (!profileFetchRef.current) {
        profileFetchRef.current = axios.get(`${API}/candidate/${resolvedCandidateId}/profile`, {
          withCredentials: true,
          headers: token ? { Authorization: `Bearer ${token}` } : {},
        }).finally(() => { profileFetchRef.current = null; });
      }
      const response = await profileFetchRef.current;
      const freshProfile = response?.data || {};
      const freshId = resolveVoiceIntakeCandidateId(null, freshProfile);
      if (freshId && freshId !== resolvedCandidateId) {
        throw new Error("The candidate profile could not be verified. Please try again.");
      }
      const mergedProfile = {
        ...candidateProfile,
        ...freshProfile,
        candidate_id: resolvedCandidateId,
        voice_intake_resume: freshProfile.voice_intake_resume || candidateProfile?.voice_intake_resume,
      };
      const freshOverrides = buildVoiceIntakeAssistantOverrides({
        firstName,
        candidateId: resolvedCandidateId,
        candidateProfile: mergedProfile,
      });
      await startCall(freshOverrides);
    } catch (err) {
      setProfileFetchError(err?.response?.data?.detail || err?.message || "Couldn't load your latest profile. Please try again.");
    } finally {
      startInFlightRef.current = false;
    }
  }, [candidateProfile, firstName, resolvedCandidateId, startCall]);

  transcriptRef.current = transcript;

  const flushProgress = React.useCallback(() => {
    const progressRequest = progressRequestRef.current;
    if (
      progressRequest.active ||
      !progressRequest.pending ||
      terminalRef.current ||
      finalSubmissionStartedRef.current ||
      unmountedRef.current
    ) return;

    const { payload, requestId } = progressRequest.pending;
    progressRequest.pending = null;
    progressRequest.active = true;
    progressRequest.controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    axios.post(`${API}/voice/candidate-intake/progress`, payload, {
      headers: { "X-Request-ID": requestId },
      __eveSilentError: true,
      ...(progressRequest.controller ? { signal: progressRequest.controller.signal } : {}),
    })
      .catch(() => {})
      .finally(() => {
        progressRequest.active = false;
        progressRequest.controller = null;
        if (!unmountedRef.current && !terminalRef.current && !finalSubmissionStartedRef.current) {
          progressFlushRef.current?.();
        }
      });
  }, []);

  progressFlushRef.current = flushProgress;

  // A refresh or closed tab cancels the debounce timer and any queued
  // snapshot, which may hold the candidate's last answer. Send it now.
  React.useEffect(() => {
    const flushOnPageHide = () => {
      const pending = progressRequestRef.current.pending;
      if (!pending || terminalRef.current || finalSubmissionStartedRef.current) return;
      progressRequestRef.current.pending = null;
      if (progressTimerRef.current) clearTimeout(progressTimerRef.current);
      progressTimerRef.current = null;
      sendVoiceProgressOnUnload(pending);
    };
    window.addEventListener("pagehide", flushOnPageHide);
    return () => window.removeEventListener("pagehide", flushOnPageHide);
  }, []);

  React.useEffect(() => () => {
    unmountedRef.current = true;
    if (progressTimerRef.current) clearTimeout(progressTimerRef.current);
    progressTimerRef.current = null;
    progressRequestRef.current.pending = null;
    progressRequestRef.current.controller?.abort();
  }, []);

  // Persist progress whenever transcript grows
  React.useEffect(() => {
    if (terminalRef.current) return undefined;
    if (transcript.length > 0) persistProgress(transcript);
    if (!resolvedCandidateId || transcript.length === 0) return undefined;

    if (progressTimerRef.current) {
      clearTimeout(progressTimerRef.current);
    }

    progressRequestRef.current.pending = {
      payload: {
        transcript: buildTranscriptText(transcript),
        voice_notes: transcript.map((turn) => ({
          role: turn.role,
          text: turn.text,
          final: turn.final !== false,
        })),
        candidate_id: resolvedCandidateId,
        vapi_call_id: callId.current || null,
        transcript_revision: String(transcriptRevision(transcript)),
        termination_reason: null,
      },
      requestId: newVoiceRequestId(),
    };
    // A progress snapshot is its own request, so do not share its correlation
    // ID with another snapshot or with terminal finalization.
    const generation = progressGenerationRef.current;
    progressTimerRef.current = setTimeout(() => {
      progressTimerRef.current = null;
      if (!canPersistVoiceProgress({
        terminal: terminalRef.current,
        generation,
        currentGeneration: progressGenerationRef.current,
      })) {
        progressRequestRef.current.pending = null;
        return;
      }
      progressFlushRef.current?.();
    }, 900);

    return () => {
      if (progressTimerRef.current) {
        clearTimeout(progressTimerRef.current);
        progressTimerRef.current = null;
      }
    };
  }, [transcript, persistProgress, resolvedCandidateId, callId]);

  // When Vapi signals processing, submit transcript to backend
  React.useEffect(() => {
    if (callState !== VAPI_STATES.PROCESSING && callState !== VAPI_STATES.ERROR) return;
    if (submitting || finalSubmissionStartedRef.current) return;

    const elapsed = voiceCallStartedAtRef.current
      ? Date.now() - voiceCallStartedAtRef.current
      : 0;
    if (elapsed < VOICE_MINIMUM_DURATION_MS) {
      toast.info("Please continue the voice intake for at least one minute.");
      resetCall?.();
      voiceCallStartedAtRef.current = null;
      setVoiceElapsedMs(0);
      return;
    }

    console.info("[voice-intake] terminal state observed", {
      callState,
      transcriptLength: transcriptRef.current.length,
      terminationReason,
    });

    // Invalidate both pending timers and callbacks that were already queued
    // before the terminal VAPI state was observed.
    terminalRef.current = true;
    progressGenerationRef.current += 1;
    progressRequestRef.current.pending = null;
    progressRequestRef.current.controller?.abort();
    const terminalRequestId = terminalRequestIdRef.current || newVoiceRequestId();
    terminalRequestIdRef.current = terminalRequestId;
    recordVoiceTiming({
      vapi_call_id: callId.current || null,
      request_id: terminalRequestId,
      transcript_revision: String(transcriptRevision(transcript)),
      call_end_at_ms: performance.now(),
    });

    const finalizeCall = async () => {
      const finalTranscript = transcriptRef.current;
      // The transcript effect schedules a best-effort snapshot save.  Cancel
      // that snapshot before the terminal save so an older progress payload
      // cannot overwrite the answered/current-question state while we route
      // into the dashboard.
      if (progressTimerRef.current) {
        clearTimeout(progressTimerRef.current);
        progressTimerRef.current = null;
      }
      if (!resolvedCandidateId || finalTranscript.length === 0) {
        toast.info("Your voice intake was interrupted. You can resume it when you’re ready.");
        onPause?.();
        if (callState !== VAPI_STATES.ERROR) resetCall?.();
        return;
      }

      try {
        await axios.post(`${API}/voice/candidate-intake/progress`, {
          transcript: buildTranscriptText(finalTranscript),
          voice_notes: finalTranscript.map((turn) => ({
            role: turn.role,
            text: turn.text,
            final: turn.final !== false,
          })),
          candidate_id: resolvedCandidateId,
          vapi_call_id: callId.current || null,
          transcript_revision: String(transcriptRevision(finalTranscript)),
          termination_reason: terminationReason || "disconnect",
        }, {
          headers: { "X-Request-ID": terminalRequestId },
          __eveSilentError: true,
        });
      } catch (err) {
        console.warn("[voice-intake] interrupted-state save failed");
      }

      toast.info("Your voice intake was interrupted. You can resume it when you’re ready.");
      onPause?.();
      if (callState !== VAPI_STATES.ERROR) resetCall?.();
    };

    if (callState === VAPI_STATES.PROCESSING || callState === VAPI_STATES.ERROR) {
      terminalTimerRef.current = setTimeout(() => {
        const settledTranscript = transcriptRef.current;
        const hasCandidateSpeech = settledTranscript.some((t) => t.role === "user" && t.text?.trim());
        console.info("[voice-intake] terminal transcript settled", {
          callState,
          transcriptLength: settledTranscript.length,
          hasCandidateSpeech,
        });
        if (!manualEndRequestedRef.current || !hasCandidateSpeech) {
          finalizeCall();
          return;
        }
        // Re-enter this effect's terminal path with the settled transcript.
        // The ref is authoritative because Vapi may emit the final message
        // after call-end without changing callState.
        const transcriptText = buildTranscriptText(settledTranscript);
        if (!transcriptText.trim()) {
          toast.info("We didn’t capture any responses. Please try the voice intake again.");
          resetCall?.();
          return;
        }
        finalSubmissionStartedRef.current = true;
        setSubmitting(true);
        console.info("[voice-intake] submitting final intake", {
          transcriptLength: settledTranscript.length,
          requestId: terminalRequestId,
        });
        if (progressTimerRef.current) clearTimeout(progressTimerRef.current);
        progressTimerRef.current = null;
        axios.post(`${API}/voice/candidate-intake`, {
          transcript: transcriptText,
          voice_notes: settledTranscript.map((t) => ({ role: t.role, text: t.text })),
          candidate_id: resolvedCandidateId,
          vapi_call_id: callId.current || null,
          termination_reason: terminationReason || "disconnect",
          transcript_revision: String(transcriptRevision(settledTranscript)),
        }, {
          headers: { "X-Request-ID": terminalRequestId },
          timeout: VOICE_FINAL_SUBMISSION_TIMEOUT_MS,
        })
          .then((res) => {
            recordVoiceTiming({ response_at_ms: performance.now(), outcome: "success" });
            if (isVoiceIntakeCompleteStatus(res.data?.status)) onComplete(res.data);
            else {
              toast.info("Your intake is saved and can be resumed from here.");
              onPause?.({ ...res.data, candidateInitiated: true });
              resetCall?.();
            }
          })
          .catch(() => {
            recordVoiceTiming({ response_at_ms: performance.now(), outcome: "error" });
            toast.error("Couldn't save your voice intake — your profile is still intact.");
            resetCall?.();
          })
          .finally(() => setSubmitting(false));
      }, 1000);
      return () => {
        if (terminalTimerRef.current) clearTimeout(terminalTimerRef.current);
        terminalTimerRef.current = null;
      };
    }

    const finalTranscript = transcriptRef.current;
    const hasCandidateSpeech = finalTranscript.some((t) => t.role === "user" && t.text?.trim());
    if (!hasCandidateSpeech) {
      // The candidate hung up before answering, so persist Eve's last question
      // and the interrupted state before we navigate back to chat.
      finalizeCall();
      return;
    }

    const transcriptText = buildTranscriptText(finalTranscript);
    if (!transcriptText.trim()) {
      // An empty transcript is not a successful intake. Keep the candidate on
      // this step so they can retry instead of showing a misleading summary.
      toast.info("We didn’t capture any responses. Please try the voice intake again.");
      resetCall?.();
      return;
    }

    finalSubmissionStartedRef.current = true;
    setSubmitting(true);
    console.info("[voice-intake] submitting final intake", {
      transcriptLength: finalTranscript.length,
      requestId: terminalRequestId,
    });
    if (progressTimerRef.current) {
      clearTimeout(progressTimerRef.current);
      progressTimerRef.current = null;
    }
    axios
      .post(`${API}/voice/candidate-intake`, {
        transcript: transcriptText,
        voice_notes: finalTranscript.map((t) => ({ role: t.role, text: t.text })),
        candidate_id: resolvedCandidateId,
          vapi_call_id: callId.current || null,
          termination_reason: terminationReason || "disconnect",
        transcript_revision: String(transcriptRevision(finalTranscript)),
      }, {
        headers: { "X-Request-ID": terminalRequestId },
        timeout: VOICE_FINAL_SUBMISSION_TIMEOUT_MS,
      })
      .then((res) => {
        recordVoiceTiming({ response_at_ms: performance.now(), outcome: "success" });
        if (isVoiceIntakeCompleteStatus(res.data?.status)) {
          onComplete(res.data);
        } else {
          toast.info("Your intake is saved and can be resumed from here.");
          onPause?.({ ...res.data, candidateInitiated: true });
          resetCall?.();
        }
      })
      .catch((err) => {
        recordVoiceTiming({ response_at_ms: performance.now(), outcome: "error" });
        console.error("Voice intake submission failed");
        toast.error("Couldn't save your voice intake — your profile is still intact.");
        resetCall?.();
      })
      .finally(() => setSubmitting(false));

  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [callState, terminationReason, transcript.length, resolvedCandidateId]);

  const handleStartCall = () => {
    terminalRef.current = false;
    terminalRequestIdRef.current = null;
    finalSubmissionStartedRef.current = false;
    progressGenerationRef.current += 1;
    manualEndRequestedRef.current = false;
    voiceCallStartedAtRef.current = Date.now();
    setVoiceElapsedMs(0);
    startWithFreshProfile();
  };

  React.useEffect(() => {
    if (!autoStart || autoStartTriggeredRef.current) return;
    autoStartTriggeredRef.current = true;
    handleStartCall();
  }, [autoStart, handleStartCall]);

  const handleRetry = () => {
    setRetryCount((n) => n + 1);
    terminalRef.current = false;
    terminalRequestIdRef.current = null;
    finalSubmissionStartedRef.current = false;
    progressGenerationRef.current += 1;
    manualEndRequestedRef.current = false;
    voiceCallStartedAtRef.current = Date.now();
    setVoiceElapsedMs(0);
    startWithFreshProfile();
  };

  const isActive =
    callState === VAPI_STATES.LISTENING || callState === VAPI_STATES.SPEAKING;
  const isIdle = callState === VAPI_STATES.IDLE;
  const isError = callState === VAPI_STATES.ERROR;
  const isProcessing =
    callState === VAPI_STATES.PROCESSING || submitting;

  React.useEffect(() => {
    if (!voiceCallStartedAtRef.current || (!isActive && !isProcessing)) return undefined;
    const updateElapsed = () => setVoiceElapsedMs(Date.now() - voiceCallStartedAtRef.current);
    updateElapsed();
    const timer = window.setInterval(updateElapsed, 250);
    return () => window.clearInterval(timer);
  }, [isActive, isProcessing]);

  const canEndCall = unrestrictedEndCall || voiceElapsedMs >= VOICE_MINIMUM_DURATION_MS;
  const handleEndCall = () => {
    if (!canEndCall) return;
    manualEndRequestedRef.current = true;
    stopCall("candidate");
  };

  return (
    <div className="flex flex-col items-center gap-8 text-center">
      <VoiceRing state={callState} />

      <div className="space-y-2">
        <h1 className="text-[28px] font-medium tracking-tight">
          {isIdle ? `Hi ${firstName}!` : STATE_LABELS[callState]}
        </h1>
        {isIdle && (
          <p className="text-[13px] text-[#9A9A98] max-w-xs mx-auto leading-relaxed">
            Talk with Eve for 3–5 minutes about what you're looking for. She'll
            enrich your profile as you speak.
          </p>
        )}
        {(isError && error || profileFetchError) && (
          <p className="text-[12px] text-[#E11D48] max-w-xs mx-auto" data-testid="voice-error">
            {profileFetchError || error}
          </p>
        )}
      </div>

      {isActive && (
        <p
          className="text-[12.5px] text-[#4A4A48] max-w-sm mx-auto leading-relaxed"
          data-testid="voice-end-call-instruction"
        >
          Once you&apos;ve completed your voice intake, click <span className="font-medium text-[#1F1F1F]">End Call</span> to finish and save your responses.
        </p>
      )}

      {/* Controls */}
      <div className="flex items-center gap-3 flex-wrap justify-center">
        {isIdle && (
          <button
            onClick={handleStartCall}
            data-testid="voice-start-call"
            className="inline-flex items-center gap-2 text-[13px] font-medium px-5 py-2.5 rounded-full bg-[#1F1F1F] text-white hover:bg-black transition-colors"
          >
            <Mic className="w-4 h-4" strokeWidth={1.75} />
            Start voice intake
          </button>
        )}

        {isActive && (
          <button
            onClick={handleEndCall}
            disabled={!canEndCall}
            data-testid="voice-end-call"
            className={`inline-flex items-center gap-2 text-[13px] font-medium px-5 py-2.5 rounded-full transition-colors ${
              canEndCall
                ? "bg-[#E11D48] text-white hover:bg-red-700"
                : "bg-black/[0.08] text-[#9A9A98] cursor-not-allowed"
            }`}
          >
            <PhoneOff className="w-4 h-4" strokeWidth={1.75} />
            End call
          </button>
        )}

        {isActive && (
          <button
            onClick={toggleMute}
            data-testid="voice-toggle-mute"
            className={`inline-flex items-center gap-1.5 text-[12px] px-3 py-1.5 rounded-full transition-colors font-normal ${
              isMuted
                ? "bg-[#1F1F1F] text-white"
                : "bg-white border border-black/[0.08] text-[#4A4A48] hover:bg-black/[0.03]"
            }`}
          >
            {isMuted ? (
              <MicOff className="w-3.5 h-3.5" strokeWidth={1.75} />
            ) : (
              <Mic className="w-3.5 h-3.5" strokeWidth={1.75} />
            )}
            {isMuted ? "Unmute" : "Mute"}
          </button>
        )}

        {(isError || profileFetchError) && (
          <button
            onClick={handleRetry}
            data-testid="voice-retry"
            className="inline-flex items-center gap-2 text-[13px] font-medium px-5 py-2.5 rounded-full bg-[#1F1F1F] text-white hover:bg-black transition-colors"
          >
            <RotateCcw className="w-4 h-4" strokeWidth={1.75} />
            Retry
          </button>
        )}

        {isActive && (
          <button
            onClick={() => setShowTranscript((s) => !s)}
            data-testid="voice-toggle-transcription"
            className={`inline-flex items-center gap-1.5 text-[12px] px-3 py-1.5 rounded-full transition-colors font-normal ${
              showTranscript
                ? "bg-[#1F1F1F] text-white"
                : "bg-white border border-black/[0.08] text-[#4A4A48] hover:bg-black/[0.03]"
            }`}
          >
            <Radio className="w-3.5 h-3.5" strokeWidth={1.75} />
            Live transcript
          </button>
        )}
      </div>

      {/* Live transcript panel */}
      {showTranscript && transcript.length > 0 && (
        <motion.div
          initial={{ opacity: 0, y: 6 }}
          animate={{ opacity: 1, y: 0 }}
          className="w-full max-w-sm text-left bg-white border border-black/[0.06] rounded-xl px-4 py-3"
          data-testid="voice-live-transcript"
        >
          <p className="text-[11px] uppercase tracking-wide text-[#9A9A98] font-normal mb-2">
            Live transcript
          </p>
          <div className="space-y-1.5 max-h-40 overflow-y-auto eve-scroll">
            {transcript.slice(-8).map((turn, i) => (
              <p key={i} className="text-[12px] text-[#4A4A48] leading-relaxed">
                <span className="font-medium text-[#1F1F1F]">
                  {turn.role === "assistant" ? "Eve" : "You"}:
                </span>{" "}
                {turn.text}
              </p>
            ))}
          </div>
        </motion.div>
      )}

      {isProcessing && (
        <p className="text-[12px] text-[#9A9A98]" data-testid="voice-processing">
          Saving your intake and updating your profile…
        </p>
      )}
    </div>
  );
}
