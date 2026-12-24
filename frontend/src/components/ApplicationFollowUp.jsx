import React from "react";
import axios from "axios";
import { BriefcaseBusiness, CheckCircle2, X } from "lucide-react";
import { toast } from "sonner";
import { API } from "../lib/apiConfig";

const storageKey = (candidateId) => `eve:application-follow-up:${candidateId}`;
const feedbackReasons = [
  ["apply_later", "I plan to apply later"],
  ["application_process", "The application process was difficult"],
  ["salary", "The salary did not fit"],
  ["location", "The location did not fit"],
  ["work_mode", "The work mode did not fit"],
  ["role_mismatch", "The role was not what I wanted"],
  ["skills_mismatch", "The required skills did not fit"],
  ["company", "The company was not for me"],
  ["industry", "The industry was not for me"],
  ["other", "Something else"],
];

export function readPendingApplication(candidateId) {
  if (!candidateId) return null;
  try { return JSON.parse(sessionStorage.getItem(storageKey(candidateId)) || "null"); }
  catch { return null; }
}

export function clearPendingApplication(candidateId) {
  try { sessionStorage.removeItem(storageKey(candidateId)); } catch { /* storage is optional */ }
}

function markEveLeft(candidateId) {
  const pending = readPendingApplication(candidateId);
  // A pending job is only eligible after its external application link was
  // opened. Modal changes, React remounts, and in-app navigation never set
  // this flag, so they cannot trigger the follow-up question.
  if (!pending?.id || !pending.externalNavigationStartedAt) return;
  try {
    sessionStorage.setItem(storageKey(candidateId), JSON.stringify({
      ...pending,
      leftEve: true,
      leftEveAt: Date.now(),
    }));
  } catch { /* storage is optional */ }
}

/**
 * Keeps the external application navigation unchanged, then asks for a
 * candidate-confirmed outcome when the Eve tab is visible again.
 *
 * `linkedJobId` is the job a candidate came for through a job link, while they
 * still have to be asked about other jobs: coming back from that one is
 * answered by JobLinkPrompt instead of the question here.
 *
 * `onReturn` runs when they come back from any application, just as either
 * question appears, so the job they applied from can be closed underneath it.
 */
