/**
 * useVapi — reusable Vapi browser lifecycle hook for Eve candidate voice intake.
 *
 * States: idle → connecting → listening → speaking → processing → completed | error
 */
import React from "react";
import Vapi from "@vapi-ai/web";
import useScreenWakeLock from "@/hooks/useScreenWakeLock";

export const VAPI_STATES = {
  IDLE: "idle",
  CONNECTING: "connecting",
  LISTENING: "listening",
  SPEAKING: "speaking",
  PROCESSING: "processing",
  COMPLETED: "completed",
  ERROR: "error",
};

/**
 * Clean a raw transcript array into a readable string.
 * Deduplicates consecutive identical fragments and trims whitespace.
 */
export function buildTranscriptText(turns) {
  return turns
    .filter((t) => t.text && t.text.trim())
    .map((t) => {
      const speaker = t.role === "assistant" ? "Assistant" : "Candidate";
      return `${speaker}: ${t.text.trim()}`;
    })
    .join("\n");
}

function joinSpeech(...parts) {
  return parts
    .map((part) => (part || "").trim())
    .filter(Boolean)
    .join(" ");
}

/**
 * Add one Vapi transcript message to the turn list.
 *
 * Vapi finalizes speech in short chunks (sometimes word by word), so one
 * speaker's consecutive chunks are joined into a single turn and the
 * transcript reads as whole sentences. `committed` holds the finalized
 * text of the turn; a partial chunk is shown after it until it is final.
 * `segments` counts finalized chunks, so the transcript revision keeps
 * growing even though the number of turns does not.
 */
export function mergeTranscriptChunk(turns, role, text, isFinal) {
  const chunk = (text || "").trim();
  const last = turns[turns.length - 1];
  if (!last || last.role !== role) {
    if (!chunk) return turns;
    return [
      ...turns,
      {
        role,
        text: chunk,
        final: isFinal,
        committed: isFinal ? chunk : "",
        segments: 1,
      },
    ];
  }
  // A new chunk follows a finalized one: it starts a new segment.
  const committed = last.final ? last.text : (last.committed ?? "");
  const segments = (last.segments || 1) + (last.final ? 1 : 0);
  const merged = joinSpeech(committed, chunk);
  return [
    ...turns.slice(0, -1),
    {
      role,
      text: merged,
      final: isFinal,
      committed: isFinal ? merged : committed,
      segments,
    },
  ];
}

/** A revision that grows with every new speech chunk, for progress saves. */
export function transcriptRevision(turns) {
  return turns.reduce((total, turn) => total + (turn.segments || 1), 0);
}

export function getVapiErrorMessage(error) {
  const detail = error?.error;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (detail?.message) return detail.message;
  if (detail?.errorMsg) return detail.errorMsg;
  if (error?.message) return error.message;
  if (error?.errorMsg) return error.errorMsg;
  if (error?.type) return `Voice call error (${error.type}).`;
  return "Voice call error.";
}

