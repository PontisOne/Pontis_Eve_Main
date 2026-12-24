import React from "react";
import axios from "axios";
import { useSearchParams } from "react-router-dom";
import { API } from "../lib/apiConfig";
import { useApplicationFollowUp } from "../components/ApplicationFollowUp";
import { useJobLinkPrompt } from "../components/JobLinkPrompt";
import SkillGapPanel, { gapActionMessage } from "../components/SkillGapPanel";
import ResumeSuggestionCard, { summarizeChanges } from "../components/ResumeSuggestionCard";
import ResumeCanvas from "../components/ResumeCanvas";
import ResumeSections from "../components/ResumeSections";
const plain = (value) => (value == null ? "" : String(value));
const list = (value) => Array.isArray(value) ? value : [];
const skillKey = (value) => plain(value).trim().toLowerCase();
// What a change adds, independent of its id: a skill or a line of text (the
// server's change_key). Once one change with a key is added, from any place
// in the editor, no other change with that key is offered.
const changeKey = (change) => {
  const content = plain(change?.content).trim();
  if (!content) return null;
  if (change?.action === "add_skill") return `skill:${skillKey(content)}`;
  const words = content.toLowerCase().match(/[a-z0-9+#]+/g);
  return words ? `text:${words.join(" ")}` : null;
};
const escapeRegExp = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
// The line names the skill as a whole word ("Go" is not in "Google").
const mentionsSkill = (text, skill) => {
  const name = skillKey(skill);
  return Boolean(name) && new RegExp(`(^|[^a-z0-9+#])${escapeRegExp(name)}($|[^a-z0-9+#])`).test(plain(text).toLowerCase());
};
// The text of the candidate's roles and projects, where a skill should also show.
const experienceText = (resume) => ["work_experience", "projects"]
  .flatMap((key) => list(resume?.[key]))
  .map((entry) => (typeof entry === "string" ? entry : Object.values(entry || {}).map((value) => (Array.isArray(value) ? value.join("\n") : plain(value))).join("\n")))
  .join("\n");
// A new reply's proposals come first; ones still open from earlier replies
// stay (a follow-up question must not drop a skill waiting for approval).
// Eve's newest suggestion replaces the one before it; a reply that only asks
// something leaves the open one in place. An open skill stays when the new
// line is about it ("Add Docker", then "this Docker line for Acme").
const mergeSuggestion = (previous, next) => {
  const fresh = list(next?.document_changes);
  if (!fresh.length) return previous;
  const keys = new Set(fresh.map(changeKey).filter(Boolean));
  const ids = new Set(fresh.map((change) => change.change_id));
  const kept = list(previous?.document_changes).filter((change) => change.action === "add_skill"
    && !ids.has(change.change_id) && !keys.has(changeKey(change))
    && fresh.some((item) => item.action !== "add_skill" && mentionsSkill(item.content, change.content)));
  return { ...next, document_changes: [...fresh, ...kept] };
};
// What the candidate approved, in a few words, for their chat bubble.
const approvalText = (changes) => `Approved: ${changes.map((change) => {
  const content = plain(change?.content).trim();
  if (change?.action === "add_skill") return `${content} in skills`;
  if (change?.action === "add_detail") return change?.target_entry_identifier ? `a line under ${change.target_entry_identifier}` : "a new line";
  if (change?.action === "remove_text") return `removing "${plain(change?.original_text).trim()}"`;
  if (change?.action === "replace_text") return `the new wording "${content.slice(0, 40)}"`;
  return "that change";
}).join(", ")}`;
const parseSkills = (value) => plain(value).split(/[,;|\n•]+/).map((item) => item.trim()).filter(Boolean);
const score = (value) => value == null || !Number.isFinite(Number(value)) ? null : Math.round(Number(value) * (Number(value) <= 1 ? 100 : 1));
const newChangeId = () => (globalThis.crypto?.randomUUID ? globalThis.crypto.randomUUID() : `change-${Date.now()}-${Math.random().toString(36).slice(2)}`);
// Changes are saved automatically a moment after the candidate makes them, so
// several quick edits share one save and one score recalculation.
export const AUTO_SAVE_DELAY_MS = 500;
// How long the "Undo" message stays after a change is applied.
export const UNDO_WINDOW_MS = 10000;
const CONFIRMED_EVIDENCE = "Confirmed by the candidate in Fix My Resume";
const OPEN_GAP = new Set(["missing", "partially_matched", "underrepresented"]);
const QUICK_REPLIES = ["Yes", "No", "Not sure"];
// Yes / No / Not sure fit only a real yes-or-no question ("Did you use Kafka
// at Acme Pay?"), not "Which role…?", "What's next?" or a choice with "or".
const YES_NO_START = /^(?:shall|should|do|does|did|is|are|was|were|can|could|would|will|have|has|had|may|remove|delete)\b/i;
export const isYesNoQuestion = (text) => {
  const sentences = String(text || "").trim().split(/(?<=[.!?])\s+/);
  const last = sentences.filter((sentence) => sentence.trim().endsWith("?")).pop();
  if (!last) return false;
  // "Just checking before I do that: remove your name…?" asks after the colon.
  const question = last.trim().replace(/^[^:?]*:\s*/, "").replace(/^(?:so|and|also|ok(?:ay)?|great)[,]?\s+/i, "");
  return YES_NO_START.test(question) && !/\bor\b/i.test(question);
};
const visibleGapItems = (gaps, selected) => list(gaps).filter((item) =>
  ["missing", "partially_matched"].includes(item?.classification)
  && !list(selected).some((skill) => skillKey(skill) === skillKey(item?.skill))
);
// The stored confirmation state also holds change-id lists; only the
// per-skill answers are the candidate's confirmations.
const skillAnswers = (state) => Object.fromEntries(Object.entries(state && typeof state === "object" ? state : {})
  .filter(([, value]) => value && typeof value === "object" && !Array.isArray(value) && typeof value.status === "string"));
const apiMessage = (error, fallback) => {
  const detail = error?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail.message === "string") return detail.message;
  if (typeof error?.message === "string" && error.message !== "Network Error") return error.message;
  return fallback;
};

function Editable({ value, onChange, className = "", multiline = false, testId, readOnly = false }) {
  if (readOnly) return <div data-testid={testId} className={className}>{plain(value)}</div>;
  return <div data-testid={testId} contentEditable suppressContentEditableWarning role="textbox" aria-multiline={multiline}
    onBlur={(event) => onChange(event.currentTarget.innerText)} className={`outline-none rounded hover:bg-slate-50 focus:bg-amber-50 focus:ring-1 focus:ring-amber-300 ${className}`}>{plain(value)}</div>;
}

function MatchOdometer({ from, to }) {
  const [value, setValue] = React.useState(from ?? to);
  React.useEffect(() => {
    if (to == null) return undefined;
    const start = from ?? to;
    const started = performance.now(); let frame;
    const tick = (now) => { const p = Math.min((now - started) / 950, 1); setValue(Math.round(start + (to - start) * p)); if (p < 1) frame = requestAnimationFrame(tick); };
    frame = requestAnimationFrame(tick); return () => cancelAnimationFrame(frame);
  }, [from, to]);
  return <span data-testid="match-score-odometer">{value == null ? "—" : `${value}%`}</span>;
}

const signed = (value) => `${value > 0 ? "+" : ""}${value}`;

/** The job match score with what moved it, and the page's main actions. */
function MatchScoreBar({ baseline, previous, current, updating, impact, progress, result, experienceRequirement, experienceYears, canDownload, onDownload, canApply, onApply }) {
  const delta = baseline != null && current != null ? current - baseline : null;
  const tone = delta == null || delta === 0 ? "bg-slate-100 text-slate-700" : delta > 0 ? "bg-emerald-100 text-emerald-800" : "bg-amber-100 text-amber-800";
  return <section className="sticky top-0 z-30 mx-auto mb-5 max-w-[1500px] rounded-xl bg-white px-5 py-4 shadow-md" data-testid="match-score-bar" aria-live="polite">
    <div className="flex flex-wrap items-center gap-x-6 gap-y-3">
      <div>
        <p className="text-[11px] font-bold tracking-wide text-slate-500">JOB MATCH</p>
        <p className="text-4xl font-bold text-[#2E2650]" data-testid="match-score-current"><MatchOdometer from={previous} to={current} /></p>
      </div>
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className={`rounded-full px-2.5 py-1 text-xs font-semibold ${tone}`} data-testid="match-score-delta">
            {delta == null || delta === 0 ? "No change yet" : `${signed(delta)} points since you started`}
          </span>
          {progress?.total > 0 && <span className="text-xs text-slate-600" data-testid="match-score-progress">{progress.addressed} of {progress.total} gaps addressed</span>}
        </div>
        <p className="text-xs text-slate-600">
          {updating
            ? <span className="inline-flex items-center gap-1.5" data-testid="match-score-updating"><span className="inline-block h-2 w-2 animate-pulse rounded-full bg-[#70659A]" />Updating your score…</span>
            : impact
              ? <span data-testid="match-score-impact">Last change: <strong>{impact.delta == null || impact.delta === 0 ? "score unchanged" : `${signed(impact.delta)} points`}</strong> · {impact.label}</span>
              : "Your score updates automatically each time your resume changes."}
        </p>
        {result?.eligibility_warning && <p className="text-xs font-medium text-amber-800" data-testid="resume-eligibility-warning">{result.eligibility_warning}</p>}
        {result && !result.eligibility_warning && result.score_delta === 0 && impact?.addedSkill && <p className="text-xs text-slate-500" data-testid="match-score-flat">A skill counts more once a line in your experience shows where you used it.</p>}
        <p className="text-xs text-slate-500">
          {experienceRequirement ? `Experience required: ${experienceRequirement} · Your resume: ${experienceYears ? `${experienceYears} years` : "not specified"}` : "No specific experience requirement for this job."}
        </p>
      </div>
      <div className="flex flex-wrap gap-2">
        <button type="button" onClick={onDownload} disabled={!canDownload} title={canDownload ? "Download this job's resume" : "Make a change first"} className="rounded-lg bg-black/[.05] px-4 py-2 text-sm font-medium text-slate-800 disabled:opacity-50" data-testid="resume-download">Download Updated Resume</button>
        <button type="button" onClick={onApply} disabled={!canApply} className="rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white disabled:opacity-50" data-testid="resume-apply">Apply Now</button>
      </div>
    </div>
  </section>;
}

function UndoToast({ toast, onUndo, onDismiss }) {
  if (!toast) return null;
  return <div className="fixed bottom-5 left-1/2 z-50 flex -translate-x-1/2 items-center gap-4 rounded-lg bg-slate-900 px-4 py-3 text-sm text-white shadow-xl" role="status" data-testid="resume-undo-toast">
    <span>{toast.message}</span>
    <button type="button" onClick={onUndo} className="font-semibold text-violet-200 underline-offset-2 hover:underline" data-testid="resume-undo">Undo</button>
    <button type="button" onClick={onDismiss} aria-label="Dismiss" className="text-slate-400 hover:text-white">×</button>
  </div>;
}

function EditorSkeleton() {
  return <main className="min-h-screen bg-slate-100 p-4 md:p-8" data-testid="resume-editor-loading" aria-label="Loading your resume">
    <div className="mx-auto max-w-[1500px] animate-pulse">
      <div className="mb-5 h-24 rounded-xl bg-white shadow-md" />
      <div className="grid gap-6 lg:grid-cols-[minmax(320px,40%)_minmax(0,60%)]">
        <div className="space-y-4"><div className="h-48 rounded-xl bg-white" /><div className="h-96 rounded-xl bg-white" /></div>
        <div className="rounded bg-white" style={{ aspectRatio: "595 / 842" }} />
      </div>
    </div>
  </main>;
}

function sectionText(item) {
  if (typeof item === "string") return { title: item, detail: "" };
  return { title: item?.title || item?.role || item?.degree || item?.name || item?.company || "", detail: item?.description || item?.responsibilities || item?.details || item?.institution || "" };
}

const changeLabel = (change) => {
  const text = (plain(change?.content).trim() || plain(change?.original_text).split("\n")[0]).trim();
  return text.length > 60 ? `${text.slice(0, 57)}…` : text;
};

export default function ResumeEditor() {
  const [params] = useSearchParams();
  const candidateId = params.get("candidate_id");
  const recommendationId = params.get("recommendation_id");
  const initialFixCreditClaimId = params.get("fix_credit_claim_id");
  const initialRemainingCredits = params.get("remaining_credits");
  const initialCreditPhase = params.get("credit_phase") || "daily";
  const selectedSkills = React.useMemo(() => {
    try { const value = JSON.parse(params.get("selected_skills") || "[]"); return Array.isArray(value) ? value : []; }
    catch { return []; }
  }, [params]);
  const [resume, setResume] = React.useState(null);
  const [guidance, setGuidance] = React.useState(null);
  const [loadAttempt, setLoadAttempt] = React.useState(0);
  // The job they came for through a job link: coming back from applying asks
  // about other jobs, and a yes opens the chat with Eve on the dashboard.
  const jobLink = useJobLinkPrompt(candidateId, () => window.location.assign("/dashboard"));
  const { openApplication, applicationFollowUpModal } = useApplicationFollowUp(
    candidateId,
    undefined,
    jobLink.pending ? jobLink.jobId : null,
  );
  const [saving, setSaving] = React.useState(false);
  const [saveState, setSaveState] = React.useState("idle");
  const savingRef = React.useRef(false);
  const saveQueuedRef = React.useRef(false);
  const [saveRequest, setSaveRequest] = React.useState(0);
  const [result, setResult] = React.useState(null);
  const [impact, setImpact] = React.useState(null);
  const [unplacedNotice, setUnplacedNotice] = React.useState([]);
  const [claimWarning, setClaimWarning] = React.useState("");
  const [error, setError] = React.useState("");
  const [baselineScore, setBaselineScore] = React.useState(null);
  const [baselineGapKeys, setBaselineGapKeys] = React.useState(null);
  const [scores, setScores] = React.useState({ previous: null, current: null });
  const [undoToast, setUndoToast] = React.useState(null);
  const [removedIds, setRemovedIds] = React.useState([]);
  // Every change the candidate undid: closed, never shown as open again.
  const [undoneIds, setUndoneIds] = React.useState(() => new Set());
  const undoneIdsRef = React.useRef(undoneIds);
  undoneIdsRef.current = undoneIds;
  const [previewUnplacedIds, setPreviewUnplacedIds] = React.useState([]);
  const [mobileTab, setMobileTab] = React.useState("resume");
  const chatStorageKey = `eve:resume-chat:${candidateId || "unknown"}:${recommendationId || "unknown"}`;
  // The Fix My Resume conversation is stored on the server, one session per
  // job, so it survives reloads and other devices and stays separate from
  // Eve's main chat.
  const [chatMessages, setChatMessages] = React.useState([]);
  const [chatLoading, setChatLoading] = React.useState(true);
  const [chatInput, setChatInput] = React.useState("");
  const chatInputRef = React.useRef(null);
  // "Ask Eve" on a part of the resume: the part goes with the next message.
  const [chatFocus, setChatFocus] = React.useState(null);
  // Eve's undo list: the candidate ticks what to take back.
  const [undoChoices, setUndoChoices] = React.useState([]);
  const [chatBusy, setChatBusy] = React.useState(false);
  const [chatError, setChatError] = React.useState("");
  const [pendingSuggestion, setPendingSuggestion] = React.useState(null);
  const [applyingSuggestion, setApplyingSuggestion] = React.useState(false);
  const [gapRequests, setGapRequests] = React.useState({});
  const [appliedChangeIds, setAppliedChangeIds] = React.useState(() => {
    try { return new Set(JSON.parse(window.localStorage.getItem(`${chatStorageKey}:interaction`) || "{}").applied || []); } catch { return new Set(); }
  });
  const [appliedDocumentChanges, setAppliedDocumentChanges] = React.useState([]);
  const skillsPreviewRef = React.useRef(null);
  const [remainingCredits] = React.useState(initialRemainingCredits === null ? null : Number(initialRemainingCredits));
  const [confirmedSkills, setConfirmedSkills] = React.useState(selectedSkills);
  const [skillConfirmations, setSkillConfirmations] = React.useState({});
  const [originalMissing, setOriginalMissing] = React.useState(false);
  const [rejectedChangeIds, setRejectedChangeIds] = React.useState(() => {
    try { return new Set(JSON.parse(window.localStorage.getItem(`${chatStorageKey}:interaction`) || "{}").rejected || []); } catch { return new Set(); }
  });
  // Read by the chat loader without re-running it whenever a set changes.
  const appliedIdsRef = React.useRef(appliedChangeIds);
  appliedIdsRef.current = appliedChangeIds;
  const rejectedIdsRef = React.useRef(rejectedChangeIds);
  rejectedIdsRef.current = rejectedChangeIds;
  const [fixCreditClaimId, setFixCreditClaimId] = React.useState(initialFixCreditClaimId);
  // ContentEditable blur and button click can share one event turn. Keep the
  // current parsed list outside render state so a save never posts a stale array.
  const skillsDraftRef = React.useRef([]);
  // Auto-save runs after the edit has rendered; it reads everything it posts
  // from this ref so it always sends the latest draft, never a stale one.
  const latest = React.useRef({});
  latest.current = { resume, fixCreditClaimId, confirmedSkills, skillConfirmations, rejectedChangeIds, removedIds, appliedChangeIds, scores };
  const previous = score(params.get("previous_match_score"));
  const skillGaps = list(guidance?.skill_gaps);
  // With the candidate's own file on screen, the document is what gets
  // edited: changes go through the page or Eve, never a parallel text copy.
  const hasOriginal = Boolean(guidance?.original_resume_available ?? guidance?.original_resume_mime_type) && !originalMissing;
  const requestSave = React.useCallback(() => {
    setSaveState("pending");
    setSaveRequest((value) => value + 1);
  }, []);
  const showUndo = React.useCallback((changes) => {
    const ids = list(changes).map((change) => change.change_id).filter(Boolean);
    if (ids.length) setUndoToast({ ids, message: summarizeChanges(changes), key: Date.now() });
  }, []);
  React.useEffect(() => {
    if (!undoToast) return undefined;
    const timer = window.setTimeout(() => setUndoToast(null), UNDO_WINDOW_MS);
    return () => window.clearTimeout(timer);
  }, [undoToast]);
  const loadChat = React.useCallback(async () => {
    if (!candidateId || !recommendationId) return;
    setChatLoading(true); setChatError("");
    try {
      const { data } = await axios.get(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-chat`, { __eveSilentError: true });
      setChatMessages(list(data?.messages).filter((item) => item && ["user", "assistant"].includes(item.role) && typeof item.content === "string"));
      const pending = data?.pending_suggestion;
      const openChanges = list(pending?.document_changes).filter((change) => !appliedIdsRef.current.has(change.change_id) && !rejectedIdsRef.current.has(change.change_id) && !undoneIdsRef.current.has(change.change_id));
      setPendingSuggestion(openChanges.length ? { ...pending, document_changes: openChanges } : null);
    } catch (e) {
      setChatError(apiMessage(e, "Eve couldn't load this conversation. You can still ask a question."));
    } finally { setChatLoading(false); }
  }, [candidateId, recommendationId]);
  React.useEffect(() => { loadChat(); }, [loadChat]);
  const resetChat = async () => {
    if (chatBusy) return;
    setChatBusy(true);
    try {
      await axios.delete(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-chat`);
      setPendingSuggestion(null);
      setChatMessages([]);
      setGapRequests({});
    } catch (e) {
      setChatError(apiMessage(e, "Couldn't start over. Please try again."));
      setChatBusy(false);
      return;
    }
    setChatBusy(false);
    await loadChat();
  };
  React.useEffect(() => {
    try {
      window.localStorage.setItem(`${chatStorageKey}:interaction`, JSON.stringify({
        applied: [...appliedChangeIds].slice(-100),
        rejected: [...rejectedChangeIds].slice(-100),
      }));
    } catch { /* interaction continuity is optional */ }
  }, [chatStorageKey, appliedChangeIds, rejectedChangeIds]);

  React.useEffect(() => {
    if (!candidateId || !recommendationId) { setError("This resume editor needs a candidate and recommendation."); return; }
    setError("");
    axios.get(`${API}/candidate/${candidateId}/jobs/${recommendationId}/match-improvement`)
      .then(({ data }) => {
        const existing = list(data.resume?.skills);
        const newSelected = selectedSkills.filter((skill) => !existing.some((item) => skillKey(item) === skillKey(skill)));
        const documentMode = Boolean(data.original_resume_available ?? data.original_resume_mime_type);
        // Skills picked before opening the editor: in the candidate's own
        // document they are real changes to the Skills section (shown with
        // Undo); otherwise they join the text resume.
        const selectedChanges = documentMode && !data.recommendation_resume?.exists
          ? newSelected.map((skill) => ({ change_id: newChangeId(), section: "skills", action: "add_skill", target_entry_identifier: null, original_text: null, content: skill, candidate_evidence: "Selected by the candidate for this job", requires_approval: true }))
          : [];
        const skills = documentMode ? existing : [...existing, ...newSelected];
        skillsDraftRef.current = skills;
        setResume({ ...data.resume, skills, document_changes: selectedChanges });
        setGuidance({ ...data, required_skills: list(data.required_skills), skill_gaps: list(data.skill_gaps) });
        const loadedScore = score(data.match_score) ?? previous;
        setBaselineScore((old) => old ?? loadedScore);
        setBaselineGapKeys((old) => old ?? list(data.skill_gaps).filter((item) => OPEN_GAP.has(item?.classification)).map((item) => skillKey(item.skill)));
        setScores((old) => old.current == null ? { previous: loadedScore, current: loadedScore } : old);
        setSkillConfirmations(skillAnswers(data.recommendation_resume?.confirmation_state));
        setUndoneIds((old) => new Set([...old, ...list(data.recommendation_resume?.confirmation_state?.removed_change_ids)]));
        setAppliedChangeIds(new Set(data.recommendation_resume?.applied_document_change_ids || []));
        setAppliedDocumentChanges(list(data.recommendation_resume?.applied_document_changes));
        setRejectedChangeIds(new Set(data.recommendation_resume?.confirmation_state?.rejected_change_ids || []));
        if (selectedChanges.length || (!documentMode && newSelected.length)) {
          if (selectedChanges.length) showUndo(selectedChanges);
          requestSave();
        }
      })
      .catch((e) => setError(apiMessage(e, "Unable to load your resume.")));
  }, [candidateId, recommendationId, selectedSkills, params, loadAttempt]);

  React.useEffect(() => {
    const element = skillsPreviewRef.current;
    if (!element || !resume) return;
    const appliedSkillKeys = new Set(appliedDocumentChanges
      .filter((change) => change.section === "skills" && change.action === "add_skill")
      .map((change) => skillKey(change.content)));
    element.replaceChildren();
    list(resume.skills).forEach((skill, index) => {
      if (index > 0) element.append(" • ");
      const span = document.createElement("span");
      span.textContent = plain(skill);
      if (appliedSkillKeys.has(skillKey(skill))) span.className = "rounded bg-green-100 px-1";
      element.append(span);
    });
  }, [resume, appliedDocumentChanges]);

  const update = (key, value) => setResume((old) => ({ ...old, [key]: value }));
  // A direct edit in the text resume (no uploaded file): saved automatically.
  const editField = (key, value) => {
    if (plain(value) === plain(latest.current.resume?.[key])) return;
    update(key, value);
    requestSave();
  };
  const updateItem = (key, index, field, value) => {
    const items = list(latest.current.resume?.[key]);
    const current = items[index];
    const before = typeof current === "string" ? current : current?.[field];
    if (plain(before) === plain(value)) return;
    update(key, items.map((item, i) => i === index ? (typeof item === "string" ? value : { ...item, [field]: value }) : item));
    requestSave();
  };
  // Everything already added for this job: saved, or approved and not saved
  // yet. Undone changes no longer count.
  const addedChanges = [...appliedDocumentChanges, ...list(resume?.document_changes)]
    .filter((change) => change && !removedIds.includes(change.change_id) && !undoneIds.has(change.change_id));
  const addedChangeKeys = new Set(addedChanges.map(changeKey).filter(Boolean));
  const addedKeys = new Set([...addedChangeKeys, ...list(resume?.skills).map((skill) => `skill:${skillKey(skill)}`)]);
  const offeredKeys = new Set();
  const openChanges = list(pendingSuggestion?.document_changes).filter((change) => {
    if (appliedChangeIds.has(change.change_id) || rejectedChangeIds.has(change.change_id) || undoneIds.has(change.change_id)) return false;
    // The same skill or line added through another place (the chat, a
    // highlight, the gap list) is not offered again, nor offered twice.
    const key = changeKey(change);
    if (key && (addedKeys.has(key) || offeredKeys.has(key))) return false;
    if (key) offeredKeys.add(key);
    return true;
  });
  // A gap is covered once its skill, or a line naming it, has been added for
  // this job (a skill the resume already listed still needs "Show it better").
  const addedGapKeys = new Set(list(guidance?.skill_gaps).filter((item) => addedChangeKeys.has(`skill:${skillKey(item?.skill)}`)
    || addedChanges.some((change) => change.action !== "add_skill" && mentionsSkill(change.content, item?.skill)))
    .map((item) => skillKey(item.skill)));
  // Added as a skill, but no role or project line names it yet: Eve still
  // asks where the candidate used it, and the gap list offers it too.
  const lineTexts = [experienceText(resume), ...addedChanges.filter((change) => change.action !== "add_skill").map((change) => plain(change.content))];
  const needsLineGapKeys = new Set(list(guidance?.skill_gaps)
    .filter((item) => addedChangeKeys.has(`skill:${skillKey(item?.skill)}`) && !lineTexts.some((text) => mentionsSkill(text, item?.skill)))
    .map((item) => skillKey(item.skill)));
  const hasExperienceEntries = list(resume?.work_experience).length > 0 || list(resume?.projects).length > 0;
  // Apply some of Eve's open suggestion. The server turns each approved
  // change into the scored resume, so the editor only records the approval.
  const applyChanges = (ids, { rejectRest, announce = true }) => {
    const wanted = new Set(ids);
    const approved = openChanges.filter((change, index) => wanted.has(change.change_id || `index-${index}`))
      .map((change) => ({ ...change, change_id: change.change_id || newChangeId() }));
    const rest = openChanges.filter((change) => !approved.some((item) => item.change_id === change.change_id));
    if (rejectRest) {
      const restIds = rest.map((change) => change.change_id).filter(Boolean);
      if (restIds.length) setRejectedChangeIds((old) => new Set([...old, ...restIds]));
    }
    setPendingSuggestion(!rejectRest && rest.length ? { ...pendingSuggestion, document_changes: rest } : null);
    if (!approved.length) return [];
    setResume((old) => ({ ...old, document_changes: [...list(old.document_changes), ...approved] }));
    const skills = approved.filter((change) => change.action === "add_skill").map((change) => change.content);
    // An approved skill is the candidate's confirmation of it.
    if (skills.length) setConfirmedSkills((old) => [...old, ...skills.filter((skill) => !old.some((item) => skillKey(item) === skillKey(skill)))]);
    setApplyingSuggestion(true);
    window.setTimeout(() => setApplyingSuggestion(false), 900);
    showUndo(approved);
    requestSave();
    // Once nothing is left on the card, Eve says what went in and goes on
    // to the next step (the line for a skill, or the next gap).
    if (announce && (rejectRest || !rest.length)) {
      askEve(approvalText(approved), { addedChanges: approved, extra: { approved_change_ids: approved.map((change) => change.change_id) } });
    }
    return approved;
  };
  const applySuggestion = (ids, options = {}) => applyChanges(ids ?? openChanges.map((change, index) => change.change_id || `index-${index}`).filter((id) => !previewUnplacedIds.includes(id)), { rejectRest: true, ...options });
  const rejectSuggestion = () => {
    const ids = openChanges.map((change) => change.change_id).filter(Boolean);
    setRejectedChangeIds((old) => new Set([...old, ...ids]));
    setPendingSuggestion(null);
  };
  const rejectOne = (id) => {
    setRejectedChangeIds((old) => new Set([...old, id]));
    const rest = openChanges.filter((change) => change.change_id !== id);
    setPendingSuggestion(rest.length ? { ...pendingSuggestion, document_changes: rest } : null);
  };
  // Take changes back out: unsaved ones simply disappear, saved ones are
  // removed from the document (and the score) by the next save.
  const undo = (ids) => {
    const wanted = new Set(list(ids));
    if (!wanted.size) return;
    setUndoToast(null);
    setResume((old) => ({ ...old, document_changes: list(old.document_changes).filter((change) => !wanted.has(change.change_id)) }));
    setRemovedIds((old) => [...new Set([...old, ...wanted])]);
    setUndoneIds((old) => new Set([...old, ...wanted]));
    requestSave();
  };
  // What the candidate asked Eve to change, applied straight away.
  const applyDirect = (changes) => {
    setResume((old) => ({ ...old, document_changes: [...list(old.document_changes), ...changes] }));
    showUndo(changes);
    requestSave();
  };
  // The section view: remove (✕) or move (↑ ↓) a part of the candidate's
  // own file. Removing something added for this job undoes that change.
  const sectionChange = (node, fields) => ({
    change_id: newChangeId(),
    section: node.section,
    target_entry_identifier: null,
    original_text: plain(node.text),
    content: "",
    candidate_evidence: "Changed by the candidate in the section view",
    requires_approval: true,
    direct: true,
    all_occurrences: false,
    ...fields,
  });
  const removeSectionItem = (node) => {
    if (node.kind === "added") { undo([node.change_id]); return; }
    applyDirect([node.kind === "skill"
      ? sectionChange(node, { action: "remove_text", original_text: plain(node.label), item_key: node.item_key ?? node.key })
      : sectionChange(node, { action: "remove_item", item_key: node.key, item_kind: node.kind })]);
  };
  // "Edit on resume": a box on the page edited or removed in place. The
  // wording is quoted from the page, so the change finds it in the file.
  const editPart = (part, text) => editLine({ kind: "replace", original: plain(part.text), content: text });
  const removePart = (part) => applyDirect([sectionChange(
    { section: part.kind === "skill" ? "skills" : "document", text: part.text },
    { action: "remove_text", original_text: plain(part.text) },
  )]);
  const askEveAbout = (part) => {
    // A whole role or section is named by its label, a line by its words.
    const whole = part.kind === "entry" || part.kind === "section";
    const text = plain(whole ? part.label || part.text : part.text || part.label);
    setChatFocus({ kind: part.kind, section: part.section, text, label: text.slice(0, 80) });
    setChatInput("");
    chatInputRef.current?.focus();
  };
  const moveSectionItem = (node, direction) => applyDirect([sectionChange(node, { action: "move_item", item_key: node.key, item_kind: node.kind, direction })]);
  const appliedSkillChange = (target) => [...appliedDocumentChanges, ...list(resume?.document_changes)]
    .find((change) => change?.action === "add_skill" && skillKey(change.content) === skillKey(target) && !removedIds.includes(change.change_id));
  const sendMessage = async (raw, confirmationState = skillConfirmations) => {
    const message = plain(raw).trim();
    if (!message || chatBusy) return false;
    const approval = /^(yes|yes please|approve|approved|confirm|confirmed|apply)$/i.test(message);
    const rejection = /^(no|cancel|reject|rejected)$/i.test(message);
    // With a skill on the card, Eve's question is where the candidate used it
    // ("Did you use Docker at Acme?"), so yes and no are answers she needs.
    const asksAboutExperience = hasExperienceEntries && openChanges.some((change) => change.action === "add_skill" && !mentionsSkill(experienceText(resume), change.content));
    if (openChanges.length && rejection && asksAboutExperience) {
      // "No" means not in that role: the skill card stays to apply or reject.
      return askEve(message, { confirmationState });
    }
    if (openChanges.length && (approval || rejection)) {
      setChatMessages((old) => [...old, { role: "user", content: message }]);
      if (rejection) {
        rejectSuggestion();
        setChatMessages((old) => [...old, { role: "assistant", content: "Okay, I won't apply those changes." }]);
        return true;
      }
      const approved = applySuggestion(undefined, { announce: false });
      if (!approved.length) {
        setChatMessages((old) => [...old, { role: "assistant", content: "Those changes don't fit into an existing section of your resume, so I left them out. Tell me where they belong and I'll suggest a different wording." }]);
        return true;
      }
      // Applied; Eve says what went in and goes on (the line in a role for
      // a skill, or the next gap).
      return askEve(message, { confirmationState, addedChanges: approved, shown: true, extra: { approved_change_ids: approved.map((change) => change.change_id) } });
    }
    const removal = message.match(/^(?:remove|delete|drop)\s+(.+?)(?:\s+from\s+(?:the\s+)?skills?(?:\s+section)?)?\.?$/i);
    if (removal) {
      const target = removal[1].trim();
      if (hasOriginal) {
        // In the candidate's own file, a skill added here is undone; any
        // other wording is Eve's job (she rewrites the line in place).
        const added = appliedSkillChange(target);
        if (added) {
          undo([added.change_id]);
          setChatMessages((old) => [...old, { role: "user", content: message }, { role: "assistant", content: `Done! I've removed ${added.content} from your skills section.` }]);
          return true;
        }
      } else {
        const current = list(skillsDraftRef.current || resume?.skills);
        const matches = current.filter((skill) => skillKey(skill) === skillKey(target));
        if (matches.length === 1) {
          const next = current.filter((skill) => skillKey(skill) !== skillKey(target));
          skillsDraftRef.current = next;
          update("skills", next);
          setChatMessages((old) => [...old, { role: "user", content: message }, { role: "assistant", content: `Done! I've removed ${matches[0]} from your skills section.` }]);
          requestSave();
          return true;
        }
      }
      // Anything else ("remove the line about X") is Eve's to handle.
    }
    return askEve(message, { confirmationState });
  };
  // One turn with Eve. Changes approved in this same turn (a "yes") are sent
  // as already added, so she moves on instead of offering them again.
  const askEve = async (message, { confirmationState = skillConfirmations, addedChanges = [], shown = false, extra = {} } = {}) => {
    if (!shown) setChatMessages((old) => [...old, { role: "user", content: message }]);
    setChatBusy(true); setChatError(""); setUndoChoices([]);
    try {
      const draft = { ...resume, document_changes: [...list(resume?.document_changes), ...addedChanges] };
      const applied = [...appliedChangeIds, ...addedChanges.map((change) => change.change_id)];
      const { data } = await axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-chat`, { resume: draft, message, confirmation_state: confirmationState, interaction_state: { applied_change_ids: applied, rejected_change_ids: [...rejectedChangeIds] }, ...extra });
      setChatMessages((old) => [...old, { role: "assistant", content: data.message }]);
      setUndoChoices(list(data?.undo_options));
      // "Undo that" / "undo all": Eve names the changes; they come out
      // exactly as with the Undo button.
      const undoIds = list(data?.undo_change_ids);
      if (undoIds.length) undo(undoIds);
      // An edit the candidate spelled out (rename, fix a typo, remove a
      // line) is done at once, with Undo; Eve's own ideas wait for approval.
      const directIds = new Set(list(data?.direct_change_ids));
      const direct = list(data?.document_changes).filter((change) => directIds.has(change.change_id));
      if (direct.length) applyDirect(direct);
      const suggested = list(data?.document_changes).filter((change) => !directIds.has(change.change_id));
      setPendingSuggestion((old) => mergeSuggestion(old, { ...data, document_changes: suggested }));
      setMobileTab("eve");
      return true;
    } catch (e) {
      setChatError(apiMessage(e, "Eve is unavailable right now. Your draft is unchanged."));
      return false;
    }
    finally { setChatBusy(false); }
  };
  const sendChat = async (event) => {
    event?.preventDefault();
    const message = chatInput.trim();
    if (chatBusy) return;
    if (chatFocus) {
      // About the part they picked; Enter alone asks Eve what it is.
      const focus = chatFocus;
      setChatFocus(null); setChatInput("");
      await askEve(message || `About "${focus.label}"`, { extra: { focus: { kind: focus.kind, section: focus.section, text: focus.text, ask_only: !message } } });
      return;
    }
    if (!message) return;
    setChatInput("");
    await sendMessage(message);
  };
  const visibleUndoChoices = undoChoices.filter((choice) => !removedIds.includes(choice.change_id));
  const toggleUndoChoice = (id) => setUndoChoices((old) => old.map((choice) => (choice.change_id === id ? { ...choice, checked: !choice.checked } : choice)));
  const undoPicked = async () => {
    const ids = visibleUndoChoices.filter((choice) => choice.checked).map((choice) => choice.change_id);
    if (!ids.length || chatBusy) return;
    await askEve(ids.length === 1 ? "Undo the change I picked" : `Undo the ${ids.length} changes I picked`, { extra: { undo_change_ids: ids } });
  };
  // A gap above the chat, answered in one click; Eve proposes the change.
  const actOnGap = async (item, kind) => {
    const key = skillKey(item.skill);
    let confirmations = skillConfirmations;
    if (kind === "have") {
      const evidence = list(item.candidate_evidence).length ? item.candidate_evidence : [CONFIRMED_EVIDENCE];
      confirmations = { ...skillConfirmations, [key]: { status: "confirmed", evidence } };
    } else if (kind === "lack") {
      confirmations = { ...skillConfirmations, [key]: { status: "denied", evidence: [] } };
    }
    setSkillConfirmations(confirmations);
    setGapRequests((old) => ({ ...old, [key]: kind }));
    const sent = await sendMessage(gapActionMessage(item.skill, kind), confirmations);
    if (!sent) setGapRequests((old) => { const next = { ...old }; delete next[key]; return next; });
  };
  // A line the candidate rewrote directly on their resume page.
  const editLine = (plan) => {
    if (plan.kind === "update") {
      setResume((old) => ({ ...old, document_changes: list(old.document_changes).map((item) => item.change_id === plan.changeId ? { ...item, content: plan.content } : item) }));
    } else {
      const pageEdit = {
        change_id: newChangeId(),
        section: "document",
        action: "replace_text",
        original_text: plan.original,
        content: plan.content,
        candidate_evidence: "Edited by the candidate on their resume",
        requires_approval: true,
      };
      setResume((old) => ({ ...old, document_changes: [...list(old.document_changes), pageEdit] }));
      showUndo([pageEdit]);
    }
    requestSave();
  };
  const save = async () => {
    if (savingRef.current) { saveQueuedRef.current = true; return; }
    const state = latest.current;
    if (!state.resume) return;
    savingRef.current = true;
    setSaving(true); setSaveState("saving"); setError(""); setClaimWarning("");
    let saved = false;
    try {
      // The first save consumes the charged claim. Every later save must use
      // a fresh, server-issued editor_repeat claim for this entitlement.
      let claimId = state.fixCreditClaimId;
      if (!claimId) {
        const { data: credit } = await axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-fix-credit-claim`);
        claimId = credit.claim_id;
        setFixCreditClaimId(claimId);
      }
      // Every skill the candidate confirmed goes along; the server ignores
      // any that are no longer missing for this job.
      const validConfirmedSkills = list(state.confirmedSkills);
      const sentChanges = list(state.resume.document_changes);
      const sentSkills = skillsDraftRef.current;
      const sentRemoved = list(state.removedIds);
      const newChanges = sentChanges.filter((change) => !state.appliedChangeIds.has(change.change_id));
      const postSave = (claim, config) => axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/match-improvement`, { profile_updates: { ...state.resume, skills: sentSkills, document_changes: sentChanges }, fix_credit_claim_id: claim, confirmed_skills: validConfirmedSkills, confirmation_state: state.skillConfirmations, rejected_change_ids: [...state.rejectedChangeIds], removed_change_ids: sentRemoved }, config);
      let data;
      try {
        ({ data } = await postSave(claimId, { __eveSilentError: true }));
      } catch (e) {
        // A claim an earlier save already used (a reopened or refreshed
        // editor): get a fresh one, free for this job, and save again.
        if (e?.response?.status !== 403 || e.response.data?.detail?.code !== "resume_fix_claim_used") throw e;
        const { data: fresh } = await axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-fix-credit-claim`);
        claimId = fresh?.claim_id;
        setFixCreditClaimId(claimId);
        ({ data } = await postSave(claimId));
      }
      saved = true;
      // The claim in the editor's link is used now; a reload must not send it again.
      if (window.location.search.includes("fix_credit_claim_id")) {
        const url = new URL(window.location.href);
        url.searchParams.delete("fix_credit_claim_id");
        window.history.replaceState(window.history.state, "", url.toString());
      }
      // Resume edits are recommendation-scoped. The returned scoped metadata
      // is the authoritative post-save editor state.
      setAppliedDocumentChanges(list(data?.recommendation_resume?.applied_document_changes));
      setAppliedChangeIds(new Set(data?.recommendation_resume?.applied_document_change_ids || []));
      if (sentRemoved.length) setRemovedIds((old) => old.filter((id) => !sentRemoved.includes(id)));
      // Changes that do not fit into an existing section of the resume are
      // left out by the server; drop them from the draft and say so.
      const unplaced = new Set(list(data?.unplaced_change_ids).map(String));
      const keepPlaced = (changes) => list(changes).filter((change) => !unplaced.has(String(change?.change_id)));
      setUnplacedNotice(sentChanges.filter((change) => unplaced.has(String(change?.change_id))).map(changeLabel).filter(Boolean));
      if (unplaced.size) setRejectedChangeIds((old) => new Set([...old, ...unplaced]));
      // Adopt the server's copy, except for anything edited while this save
      // was running: that edit wins and the queued save sends it.
      const skillsUntouched = skillsDraftRef.current === sentSkills;
      const savedResume = data?.recommendation_resume?.parsed_resume;
      const canonicalSkills = data?.profile?.keySkills ?? data?.profile?.skills;
      const nextSkills = savedResume && typeof savedResume === "object" ? list(savedResume.skills) : Array.isArray(canonicalSkills) ? canonicalSkills : null;
      if (nextSkills && skillsUntouched) skillsDraftRef.current = nextSkills;
      setResume((old) => {
        const next = { ...old, document_changes: keepPlaced(old.document_changes) };
        if (savedResume && typeof savedResume === "object") {
          Object.entries(savedResume).forEach(([key, value]) => {
            if (key !== "skills" && key !== "document_changes" && old[key] === state.resume[key]) next[key] = value;
          });
        }
        if (nextSkills && skillsUntouched) next.skills = nextSkills;
        return next;
      });
      const stillMissing = visibleGapItems(data?.skill_gaps, []).map((item) => skillKey(item.skill));
      // Sent confirmations are done once the skill is no longer missing; any
      // made while this save ran are kept for the next one.
      setConfirmedSkills((old) => old.filter((skill) => !validConfirmedSkills.includes(skill) || stillMissing.includes(skillKey(skill))));
      setGuidance((old) => old ? { ...old, match_score: data.match_score ?? old.match_score, skill_gaps: data?.skill_gaps ? list(data.skill_gaps) : old.skill_gaps, recommendation_resume: { ...(old.recommendation_resume || {}), exists: true } } : old);
      const nextScore = score(data?.match_score);
      if (nextScore != null) setScores((old) => ({ previous: old.current, current: nextScore }));
      const placed = newChanges.filter((change) => !unplaced.has(String(change.change_id)));
      const before = state.scores.current;
      setImpact({
        delta: nextScore != null && before != null ? nextScore - before : null,
        // Only an added skill can need more evidence; a removal or a rewrite
        // that leaves the score flat needs no explanation.
        addedSkill: placed.some((change) => change.action === "add_skill"),
        label: placed.length ? summarizeChanges(placed) : sentRemoved.length ? (sentRemoved.length === 1 ? "Undid a change" : `Undid ${sentRemoved.length} changes`) : "Saved your edits",
      });
      // The claim used above is consumed by the successful save.
      setFixCreditClaimId(null);
      setResult(data);
      // The editor is opened in its own tab. Notify the dashboard tab to
      // discard its cached profile and load the persisted canonical payload.
      if (window.opener && data.profile) {
        window.opener.postMessage({ type: "eve:candidate-profile-updated", candidateId, profile: data.profile }, window.location.origin);
      }
      // Rotate before the next save; the claim just used is now consumed.
      try {
        const { data: nextCredit } = await axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-fix-credit-claim`);
        // A subscriber needs no claim to save.
        if (!nextCredit?.claim_id && !nextCredit?.is_subscribed) throw new Error("The next resume-fix claim was not issued.");
        setFixCreditClaimId(nextCredit.claim_id);
        latest.current = { ...latest.current, fixCreditClaimId: nextCredit.claim_id };
      } catch {
        latest.current = { ...latest.current, fixCreditClaimId: null };
        setClaimWarning("Your changes were saved. The next save will request a new claim.");
      }
    } catch (e) {
      if (e?.response?.status === 403 && e.response.data?.detail?.code === "resume_fix_credits_insufficient") {
        window.opener?.postMessage({ type: "eve:resume-fix-credits-insufficient" }, window.location.origin);
      }
      if (!saved) {
        // The server may have used the claim before the save failed; retrying
        // with it would be refused. The next attempt (Retry save included)
        // asks for a fresh one, free for a job this editor is already open for.
        setFixCreditClaimId(null);
        latest.current = { ...latest.current, fixCreditClaimId: null };
      }
      setError(apiMessage(e, "Could not save your resume. Your draft is still available."));
    }
    finally {
      savingRef.current = false; setSaving(false);
      if (saveQueuedRef.current) {
        saveQueuedRef.current = false;
        requestSave();
      } else {
        setSaveState(saved ? "saved" : "error");
      }
    }
  };
  const saveRef = React.useRef(save);
  saveRef.current = save;
  React.useEffect(() => {
    if (!saveRequest) return undefined;
    const timer = window.setTimeout(() => { saveRef.current(); }, AUTO_SAVE_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [saveRequest]);
  if (error && !resume) return <main className="p-8 text-red-700"><p>{error}</p>{candidateId && recommendationId && <button type="button" data-testid="resume-load-retry" onClick={() => setLoadAttempt((value) => value + 1)} className="mt-4 rounded-lg bg-[#70659A] px-4 py-2 text-sm text-white">Try again</button>}</main>;
  if (!resume) return <EditorSkeleton />;
  const readOnly = hasOriginal;
  const renderEntries = (key) => list(resume[key]).map((item, index) => {
    const text = sectionText(item); const titleField = typeof item === "string" ? "value" : (item.title != null ? "title" : item.role != null ? "role" : item.degree != null ? "degree" : item.name != null ? "name" : "company");
    const detailField = item?.description != null ? "description" : item?.responsibilities != null ? "responsibilities" : item?.details != null ? "details" : item?.institution != null ? "institution" : "description";
    const changed = appliedDocumentChanges.some((change) => change.section === key && plain(change.content).trim() && `${text.title}\n${text.detail}`.toLowerCase().includes(plain(change.content).trim().toLowerCase()));
    return <div className={`mb-4 ${changed ? "rounded bg-green-100" : ""}`} key={`${key}-${index}`}><Editable readOnly={readOnly} value={text.title} onChange={(v) => updateItem(key, index, titleField, v)} className="font-semibold" multiline testId={`${key}-${index}-title`} />
      {typeof item !== "string" && <Editable readOnly={readOnly} value={text.detail} onChange={(v) => updateItem(key, index, detailField, v)} className="mt-1 whitespace-pre-wrap text-slate-700" multiline testId={`${key}-${index}-detail`} />}</div>;
  });
  const renderSkills = () => readOnly
    ? <div ref={skillsPreviewRef} data-testid="resume-skills" className="mt-2 leading-6" />
    : <div
      ref={skillsPreviewRef}
      data-testid="resume-skills"
      contentEditable
      suppressContentEditableWarning
      role="textbox"
      aria-multiline="true"
      onBlur={(event) => {
        const skills = parseSkills(event.currentTarget.innerText);
        const before = list(skillsDraftRef.current);
        skillsDraftRef.current = skills;
        update("skills", skills);
        // Typing a skill in is the candidate's own confirmation of it.
        const typed = skills.filter((skill) => !before.some((item) => skillKey(item) === skillKey(skill)));
        if (typed.length) setConfirmedSkills((old) => [...old, ...typed.filter((skill) => !old.some((item) => skillKey(item) === skillKey(skill)))]);
        if (skills.length !== before.length || skills.some((skill, index) => skill !== before[index])) requestSave();
      }}
      className="mt-2 leading-6 outline-none rounded hover:bg-slate-50 focus:bg-amber-50 focus:ring-1 focus:ring-amber-300"
    />;
  const unsavedChanges = list(resume.document_changes).filter((item) => item?.change_id && !appliedChangeIds.has(item.change_id));
  const downloadUrl = result?.resume_download_url || `/candidate/${candidateId}/jobs/${recommendationId}/resume/download`;
  const canDownload = Boolean(result || guidance?.recommendation_resume?.exists) && !saving && saveState !== "pending" && saveState !== "saving";
  const download = async () => {
    if (!canDownload || saving || saveState === "pending" || saveState === "saving") return;
    try {
      const response = await axios.get(`${API}${downloadUrl}`, { responseType: "blob" });
      // A Word resume stays a Word file.
      const extension = String(response.data?.type || "").includes("wordprocessingml") ? "docx" : "pdf";
      const url = URL.createObjectURL(response.data);
      const disposition = response.headers?.["content-disposition"] || "";
      const matchedFilename = disposition.match(/filename="?([^";]+)"?/i)?.[1];
      const anchor = document.createElement("a"); anchor.href = url; anchor.download = matchedFilename || `updated-resume.${extension}`;
      document.body.appendChild(anchor); anchor.click(); anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      const notification = {
        type: "eve:application-resume-persisted",
        notificationId: typeof crypto?.randomUUID === "function"
          ? crypto.randomUUID()
          : `${Date.now()}-${Math.random().toString(36).slice(2)}`,
        candidateId,
        timestamp: Date.now(),
      };
      // Notify a same-document Dashboard as well as the existing cross-document
      // transports. Custom events do not cross tabs, so the transports below
      // remain necessary for independently opened editor windows.
      window.dispatchEvent(new CustomEvent("eve:application-resume-persisted", {
        detail: notification,
      }));
      window.opener?.postMessage(notification, window.location.origin);
      if (typeof BroadcastChannel !== "undefined") {
        const channel = new BroadcastChannel("eve-candidate-documents");
        channel.postMessage(notification);
        channel.close();
      }
      try {
        window.localStorage.setItem("eve:application-resume-persisted", JSON.stringify(notification));
      } catch {
        // Cross-document postMessage/BroadcastChannel notifications remain sufficient.
      }
    } catch {
      // The API error handler has already told the candidate what went wrong.
    }
  };
  const gapByKey = new Map(skillGaps.map((item) => [skillKey(item.skill), item]));
  const progress = baselineGapKeys ? {
    total: baselineGapKeys.length,
    addressed: baselineGapKeys.filter((key) => {
      const gap = gapByKey.get(key);
      return !gap || gap.classification === "matched" || skillConfirmations[key]?.status === "denied" || addedGapKeys.has(key);
    }).length,
  } : null;
  const lastMessage = chatMessages[chatMessages.length - 1];
  const showQuickReplies = !chatBusy && !openChanges.length && lastMessage?.role === "assistant" && isYesNoQuestion(plain(lastMessage.content));
  const saveStatus = {
    idle: "Changes save automatically",
    pending: "Saving…",
    saving: "Saving…",
    saved: "All changes saved",
    error: "Not saved",
  }[saveState];
  const tabClass = (tab) => `flex-1 rounded-lg px-3 py-2 text-sm font-medium ${mobileTab === tab ? "bg-white text-slate-900 shadow" : "text-slate-600"}`;
  return <main className="min-h-screen bg-slate-100 p-4 pb-24 text-slate-900 md:p-8" data-testid="resume-editor-page">
    <header className="mx-auto mb-4 flex max-w-[1500px] flex-wrap items-center justify-between gap-3"><div><p className="text-lg font-semibold">Tailor Your Resume for This Job</p><p className="text-xs text-slate-500">Every change you approve is written into your resume, saved and scored automatically.</p>{remainingCredits != null && <p data-testid="resume-fix-credit-balance" className="mt-1 text-xs font-medium text-slate-700">{remainingCredits} {initialCreditPhase === "starter" ? "starter" : "daily"} credits remaining</p>}</div><div className="flex items-center gap-3"><span data-testid="resume-save-status" className={`text-xs font-medium ${saveState === "error" ? "text-red-700" : "text-slate-600"}`}>{saveStatus}</span>{saveState === "error" && <button type="button" onClick={() => saveRef.current()} disabled={saving} className="rounded-lg bg-[#70659A] px-4 py-2 text-sm font-medium text-white disabled:opacity-50">Retry save</button>}<button type="button" data-testid="resume-editor-back" onClick={() => window.history?.back?.()} className="rounded-lg bg-black/[.05] px-5 py-2.5 text-sm font-medium text-slate-700">Back</button></div></header>
    <MatchScoreBar baseline={baselineScore} previous={scores.previous} current={scores.current} updating={saving || saveState === "pending"} impact={impact} progress={progress} result={result} experienceRequirement={guidance?.experience_requirement} experienceYears={resume.experience_years} canDownload={canDownload} onDownload={download} canApply={Boolean(guidance?.job_url)} onApply={() => openApplication({ ...guidance, id: guidance?.id || recommendationId, job_id: params.get("job_id") })} />
    <div className="mx-auto mb-4 flex max-w-[1500px] gap-1 rounded-xl bg-slate-200 p-1 lg:hidden" role="tablist" data-testid="resume-mobile-tabs">
      <button type="button" role="tab" aria-selected={mobileTab === "resume"} onClick={() => setMobileTab("resume")} className={tabClass("resume")}>Your resume</button>
      <button type="button" role="tab" aria-selected={mobileTab === "eve"} onClick={() => setMobileTab("eve")} className={tabClass("eve")}>Gaps &amp; Eve{openChanges.length ? ` (${openChanges.length})` : ""}</button>
    </div>
    <div className="mx-auto grid max-w-[1500px] gap-6 lg:grid-cols-[minmax(320px,40%)_minmax(0,60%)]">
      <article className={`order-2 bg-white shadow-lg transition-shadow ${mobileTab === "resume" ? "" : "hidden"} lg:block ${hasOriginal ? "p-4 md:p-6" : "min-h-[1056px] px-8 py-12 md:px-16"} ${applyingSuggestion ? "ring-2 ring-[#70659A] shadow-xl" : ""}`} data-testid="resume-document">
        {applyingSuggestion && <div className="mb-4 flex items-center gap-2 rounded-lg bg-violet-50 px-3 py-2 text-xs text-violet-800" role="status"><span className="inline-block h-2 w-2 animate-pulse rounded-full bg-violet-600" /> Eve is placing the approved update in the correct section…</div>}
        {unplacedNotice.length > 0 && <p className="mb-4 rounded bg-amber-50 p-3 text-sm text-amber-900" data-testid="resume-unplaced-notice">{unplacedNotice.length === 1 ? `"${unplacedNotice[0]}" doesn't fit into an existing section of your resume, so it was left out.` : `${unplacedNotice.length} changes don't fit into existing sections of your resume, so they were left out: ${unplacedNotice.map((item) => `"${item}"`).join(", ")}.`} Ask Eve for a shorter wording or a different place for it.</p>}
        {hasOriginal && <ResumeCanvas candidateId={candidateId} recommendationId={recommendationId} changes={unsavedChanges} previewChanges={openChanges} removedIds={removedIds} savedChanges={appliedDocumentChanges} refreshKey={result} onEditLine={editLine} onUnavailable={() => setOriginalMissing(true)} onUndo={undo} onAcceptPreview={(id) => applyChanges([id], { rejectRest: false })} onRejectPreview={rejectOne} onRendered={(draft) => setPreviewUnplacedIds(list(draft?.unplaced_change_ids))} onEditPart={editPart} onRemovePart={removePart} onAskEve={askEveAbout} />}
        {originalMissing && <p className="mb-4 rounded bg-amber-50 p-3 text-sm text-amber-800" data-testid="resume-original-missing">We couldn't find your uploaded resume file, so it can't be edited directly. Upload your resume again from your profile to edit it here; until then you can edit the text below.</p>}
        <details open={!hasOriginal} className={hasOriginal ? "mt-6 rounded-lg border bg-slate-50 p-4" : ""} data-testid="resume-text-editor">
        <summary className={hasOriginal ? "cursor-pointer text-sm font-medium text-slate-700" : "sr-only"}>What Eve reads from your resume (used for job matching)</summary>
        {hasOriginal && <p className="mt-2 text-xs text-slate-500" data-testid="resume-text-readonly">This updates on its own from your resume. To change something, edit a line on your resume above or ask Eve.</p>}
        <header className="border-b-2 border-slate-800 pb-5 text-center"><Editable readOnly={readOnly} value={resume.name} onChange={(v) => editField("name", v)} className="text-3xl font-bold tracking-wide" testId="resume-name" /><Editable readOnly={readOnly} value={resume.headline} onChange={(v) => editField("headline", v)} className="mt-1 text-lg text-slate-600" testId="resume-headline" /><Editable readOnly={readOnly} value={[resume.location, resume.email, resume.phone].filter(Boolean).join(" | ")} onChange={(v) => { if (v === [resume.location, resume.email, resume.phone].filter(Boolean).join(" | ")) return; const [location, email, phone] = v.split("|").map((x) => x.trim()); setResume((old) => ({ ...old, location, email, phone })); requestSave(); }} className="mt-2 text-sm text-slate-600" testId="resume-contact" /></header>
        <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">PROFESSIONAL SUMMARY</h2><Editable readOnly={readOnly} value={resume.bio} onChange={(v) => editField("bio", v)} className={`mt-3 whitespace-pre-wrap leading-6 ${appliedDocumentChanges.some((change) => change.section === "summary") ? "rounded bg-green-100" : ""}`} multiline testId="resume-summary" /></section>
        <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">SKILLS</h2>{renderSkills()}</section>
        <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">PROFESSIONAL EXPERIENCE</h2><div className="mt-3">{renderEntries("work_experience")}</div></section>
        {list(resume.projects).length > 0 && <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">PROJECTS</h2><div className="mt-3">{renderEntries("projects")}</div></section>}
        <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">EDUCATION</h2><div className="mt-3">{renderEntries("education")}</div></section>
        {list(resume.certifications).length > 0 && <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">CERTIFICATIONS</h2><Editable readOnly={readOnly} value={list(resume.certifications).join(" • ")} onChange={(v) => editField("certifications", v.split(/[,•\n]/).map((x) => x.trim()).filter(Boolean))} className="mt-3" multiline testId="resume-certifications" /></section>}
        </details>
      </article>
      <aside className={`order-1 space-y-4 ${mobileTab === "eve" ? "" : "hidden"} lg:block`}>
        {hasOriginal && <ResumeSections candidateId={candidateId} recommendationId={recommendationId} changes={unsavedChanges} removedIds={removedIds} refreshKey={result} disabled={saving} onRemove={removeSectionItem} onMove={moveSectionItem} onEditField={editPart} onRemoveField={removePart} />}
        <SkillGapPanel skillGaps={skillGaps.map((item) => ({ ...item, skillKey: skillKey(item.skill) }))} confirmations={skillConfirmations} requests={gapRequests} added={addedGapKeys} needsLine={needsLineGapKeys} onAction={actOnGap} disabled={chatBusy || chatLoading} progress={progress} />
        <section className="flex max-h-[75vh] min-h-[480px] flex-col rounded-xl bg-white p-5 shadow-sm" data-testid="eve-chat-panel">
          <div className="flex items-start justify-between gap-3"><div><p className="text-base font-semibold">AI Chat - Eve</p><p className="mt-1 text-xs text-slate-600">Eve suggests changes for this job and previews them on your resume. Nothing is applied until you approve it.</p></div><button type="button" data-testid="eve-chat-reset" onClick={resetChat} disabled={chatBusy || chatLoading} className="shrink-0 rounded-lg bg-black/[.05] px-3 py-1.5 text-xs text-slate-700 disabled:opacity-50">Start over</button></div>
          <div className="min-h-0 flex-1 space-y-3 overflow-y-auto py-4" data-testid="eve-chat-history">{chatLoading && chatMessages.length === 0 && <p className="text-xs text-slate-500" data-testid="eve-chat-loading">Eve is comparing your resume with this job…</p>}{!chatLoading && chatMessages.length === 0 && <p className="rounded-lg bg-[#EEEAF8] p-3 text-sm">Tell me which part of your resume you would like to improve for this job.</p>}{chatMessages.map((item, index) => <div key={item.id || index} className={`whitespace-pre-wrap rounded-lg p-3 text-sm ${item.role === "user" ? "ml-6 bg-slate-100" : "mr-6 bg-[#EEEAF8]"}`}>{item.content}</div>)}{chatBusy && <p className="text-xs text-slate-500">Eve is thinking...</p>}</div>
          {openChanges.length > 0 && <ResumeSuggestionCard suggestion={{ ...pendingSuggestion, document_changes: openChanges }} onApply={(ids) => applySuggestion(ids)} onReject={rejectSuggestion} disabled={chatBusy} unplacedIds={previewUnplacedIds} />}
          {visibleUndoChoices.length > 0 && <div className="mb-2 rounded-lg border bg-white p-3 text-sm" data-testid="eve-undo-options"><p className="mb-1 text-xs font-medium text-slate-600">Pick what to undo</p>{visibleUndoChoices.map((choice) => <label key={choice.change_id} className="flex items-start gap-2 py-1"><input type="checkbox" className="mt-1" checked={!!choice.checked} onChange={() => toggleUndoChoice(choice.change_id)} data-testid="eve-undo-option" /><span>{choice.label}</span></label>)}<div className="mt-2 flex gap-2"><button type="button" onClick={undoPicked} disabled={chatBusy || !visibleUndoChoices.some((choice) => choice.checked)} className="rounded-lg bg-[#70659A] px-3 py-1 text-xs text-white disabled:opacity-50" data-testid="eve-undo-selected">Undo selected</button><button type="button" onClick={() => setUndoChoices([])} className="rounded-lg px-3 py-1 text-xs text-slate-600 hover:bg-slate-100">Cancel</button></div></div>}
          {chatFocus && <div className="mb-2 flex items-center justify-between gap-2 rounded-lg bg-[#EEEAF8] px-3 py-1 text-xs text-[#2E2650]" data-testid="eve-chat-focus"><span className="truncate">About: “{chatFocus.label}”</span><button type="button" onClick={() => setChatFocus(null)} aria-label="Stop asking about this part" className="px-1">✕</button></div>}
          {showQuickReplies && <div className="mb-2 flex flex-wrap gap-2" data-testid="eve-quick-replies">{QUICK_REPLIES.map((reply) => <button type="button" key={reply} onClick={() => sendMessage(reply)} className="rounded-full bg-[#EEEAF8] px-3 py-1 text-xs font-medium text-[#2E2650] hover:bg-[#E0DAF3]">{reply}</button>)}</div>}
          <form onSubmit={sendChat} className="flex gap-2"><input ref={chatInputRef} value={chatInput} onChange={(event) => setChatInput(event.target.value)} placeholder={chatFocus ? "Ask about this part, or press Enter" : "Ask Eve about this job or your resume..."} className="min-w-0 flex-1 rounded-lg border px-3 py-2 text-sm" aria-label="Message Eve" /><button type="submit" disabled={chatBusy || (!chatInput.trim() && !chatFocus)} className="rounded-lg bg-[#70659A] px-4 py-2 text-sm text-white disabled:opacity-50">Send</button></form>
          {chatError && <p className="mt-2 text-xs text-red-700">{chatError}</p>}
        </section>
        {result && (result.newly_matched_skills?.length > 0 || result.remaining_missing_skills?.length > 0) && <section className="rounded-xl bg-emerald-50 p-4 text-xs text-slate-700" data-testid="resume-save-result">{result.newly_matched_skills?.length > 0 && <p>Newly matched: {result.newly_matched_skills.join(", ")}</p>}{result.remaining_missing_skills?.length > 0 && <p className="mt-1">Remaining gaps: {result.remaining_missing_skills.join(", ")}</p>}</section>}
        {applicationFollowUpModal}{jobLink.modal}</aside>
    </div>{claimWarning && <p className="mx-auto mt-4 max-w-[1180px] text-sm text-amber-700" data-testid="resume-claim-warning">{claimWarning}</p>}{error && <p className="mx-auto mt-4 max-w-[1180px] text-sm text-red-700" data-testid="resume-save-error">{error}</p>}
    <UndoToast key={undoToast?.key} toast={undoToast} onUndo={() => undo(undoToast?.ids)} onDismiss={() => setUndoToast(null)} />
  </main>;
}