export function useApplicationFollowUp(
  candidateId,
  onApplied,
  linkedJobId = null,
  onReturn = null,
) {
  const [pendingJob, setPendingJob] = React.useState(null);
  const [feedbackJob, setFeedbackJob] = React.useState(null);
  const [feedbackReason, setFeedbackReason] = React.useState("");
  const [feedbackNote, setFeedbackNote] = React.useState("");
  const [saving, setSaving] = React.useState(false);

  const revealPending = React.useCallback(() => {
    const pending = readPendingApplication(candidateId);
    if (!pending?.id || !pending.leftEve) return;
    onReturn?.();
    if (!pending.jobLink) setPendingJob(pending);
  }, [candidateId, onReturn]);

  React.useEffect(() => {
    const handleVisibilityChange = () => {
      if (document.visibilityState === "hidden") {
        markEveLeft(candidateId);
      } else if (document.visibilityState === "visible") {
        // Do not reveal on focus, mounting, modal close, or an internal tab
        // change. The browser's hidden -> visible lifecycle is the signal
        // that the candidate has returned to this Eve tab.
        revealPending();
      }
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [candidateId, revealPending]);

  const openApplication = React.useCallback((job) => {
    if (!job?.job_url) {
      toast.error("Application link is not available for this job.");
      return;
    }
    try {
      // Keep this call synchronous with the user's click so browsers do not
      // treat it as a popup. Persist only after it has been invoked.
      window.open(job.job_url, "_blank", "noopener,noreferrer");
    } catch {
      toast.error("Couldn't open the application link. Please try again.");
      return;
    }
    try {
      sessionStorage.setItem(storageKey(candidateId), JSON.stringify({
        id: job.id,
        title: job.title,
        company: job.company,
        externalNavigationStartedAt: Date.now(),
        leftEve: false,
        ...(linkedJobId && job.job_id === linkedJobId ? { jobLink: true } : {}),
      }));
    } catch { /* The application page should still open if storage is unavailable. */ }
  }, [candidateId, linkedJobId]);

  const answer = React.useCallback(async (applied) => {
    if (!pendingJob || saving) return;
    if (!applied) {
      setFeedbackJob(pendingJob);
      setPendingJob(null);
      return;
    }
    setSaving(true);
    try {
      // The endpoint uses COALESCE and a single recommendation row, so a
      // repeated confirmation cannot create duplicate tracked/apply records.
      await axios.post(`${API}/candidate/${candidateId}/jobs/${pendingJob.id}/apply`);
      clearPendingApplication(candidateId);
      setPendingJob(null);
      await onApplied?.(pendingJob.id);
      toast.success("Job moved to Tracked Jobs.");
    } catch {
      // The shared Axios error handler shows a safe retry message.
    } finally {
      setSaving(false);
    }
  }, [candidateId, onApplied, pendingJob, saving]);

  const saveFeedback = React.useCallback(async (event) => {
    event.preventDefault();
    if (!feedbackJob || !feedbackReason || saving) return;
    setSaving(true);
    try {
      await axios.post(`${API}/candidate/${candidateId}/jobs/${feedbackJob.id}/application-feedback`, {
        reason_code: feedbackReason, note: feedbackNote.trim(),
      });
      clearPendingApplication(candidateId);
      const reasonLabel = feedbackReasons.find(([code]) => code === feedbackReason)?.[1] || "Other";
      window.dispatchEvent(new CustomEvent("eve:application-feedback", { detail: {
        job: feedbackJob, reason: reasonLabel, note: feedbackNote.trim(),
      } }));
      setFeedbackJob(null);
      setFeedbackReason("");
      setFeedbackNote("");
      toast.success("Thanks. Eve will use this feedback for future matches.");
    } catch {
      // The shared Axios error handler displays a retryable message.
    } finally {
      setSaving(false);
    }
  }, [candidateId, feedbackJob, feedbackReason, feedbackNote, saving]);

  const modal = pendingJob ? (
    <div className="fixed inset-0 z-[70] flex items-center justify-center bg-[#172033]/55 p-4 backdrop-blur-[2px] sm:p-6" role="dialog" aria-modal="true" aria-labelledby="application-follow-up-title" data-testid="application-follow-up-modal">
      <div className="relative w-full max-w-2xl overflow-hidden rounded-[28px] border border-white/70 bg-[#FBFBF9] shadow-[0_24px_70px_rgba(22,31,52,0.28)]">
        <button type="button" onClick={() => answer(false)} disabled={saving} aria-label="Close application follow-up" className="absolute right-4 top-4 z-10 flex h-10 w-10 items-center justify-center rounded-full text-[#5D5D5A] transition-colors hover:bg-black/[0.06] hover:text-[#1F1F1F] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#62578F] disabled:opacity-50 sm:right-5 sm:top-5"><X className="h-5 w-5" strokeWidth={2.25} /></button>
        <div className="grid min-h-[460px] md:grid-cols-[0.78fr_1.22fr]">
          <aside className="hidden flex-col justify-between bg-[linear-gradient(145deg,#EEF3FF_0%,#E7E3F0_100%)] p-9 md:flex">
            <div>
              <span className="flex h-14 w-14 items-center justify-center rounded-2xl bg-white/70 text-[#62578F] shadow-sm"><BriefcaseBusiness className="h-7 w-7" /></span>
              <h3 className="mt-7 text-[27px] font-semibold leading-tight tracking-[-0.03em] text-[#292342]">Keep track of your progress</h3>
            </div>
            <p className="max-w-[220px] text-[15px] leading-6 text-[#5B5870]">Confirming an application helps keep your job search organized in one place.</p>
          </aside>
          <div className="flex min-h-[460px] flex-col p-6 sm:p-9 md:p-10">
            <div className="pr-10 sm:pr-12">
              <span className="flex h-12 w-12 items-center justify-center rounded-2xl bg-[#E7E3F0] text-[#62578F]"><BriefcaseBusiness className="h-6 w-6" /></span>
              <h2 id="application-follow-up-title" className="mt-5 text-[28px] font-semibold leading-[1.14] tracking-[-0.035em] text-[#1F1F1F] sm:text-[34px]">Have you applied for this job?</h2>
              <p className="mt-3 max-w-lg text-[15px] leading-6 text-[#5D5D5A] sm:text-[16px]">Let us know if you have applied. Selecting <span className="font-medium text-[#302D3D]">Yes, I Applied</span> will move this job to Tracked Jobs.</p>
            </div>

            <div className="mt-7 rounded-2xl border border-black/[0.07] bg-white p-5 shadow-[0_3px_12px_rgba(31,31,31,0.035)] sm:p-6">
              <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-[#7B6FB8]">Application</p>
              <h3 className="mt-2 text-[18px] font-semibold leading-snug text-[#1F1F1F] sm:text-[20px]">{pendingJob.title || "This job"}</h3>
              {pendingJob.company && <p className="mt-1 text-[15px] font-medium text-[#5D5D5A]">{pendingJob.company}</p>}
            </div>

            <div className="mt-auto grid gap-3 pt-7 sm:grid-cols-2">
              <button type="button" disabled={saving} onClick={() => answer(false)} className="min-h-[76px] rounded-2xl border border-black/[0.10] bg-white px-5 py-3 text-left transition-colors hover:bg-black/[0.025] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#62578F] disabled:opacity-50">
                <span className="block text-[15px] font-semibold text-[#30302E]">Not Applied Yet</span>
                <span className="mt-1 block text-[12.5px] text-[#777572]">Keep it in Jobs for You</span>
              </button>
              <button type="button" disabled={saving} onClick={() => answer(true)} className="min-h-[76px] rounded-2xl bg-[#62578F] px-5 py-3 text-left text-white shadow-[0_8px_18px_rgba(98,87,143,0.25)] transition-colors hover:bg-[#514875] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#62578F] disabled:opacity-50">
                <span className="flex items-center gap-2 text-[15px] font-semibold"><CheckCircle2 className="h-5 w-5" />{saving ? "Saving..." : "Yes, I Applied"}</span>
                <span className="mt-1 block text-[12.5px] text-white/80">Move to Tracked Jobs</span>
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  ) : null;

  const feedbackModal = feedbackJob ? (
    <div role="dialog" aria-modal="true" aria-labelledby="application-feedback-title" className="fixed inset-0 z-[70] flex items-center justify-center bg-black/50 p-4">
      <form onSubmit={saveFeedback} className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-2xl bg-[#FBFBF9] p-6 shadow-xl">
        <h2 id="application-feedback-title" className="text-xl font-semibold">What stopped you from applying?</h2>
        <p className="mt-1 text-sm text-[#666]">{feedbackJob.title}{feedbackJob.company ? ` at ${feedbackJob.company}` : ""}. Eve will use your answer to improve future suggestions.</p>
        <div className="mt-4 grid gap-2">{feedbackReasons.map(([code, label]) => (
          <label key={code} className="flex cursor-pointer items-center gap-2 rounded-lg border border-black/10 bg-white px-3 py-2 text-sm">
            <input type="radio" name="application-feedback-reason" value={code} checked={feedbackReason === code} onChange={() => setFeedbackReason(code)} required />{label}
          </label>
        ))}</div>
        <label className="mt-4 block text-sm">Anything else Eve should know?
          <textarea value={feedbackNote} onChange={(event) => setFeedbackNote(event.target.value)} maxLength={1000} rows={3} required={feedbackReason === "other"} className="mt-1 w-full rounded-lg border border-black/15 bg-white px-3 py-2" />
        </label>
        <div className="mt-5 flex justify-end gap-2">
          <button type="button" onClick={() => { setFeedbackJob(null); setFeedbackReason(""); setFeedbackNote(""); }} className="rounded-lg px-4 py-2 text-sm">Later</button>
          <button type="submit" disabled={!feedbackReason || (feedbackReason === "other" && !feedbackNote.trim()) || saving} className="rounded-lg bg-[#62578F] px-4 py-2 text-sm text-white disabled:opacity-50">{saving ? "Saving…" : "Tell Eve"}</button>
        </div>
      </form>
    </div>
  ) : null;

  return { openApplication, applicationFollowUpModal: modal || feedbackModal };
}
