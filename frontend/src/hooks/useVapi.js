/**
 * useVapi — reusable Vapi browser lifecycle hook for Eve candidate voice intake.
 *
 * States: idle → connecting → listening → speaking → processing → completed | error
 */
import React from "react";
import Vapi from "@vapi-ai/web";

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
  const callIdRef = React.useRef(null);
  const callEndedRef = React.useRef(false);
  // Always hold the latest overrides so startCall never uses a stale closure value
  const assistantOverridesRef = React.useRef(assistantOverrides);
  React.useEffect(() => { assistantOverridesRef.current = assistantOverrides; }, [assistantOverrides]);

  // Deduplicate / merge partial transcript turns
  const upsertTurn = React.useCallback((role, text, isFinal) => {
    setTranscript((prev) => {
      const last = prev[prev.length - 1];
      // Replace last partial turn for same speaker
      if (last && last.role === role && !last.final) {
        const updated = [...prev.slice(0, -1), { role, text, final: isFinal }];
        return updated;
      }
      return [...prev, { role, text, final: isFinal }];   
    });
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
      callEndedRef.current = false;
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

      vapi.on("call-start", () => {
        callIdRef.current = null;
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
        setTerminationReason("vapi_error");
        setCallState(VAPI_STATES.ERROR);
      });

      vapi.on("call-end", () => {
        if (callEndedRef.current) return;
        callEndedRef.current = true;
        setTerminationReason("disconnect");
        setCallState(VAPI_STATES.PROCESSING);
      });

      const overrides = callOverrides || assistantOverridesRef.current;
      const vv = overrides?.variableValues || {};
      await vapi.start(assistantId, overrides);
    } catch (err) {
      setError(getVapiErrorMessage(err));
      setCallState(VAPI_STATES.ERROR);
    }
  // assistantOverrides intentionally excluded — always read via ref inside the callback
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [publicKey, assistantId, upsertTurn]);

  const stopCall = React.useCallback(() => {
    if (vapiRef.current) {
      try { vapiRef.current.stop(); } catch (_) {}
    }
    setCallState(VAPI_STATES.PROCESSING);
  }, []);

  const resetCall = React.useCallback(() => {
    setCallState(VAPI_STATES.IDLE);
    setError(null);
    setTerminationReason(null);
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