export default function useVapi({ publicKey, assistantId, assistantOverrides }) {
  const vapiRef = React.useRef(null);
  const [callState, setCallState] = React.useState(VAPI_STATES.IDLE);
  const [transcript, setTranscript] = React.useState([]); // { role, text, final }[]
  const [error, setError] = React.useState(null);
  const [terminationReason, setTerminationReason] = React.useState(null);
  const terminationReasonRef = React.useRef(null);
  const callIdRef = React.useRef(null);
  const callEndedRef = React.useRef(false);
  // Always hold the latest overrides so startCall never uses a stale closure value
  const assistantOverridesRef = React.useRef(assistantOverrides);
  React.useEffect(() => { assistantOverridesRef.current = assistantOverrides; }, [assistantOverrides]);

  // Keep the screen on from connecting until the intake is saved, so the
  // device does not sleep mid-call. Processing is included so a dropped
  // call that resumes keeps the lock across the reconnect.
  useScreenWakeLock(
    callState === VAPI_STATES.CONNECTING ||
      callState === VAPI_STATES.LISTENING ||
      callState === VAPI_STATES.SPEAKING ||
      callState === VAPI_STATES.PROCESSING,
  );

  const upsertTurn = React.useCallback((role, text, isFinal) => {
    setTranscript((prev) => mergeTranscriptChunk(prev, role, text, isFinal));
  }, []);

  const startCall = React.useCallback(async (callOverrides = null) => {
    if (!publicKey || !assistantId) {
      setError("Voice intake is not configured. Please contact support.");
      setCallState(VAPI_STATES.ERROR);
      return;
    }

    try {
      setCallState(VAPI_STATES.CONNECTING);
      setError(null);
      setTranscript([]);
      callIdRef.current = null;
      callEndedRef.current = false;
      terminationReasonRef.current = null;
      setIsMuted(false);
      isMutedRef.current = false;

      if (vapiRef.current) {
        const previousVapi = vapiRef.current;
        try { previousVapi.stop(); } catch (_) {}
        try { previousVapi.removeAllListeners?.(); } catch (_) {}
        vapiRef.current = null;
      }

      const vapi = new Vapi(publicKey);
      vapiRef.current = vapi;

      // The call id ties every progress snapshot to its call, so the backend
      // can ignore an out-of-order snapshot and match Vapi's end-of-call
      // report to the browser's save. Vapi can emit "call-start" after
      // start() has resolved, so the id is never cleared here.
      vapi.on("call-start-success", (event) => {
        if (event?.callId && event.callId !== "unknown") callIdRef.current = event.callId;
      });

      vapi.on("call-start", () => {
        setCallState(VAPI_STATES.LISTENING);
        setTerminationReason(null);
      });

      vapi.on("speech-start", () => setCallState(VAPI_STATES.SPEAKING));
      vapi.on("speech-end", () => setCallState(VAPI_STATES.LISTENING));

      vapi.on("message", (msg) => {
        if (msg?.type === "transcript") {
          const role = msg.role === "assistant" ? "assistant" : "user";
          const isFinal = msg.transcriptType === "final";
          upsertTurn(role, msg.transcript, isFinal);
        }
        if (msg?.type === "call-update" && msg?.call?.id) {
          callIdRef.current = msg.call.id;
        }
      });

      vapi.on("error", (err) => {
        console.error("[voice-intake] Vapi error", err);
        setError(getVapiErrorMessage(err));
        const reason = terminationReasonRef.current || "vapi_error";
        terminationReasonRef.current = reason;
        setTerminationReason(reason);
        setCallState(VAPI_STATES.ERROR);
      });

      vapi.on("call-end", () => {
        if (callEndedRef.current) return;
        callEndedRef.current = true;
        const reason = terminationReasonRef.current || "disconnect";
        setTerminationReason(reason);
        setCallState(VAPI_STATES.PROCESSING);
      });

      const overrides = callOverrides || assistantOverridesRef.current;
      const call = await vapi.start(assistantId, overrides);
      if (call?.id && vapiRef.current === vapi) callIdRef.current = call.id;
    } catch (err) {
      setError(getVapiErrorMessage(err));
      setCallState(VAPI_STATES.ERROR);
    }
  // assistantOverrides intentionally excluded — always read via ref inside the callback
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [publicKey, assistantId, upsertTurn]);

  const stopCall = React.useCallback((reason = "candidate") => {
    terminationReasonRef.current = reason;
    setTerminationReason(reason);
    if (vapiRef.current) {
      try { vapiRef.current.stop(); } catch (_) {}
    }
    setCallState(VAPI_STATES.PROCESSING);
  }, []);

  const resetCall = React.useCallback(() => {
    setCallState(VAPI_STATES.IDLE);
    setError(null);
    setTerminationReason(null);
    terminationReasonRef.current = null;
  }, []);

  const [isMuted, setIsMuted] = React.useState(false);
  const isMutedRef = React.useRef(false);

  const toggleMute = React.useCallback(() => {
    if (!vapiRef.current) return;
    try {
      // Read live state from the SDK if available, otherwise fall back to our ref
      const currentMuted =
        typeof vapiRef.current.isMuted === "function"
          ? vapiRef.current.isMuted()
          : isMutedRef.current;
      const next = !currentMuted;
      vapiRef.current.setMuted(next);
      isMutedRef.current = next;
      setIsMuted(next);
    } catch (_) {}
  }, []); // no deps — reads live values via refs

  // Cleanup on unmount
  React.useEffect(() => {
    return () => {
      if (vapiRef.current) {
        const vapi = vapiRef.current;
        try { vapi.stop(); } catch (_) {}
        try { vapi.removeAllListeners?.(); } catch (_) {}
        vapiRef.current = null;
      }
    };
  }, []);

  return {
    callState,
    transcript,
    error,
    terminationReason,
    callId: callIdRef,
    startCall,
    stopCall,
    resetCall,
    isMuted,
    toggleMute,
  };
}
