import axios from "axios";
import { Sparkles } from "lucide-react";
import React from "react";
import { API } from "../lib/apiConfig";
import { loadOnboardingState } from "../lib/onboardingStorage";
import { clearPendingApplication, readPendingApplication } from "./ApplicationFollowUp";

const IDLE = { loading: false, jobId: null, pending: false, choice: null, greetingDue: false };

/** The job of the eve/?job_id= link used for this sign-in, or null. */
function linkedJobIdFromSession() {
  const context = loadOnboardingState().applicationContext;
  if (context?.source !== "linkedin" && context?.source !== "recruiter_link") return null;
  return typeof context.job_id === "string" && context.job_id ? context.job_id.toLowerCase() : null;
}

/**
 * The job-link flow: the first time a candidate comes back from applying to
 * the job they came for, ask whether they want help finding other jobs.
 *
 * A yes also moves that job to Tracked Jobs, then runs `onYes` with it. Cancel
 * only stores the answer.
 *
 * With `closeAtOnce` the question closes on the click and only comes back when
 * the answer could not be saved. `savingYes` is true while a yes is saved.
 *
 * `pending` is true until that question is answered. For everyone who did not
 * use a job link this hook makes no request and stays idle.
 */
export function useJobLinkPrompt(candidateId, onYes, { closeAtOnce = false } = {}) {
  const [sessionJobId] = React.useState(linkedJobIdFromSession);
  const enabled = Boolean(candidateId && sessionJobId);
  const [state, setState] = React.useState(() => (enabled ? { ...IDLE, loading: true } : IDLE));
  const [returnedJob, setReturnedJob] = React.useState(null);
  // The choice being saved, or null.
  const [saving, setSaving] = React.useState(null);

  const refresh = React.useCallback(async () => {
    if (!enabled) return;
    try {
      const { data } = await axios.get(`${API}/candidate/${candidateId}/job-link`, {
        __eveSilentError: true,
      });
      const matches = data?.job_id === sessionJobId;
      setState(
        matches
          ? {
              loading: false,
              jobId: data.job_id,
              pending: data.pending === true,
              choice: data.choice ?? null,
              greetingDue: data.greeting_due === true,
            }
          : IDLE,
      );
    } catch {
      // Without the job-link state the dashboard works as for everyone else.
      setState(IDLE);
    }
  }, [candidateId, enabled, sessionJobId]);

  React.useEffect(() => {
    refresh();
  }, [refresh]);

  // The application opens in a new tab: hidden, then visible again means they
  // are back in Eve, whether or not they applied.
  React.useEffect(() => {
    if (!state.pending) return undefined;
    let leftEve = false;
    const onVisibilityChange = () => {
      const opened = readPendingApplication(candidateId);
      if (!opened?.jobLink) return;
      if (document.visibilityState === "hidden") leftEve = true;
      else if (leftEve || opened.leftEve) setReturnedJob(opened);
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => document.removeEventListener("visibilitychange", onVisibilityChange);
  }, [candidateId, state.pending]);

  const answer = async (choice) => {
    if (saving) return;
    setSaving(choice);
    try {
      // Tracked first: a retry after a failure repeats both calls safely, and
      // the answer is only stored once the job has moved.
      if (choice === "yes") {
        await axios.post(`${API}/candidate/${candidateId}/jobs/${returnedJob.id}/track`);
      }
      await axios.post(`${API}/candidate/${candidateId}/job-link/choice`, {
        job_id: state.jobId,
        choice,
      });
      clearPendingApplication(candidateId);
      setReturnedJob(null);
      setState((prev) => ({ ...prev, pending: false, choice }));
      if (choice === "yes") onYes?.(returnedJob);
    } catch {
      // The shared Axios error handler shows a safe retry message.
    } finally {
      setSaving(null);
    }
  };

  const modal =
    state.pending && returnedJob && !(saving && closeAtOnce) ? (
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="job-link-prompt-title"
        data-testid="job-link-prompt"
        className="fixed inset-0 z-[70] flex items-center justify-center bg-[#172033]/55 p-4 backdrop-blur-[2px]"
      >
        <div className="w-full max-w-md rounded-[28px] border border-white/70 bg-[#FBFBF9] p-7 shadow-[0_24px_70px_rgba(22,31,52,0.28)] sm:p-8">
          <span className="flex h-12 w-12 items-center justify-center rounded-2xl bg-[#E7E3F0] text-[#62578F]">
            <Sparkles className="h-6 w-6" />
          </span>
          <h2
            id="job-link-prompt-title"
            className="mt-5 text-[24px] font-semibold leading-[1.2] tracking-[-0.03em] text-[#1F1F1F]"
          >
            We can find other jobs that match you well
          </h2>
          <p className="mt-3 text-[15px] leading-6 text-[#5D5D5A]">Are you interested?</p>
          <div className="mt-7 grid grid-cols-2 gap-3">
            <button
              type="button"
              disabled={Boolean(saving)}
              onClick={() => answer("cancel")}
              data-testid="job-link-cancel"
              className="rounded-2xl border border-black/[0.10] bg-white px-5 py-3 text-[15px] font-semibold text-[#30302E] transition-colors hover:bg-black/[0.025] disabled:opacity-50"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={Boolean(saving)}
              onClick={() => answer("yes")}
              data-testid="job-link-yes"
              className="rounded-2xl bg-[#62578F] px-5 py-3 text-[15px] font-semibold text-white transition-colors hover:bg-[#514875] disabled:opacity-50"
            >
              {saving === "yes" ? "One moment…" : "Yes"}
            </button>
          </div>
        </div>
      </div>
    ) : null;

  return { ...state, savingYes: saving === "yes", refresh, modal };
}
