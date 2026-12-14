import React from "react";
import axios from "axios";
import { useSearchParams } from "react-router-dom";
import { API } from "../lib/apiConfig";
import { useApplicationFollowUp } from "../components/ApplicationFollowUp";
import SkillGapPanel from "../components/SkillGapPanel";
import ResumeSuggestionCard from "../components/ResumeSuggestionCard";
import ResumeCanvas from "../components/ResumeCanvas";
const plain = (value) => (value == null ? "" : String(value));
const list = (value) => Array.isArray(value) ? value : [];
const skillKey = (value) => plain(value).trim().toLowerCase();
const parseSkills = (value) => plain(value).split(/[,;|\n\u2022]+/).map((item) => item.trim()).filter(Boolean);
const score = (value) => value == null || !Number.isFinite(Number(value)) ? null : Math.round(Number(value) * (Number(value) <= 1 ? 100 : 1));
const visibleGapItems = (gaps, selected) => list(gaps).filter((item) =>
  ["missing", "partially_matched"].includes(item?.classification)
  && !list(selected).some((skill) => skillKey(skill) === skillKey(item?.skill))
);
const apiMessage = (error, fallback) => {
  const detail = error?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail.message === "string") return detail.message;
  if (typeof error?.message === "string" && error.message !== "Network Error") return error.message;
  return fallback;
};

const shorten = (value, max = 120) => {
  const text = plain(value).replace(/\s+/g, " ").trim();
  if (text.length <= max) return text;
  const clipped = text.slice(0, max + 1).replace(/\s+\S*$/, "").replace(/[,:;\s]+$/, "");
  return `${clipped}.`;
};

const conciseSummary = (value) => {
  const sentences = plain(value).replace(/\s+/g, " ").trim().split(/(?<=[.!?])\s+/).filter(Boolean);
  return shorten(sentences.slice(0, 2).join(" "), 220);
};

const bulletize = (value, limit = 3, maxLength = 120) => {
  const source = Array.isArray(value) ? value.join("\n") : plain(value);
  const points = source
    .replace(/^[•\-]\s*/gm, "")
    .split(/\n+|(?<=[.!?])\s+/)
    .map((item) => shorten(item, maxLength).replace(/[.]+$/, ""))
    .filter(Boolean)
    .slice(0, limit);
  return points.map((item) => `• ${item}.`).join("\n");
};

const atsEntry = (item, limit, maxLength) => {
  if (typeof item === "string") return bulletize(item, limit, maxLength);
  if (!item || typeof item !== "object") return item;
  const detailKey = item.description != null ? "description" : item.responsibilities != null ? "responsibilities" : item.details != null ? "details" : null;
  return detailKey ? { ...item, [detailKey]: bulletize(item[detailKey], limit, maxLength) } : item;
};

const makeAtsDraft = (resume, sections) => ({
  ...resume,
  bio: sections.summary ? conciseSummary(resume.bio) : resume.bio,
  work_experience: sections.experience ? list(resume.work_experience).map((item) => atsEntry(item, 3, 120)) : resume.work_experience,
  projects: sections.projects ? list(resume.projects).map((item) => atsEntry(item, 1, 130)) : resume.projects,
});

function Editable({ value, onChange, className = "", multiline = false, testId }) {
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

function sectionText(item) {
  if (typeof item === "string") return { title: item, detail: "" };
  return { title: item?.title || item?.role || item?.degree || item?.name || item?.company || "", detail: item?.description || item?.responsibilities || item?.details || item?.institution || "" };
}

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
  const { openApplication, applicationFollowUpModal } = useApplicationFollowUp(candidateId);
  // This is the server-authoritative list used for confirmation payloads.
  // guidance.missing_skills may intentionally hide skills selected in the UI.
  const [missingSkills, setMissingSkills] = React.useState([]);
  const [saving, setSaving] = React.useState(false);
  const savingRef = React.useRef(false);
  const [result, setResult] = React.useState(null);
  const [claimWarning, setClaimWarning] = React.useState("");
  const [newlyAddedSkills, setNewlyAddedSkills] = React.useState([]);
  const [error, setError] = React.useState("");
  const chatStorageKey = `eve:resume-chat:${candidateId || "unknown"}:${recommendationId || "unknown"}`;
  // The Fix My Resume conversation is stored on the server, one session per
  // job, so it survives reloads and other devices and stays separate from
  // Eve's main chat.
  const [chatMessages, setChatMessages] = React.useState([]);
  const [chatLoading, setChatLoading] = React.useState(true);
  const [chatInput, setChatInput] = React.useState("");
  const [chatBusy, setChatBusy] = React.useState(false);
  const [chatError, setChatError] = React.useState("");
  const [pendingSuggestion, setPendingSuggestion] = React.useState(null);
  const [applyingSuggestion, setApplyingSuggestion] = React.useState(false);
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
  // current parsed list outside render state so Save never posts a stale array.
  const skillsDraftRef = React.useRef([]);
  const previous = score(params.get("previous_match_score"));
  const skillGaps = list(guidance?.skill_gaps);
  const gapGroups = React.useMemo(() => ({
    matched: skillGaps.filter((item) => item.classification === "matched"),
    missing: skillGaps.filter((item) => item.classification === "missing"),
    partiallyMatched: skillGaps.filter((item) => item.classification === "partially_matched"),
    underrepresented: skillGaps.filter((item) => item.classification === "underrepresented"),
  }), [skillGaps]);
  const confirmSkill = (item) => setSkillConfirmations((old) => ({
    ...old,
    [skillKey(item.skill)]: { status: "confirmed", evidence: item.candidate_evidence || [] },
  }));
  const loadChat = React.useCallback(async () => {
    if (!candidateId || !recommendationId) return;
    setChatLoading(true); setChatError("");
    try {
      const { data } = await axios.get(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-chat`, { __eveSilentError: true });
      setChatMessages(list(data?.messages).filter((item) => item && ["user", "assistant"].includes(item.role) && typeof item.content === "string"));
      const pending = data?.pending_suggestion;
      const openChanges = list(pending?.document_changes).filter((change) => !appliedIdsRef.current.has(change.change_id) && !rejectedIdsRef.current.has(change.change_id));
      setPendingSuggestion(openChanges.length && pending?.resume_changes ? { ...pending, document_changes: openChanges } : null);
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
    axios.get(`${API}/candidate/${candidateId}/jobs/${recommendationId}/match-improvement`)
      .then(({ data }) => {
        const existing = list(data.resume?.skills);
        const mergedSkills = [...existing, ...selectedSkills.filter((skill) => !existing.some((item) => plain(item).trim().toLowerCase() === plain(skill).trim().toLowerCase()))];
        const draft = makeAtsDraft({ ...data.resume, skills: mergedSkills }, { summary: true, experience: true, projects: true });
        skillsDraftRef.current = mergedSkills;
        setResume(draft);
        const jdSkills = list(data.required_skills);
        const missingSkills = visibleGapItems(data.skill_gaps, selectedSkills).map((item) => item.skill).filter(Boolean);
        setMissingSkills(missingSkills);
        setGuidance({ ...data, required_skills: jdSkills, skill_gaps: list(data.skill_gaps), missing_skills: missingSkills.filter((skill) => !selectedSkills.some((selected) => skillKey(selected) === skillKey(skill))) });
        setSkillConfirmations(data.recommendation_resume?.confirmation_state || {});
        setAppliedChangeIds(new Set(data.recommendation_resume?.applied_document_change_ids || []));
        setAppliedDocumentChanges(list(data.recommendation_resume?.applied_document_changes));
        setRejectedChangeIds(new Set(data.recommendation_resume?.confirmation_state?.rejected_change_ids || []));
      })
      .catch((e) => setError(apiMessage(e, "Unable to load your resume.")));
  }, [candidateId, recommendationId, selectedSkills, params]);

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
  const addSuggestedSkill = (skill) => {
    const current = list(skillsDraftRef.current || resume?.skills);
    if (current.some((item) => plain(item).trim().toLowerCase() === plain(skill).trim().toLowerCase())) return;
    const next = [...current, skill];
    setConfirmedSkills((old) => old.some((item) => skillKey(item) === skillKey(skill)) ? old : [...old, skill]);
    skillsDraftRef.current = next;
    update("skills", next);
    setGuidance((old) => old ? { ...old, missing_skills: list(old.missing_skills).filter((item) => skillKey(item) !== skillKey(skill)) } : old);
  };
  const addSuggestedDetail = (detail) => {
    const text = plain(detail).trim();
    if (!text) return;
    const current = plain(resume?.bio).trim();
    if (current.toLowerCase().includes(text.toLowerCase())) return;
    update("bio", current ? `${current}\n\n[Confirm if applicable] ${text}` : `[Confirm if applicable] ${text}`);
  };
  const updateItem = (key, index, field, value) => update(key, list(resume[key]).map((item, i) => i === index ? (typeof item === "string" ? value : { ...item, [field]: value }) : item));
  const sendChat = async (event) => {
    event?.preventDefault();
    const message = chatInput.trim();
    if (!message || chatBusy) return;
    const approval = /^(yes|yes please|approve|approved|confirm|confirmed|apply)$/i.test(message);
    const rejection = /^(no|cancel|reject|rejected)$/i.test(message);
    if (pendingSuggestion && (approval || rejection)) {
      setChatMessages((old) => [...old, { role: "user", content: message }]);
      setChatInput("");
      if (rejection) {
        rejectSuggestion();
        setChatMessages((old) => [...old, { role: "assistant", content: "Okay, I won't apply those changes." }]);
      } else {
        applySuggestion();
        setChatMessages((old) => [...old, { role: "assistant", content: "I'll apply those approved changes now." }]);
        window.setTimeout(() => save(), 0);
      }
      return;
    }
    const removal = message.match(/^(?:remove|delete|drop)\s+(.+?)(?:\s+from\s+(?:the\s+)?skills?(?:\s+section)?)?\.?$/i);
    if (removal) {
      const target = removal[1].trim();
      const current = list(skillsDraftRef.current || resume?.skills);
      const matches = current.filter((skill) => skillKey(skill) === skillKey(target));
      if (matches.length === 1) {
        const next = current.filter((skill) => skillKey(skill) !== skillKey(target));
        skillsDraftRef.current = next;
        update("skills", next);
        setChatMessages((old) => [...old, { role: "user", content: message }, { role: "assistant", content: `Done! I've removed ${matches[0]} from your skills section.` }]);
        window.setTimeout(() => save(), 0);
      } else {
        setChatMessages((old) => [...old, { role: "user", content: message }, { role: "assistant", content: `Which skill should I remove?` }]);
      }
      setChatInput("");
      return;
    }
    setChatMessages((old) => [...old, { role: "user", content: message }]); setChatInput(""); setChatBusy(true); setChatError("");
    try {
      const { data } = await axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-chat`, { resume, message, confirmation_state: skillConfirmations, interaction_state: { applied_change_ids: [...appliedChangeIds], rejected_change_ids: [...rejectedChangeIds] } });
      setChatMessages((old) => [...old, { role: "assistant", content: data.message }]);
      setPendingSuggestion(data.resume_changes && list(data.document_changes).length ? data : null);
    } catch (e) { setChatError(apiMessage(e, "Eve is unavailable right now. Your draft is unchanged.")); }
    finally { setChatBusy(false); }
  };
  const applySuggestion = () => {
    const changes = pendingSuggestion?.resume_changes;
    if (!changes || typeof changes !== "object") return;
    const approved = (pendingSuggestion.document_changes || []).filter((change) => {
      const id = change.change_id;
      return !id || !appliedChangeIds.has(id);
    }).map((change) => ({
      ...change,
      change_id: change.change_id || (globalThis.crypto?.randomUUID ? globalThis.crypto.randomUUID() : `change-${Date.now()}-${Math.random().toString(36).slice(2)}`),
    }));
    setResume((old) => ({
      ...old,
      ...changes,
      document_changes: [...(Array.isArray(old.document_changes) ? old.document_changes : []), ...approved],
    }));
    if (Array.isArray(changes.skills)) skillsDraftRef.current = changes.skills;
    setNewlyAddedSkills([]);
    setPendingSuggestion(null);
    setApplyingSuggestion(true);
    window.setTimeout(() => setApplyingSuggestion(false), 900);
  };
  // A line the candidate rewrote directly on their resume page.
  const editLine = (plan) => {
    setResume((old) => {
      const current = list(old.document_changes);
      if (plan.kind === "update") {
        return { ...old, document_changes: current.map((item) => item.change_id === plan.changeId ? { ...item, content: plan.content } : item) };
      }
      const pageEdit = {
        change_id: globalThis.crypto?.randomUUID ? globalThis.crypto.randomUUID() : `change-${Date.now()}-${Math.random().toString(36).slice(2)}`,
        section: "document",
        action: "replace_text",
        original_text: plan.original,
        content: plan.content,
        candidate_evidence: "Edited by the candidate on their resume",
        requires_approval: true,
      };
      return { ...old, document_changes: [...current, pageEdit] };
    });
  };
  const rejectSuggestion = () => {
    const ids = (pendingSuggestion?.document_changes || []).map((change) => change.change_id).filter(Boolean);
    setRejectedChangeIds((old) => new Set([...old, ...ids]));
    setPendingSuggestion(null);
  };
  const save = async () => {
    if (savingRef.current) return;
    savingRef.current = true;
    setSaving(true); setError(""); setClaimWarning("");
    try {
      // The first save consumes the charged claim. Every later save must use
      // a fresh, server-issued editor_repeat claim for this entitlement.
      let claimId = fixCreditClaimId;
      if (!claimId) {
        const { data: credit } = await axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-fix-credit-claim`);
        claimId = credit.claim_id;
        setFixCreditClaimId(claimId);
      }
      const currentMissing = list(missingSkills);
      const currentMissingKeys = new Set(currentMissing.map(skillKey));
      const validConfirmedSkills = confirmedSkills.filter((skill) => currentMissingKeys.has(skillKey(skill)));
      setConfirmedSkills(validConfirmedSkills);
      const { data } = await axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/match-improvement`, { profile_updates: { ...resume, skills: skillsDraftRef.current, document_changes: resume.document_changes || [] }, fix_credit_claim_id: claimId, confirmed_skills: validConfirmedSkills, confirmation_state: skillConfirmations, rejected_change_ids: [...rejectedChangeIds] });
      // Resume edits are recommendation-scoped. The canonical profile in the
      // response is intentionally unchanged, so never replace the edited
      // document with profile skills here. The returned scoped metadata is the
      // authoritative post-save editor state.
      const savedChanges = list(data?.recommendation_resume?.applied_document_changes);
      setAppliedDocumentChanges(savedChanges);
      setAppliedChangeIds(new Set(data?.recommendation_resume?.applied_document_change_ids || []));
      const savedResume = data?.recommendation_resume?.parsed_resume;
      if (savedResume && typeof savedResume === "object") {
        const savedSkills = list(savedResume.skills);
        skillsDraftRef.current = savedSkills;
        setResume((old) => ({ ...old, ...savedResume, skills: savedSkills }));
      } else {
        // Compatibility with older save responses. New responses always
        // include the scoped parsed resume above.
        const canonicalSkills = data?.profile?.keySkills ?? data?.profile?.skills;
        if (Array.isArray(canonicalSkills)) {
          skillsDraftRef.current = canonicalSkills;
          setResume((old) => ({ ...old, skills: canonicalSkills }));
        }
      }
      const nextMissingSkills = visibleGapItems(data?.skill_gaps, confirmedSkills).map((item) => item.skill).filter(Boolean);
      const nextRequirements = Array.isArray(data?.missing_requirements) ? data.missing_requirements : data?.remaining_requirements;
      if (Array.isArray(nextMissingSkills)) {
        setMissingSkills(nextMissingSkills);
        setConfirmedSkills((old) => old.filter((skill) => nextMissingSkills.some((item) => skillKey(item) === skillKey(skill))));
        setGuidance((old) => old ? { ...old, match_score: data.match_score, skill_gaps: list(data.skill_gaps), missing_skills: nextMissingSkills, remaining_missing_skills: nextMissingSkills, remaining_requirements: nextRequirements } : old);
      }
      // The claim used above is consumed by the successful save. Do not leave
      // it available for a later attempt if rotation cannot issue a new one.
      setFixCreditClaimId(null);
      setResult(data);
      setNewlyAddedSkills(list(data?.newly_added_skills ?? data?.changes?.skills_added ?? data?.changed_skills));
      // The editor is opened in its own tab. Notify the dashboard tab to
      // discard its cached profile and load the persisted canonical payload.
      if (window.opener && data.profile) {
        window.opener.postMessage({ type: "eve:candidate-profile-updated", candidateId, profile: data.profile }, window.location.origin);
      }
      // Rotate before the next click; the claim just used is now consumed.
      try {
        const { data: nextCredit } = await axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume-fix-credit-claim`);
        if (!nextCredit?.claim_id) throw new Error("The next resume-fix claim was not issued.");
        setFixCreditClaimId(nextCredit.claim_id);
      } catch (rotationError) {
        setClaimWarning("Your changes were saved. Another save will require a new claim.");
      }
    } catch (e) {
      if (e?.response?.status === 403 && e.response.data?.detail?.code === "resume_fix_credits_insufficient") {
        window.opener?.postMessage({ type: "eve:resume-fix-credits-insufficient" }, window.location.origin);
      }
      setError(apiMessage(e, "Could not save your resume. Your draft is still available."));
    }
    finally { savingRef.current = false; setSaving(false); }
  };
  if (error && !resume) return <main className="p-8 text-red-700">{error}</main>;
  if (!resume) return <main className="p-8 text-slate-600">Loading your resume…</main>;
  const oldScore = score(guidance?.match_score) ?? previous;
  const newScore = score(result?.match_score);
  const change = oldScore != null && newScore != null ? newScore - oldScore : null;
  const profileJobGaps = [
    guidance?.experience_requirement && { section: "Experience", detail: `Required: ${guidance.experience_requirement}. Your profile: ${resume.experience_years ? `${resume.experience_years} years` : "Not specified"}.` },
    ...list(guidance?.requirements).map((requirement) => ({ section: "Job requirement", detail: plain(requirement) })),
  ].filter(Boolean);
  const renderEntries = (key) => list(resume[key]).map((item, index) => {
    const text = sectionText(item); const titleField = typeof item === "string" ? "value" : (item.title != null ? "title" : item.role != null ? "role" : item.degree != null ? "degree" : item.name != null ? "name" : "company");
    const detailField = item?.description != null ? "description" : item?.responsibilities != null ? "responsibilities" : item?.details != null ? "details" : item?.institution != null ? "institution" : "description";
    const changed = appliedDocumentChanges.some((change) => change.section === key && plain(change.content).trim() && `${text.title}\n${text.detail}`.toLowerCase().includes(plain(change.content).trim().toLowerCase()));
    return <div className={`mb-4 ${changed ? "rounded bg-green-100" : ""}`} key={`${key}-${index}`}><Editable value={text.title} onChange={(v) => updateItem(key, index, titleField, v)} className="font-semibold" multiline testId={`${key}-${index}-title`} />
      {typeof item !== "string" && <Editable value={text.detail} onChange={(v) => updateItem(key, index, detailField, v)} className="mt-1 whitespace-pre-wrap text-slate-700" multiline testId={`${key}-${index}-detail`} />}</div>;
  });
  const appliedSkillKeys = new Set(appliedDocumentChanges
    .filter((change) => change.section === "skills" && change.action === "add_skill")
    .map((change) => skillKey(change.content)));
  const renderSkills = () => <div
    ref={skillsPreviewRef}
    data-testid="resume-skills"
    contentEditable
    suppressContentEditableWarning
    role="textbox"
    aria-multiline="true"
    onBlur={(event) => {
      const skills = parseSkills(event.currentTarget.innerText);
      skillsDraftRef.current = skills;
      update("skills", skills);
    }}
    className="mt-2 leading-6 outline-none rounded hover:bg-slate-50 focus:bg-amber-50 focus:ring-1 focus:ring-amber-300"
  />;
  const hasOriginal = Boolean(guidance?.original_resume_mime_type) && !originalMissing;
  const unsavedChanges = list(resume.document_changes).filter((item) => item?.change_id && !appliedChangeIds.has(item.change_id));
  const download = async () => {
    if (!result?.resume_download_url) return;
    const response = await axios.get(`${API}${result.resume_download_url}`, { responseType: "blob" });
    const url = URL.createObjectURL(response.data);
    const anchor = document.createElement("a"); anchor.href = url; anchor.download = "updated-resume.pdf"; anchor.click();
    URL.revokeObjectURL(url);
  };
  return <main className="min-h-screen bg-slate-100 p-4 text-slate-900 md:p-8" data-testid="resume-editor-page">
    <header className="mx-auto mb-5 flex max-w-[1500px] items-center justify-between"><div><p className="text-lg font-semibold">Review Your New Resume</p><p className="text-xs text-slate-500">ATS-friendly draft for this job. Review every detail before saving.</p>{remainingCredits != null && <p data-testid="resume-fix-credit-balance" className="mt-1 text-xs font-medium text-slate-700">{remainingCredits} {initialCreditPhase === "starter" ? "starter" : "daily"} credits remaining</p>}</div><div className="flex items-center gap-3"><button onClick={save} disabled={saving} className="rounded-lg bg-[#70659A] px-5 py-2.5 text-sm font-medium text-white disabled:opacity-50">{saving ? "Saving…" : "Save Changes"}</button><button type="button" data-testid="resume-editor-back" onClick={() => window.history?.back?.()} className="rounded-lg bg-black/[.05] px-5 py-2.5 text-sm font-medium text-slate-700">Back</button></div></header>
    <div className="mx-auto grid max-w-[1500px] gap-6 lg:grid-cols-[minmax(320px,40%)_minmax(0,60%)]">
      <article className={`order-2 bg-white shadow-lg transition-shadow ${hasOriginal ? "p-4 md:p-6" : "min-h-[1056px] px-8 py-12 md:px-16"} ${applyingSuggestion ? "ring-2 ring-[#70659A] shadow-xl" : ""}`} data-testid="resume-document">
        {applyingSuggestion && <div className="mb-4 flex items-center gap-2 rounded-lg bg-violet-50 px-3 py-2 text-xs text-violet-800" role="status"><span className="inline-block h-2 w-2 animate-pulse rounded-full bg-violet-600" /> Eve is placing the approved update in the correct section…</div>}
        {hasOriginal && <ResumeCanvas candidateId={candidateId} recommendationId={recommendationId} changes={unsavedChanges} savedChanges={appliedDocumentChanges} refreshKey={result} onEditLine={editLine} onUnavailable={() => setOriginalMissing(true)} />}
        {originalMissing && <p className="mb-4 rounded bg-amber-50 p-3 text-sm text-amber-800" data-testid="resume-original-missing">We couldn't find your uploaded resume file, so it can't be edited directly. Upload your resume again from your profile to edit it here; until then you can edit the text below.</p>}
        <details open={!hasOriginal} className={hasOriginal ? "mt-6 rounded-lg border bg-slate-50 p-4" : ""} data-testid="resume-text-editor">
        <summary className={hasOriginal ? "cursor-pointer text-sm font-medium text-slate-700" : "sr-only"}>Edit as text (used for job matching)</summary>
        <header className="border-b-2 border-slate-800 pb-5 text-center"><Editable value={resume.name} onChange={(v) => update("name", v)} className="text-3xl font-bold tracking-wide" testId="resume-name" /><Editable value={resume.headline} onChange={(v) => update("headline", v)} className="mt-1 text-lg text-slate-600" testId="resume-headline" /><Editable value={[resume.location, resume.email, resume.phone].filter(Boolean).join(" | ")} onChange={(v) => { const [location, email, phone] = v.split("|").map((x) => x.trim()); setResume((old) => ({ ...old, location, email, phone })); }} className="mt-2 text-sm text-slate-600" testId="resume-contact" /></header>
        <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">PROFESSIONAL SUMMARY</h2><Editable value={resume.bio} onChange={(v) => update("bio", v)} className={`mt-3 whitespace-pre-wrap leading-6 ${appliedDocumentChanges.some((change) => change.section === "summary") ? "rounded bg-green-100" : ""}`} multiline testId="resume-summary" /></section>
        <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">SKILLS</h2>{renderSkills()}</section>
        <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">PROFESSIONAL EXPERIENCE</h2><div className="mt-3">{renderEntries("work_experience")}</div></section>
        {list(resume.projects).length > 0 && <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">PROJECTS</h2><div className="mt-3">{renderEntries("projects")}</div></section>}
        <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">EDUCATION</h2><div className="mt-3">{renderEntries("education")}</div></section>
        {list(resume.certifications).length > 0 && <section className="mt-7"><h2 className="border-b text-sm font-bold tracking-[.18em]">CERTIFICATIONS</h2><Editable value={list(resume.certifications).join(" • ")} onChange={(v) => update("certifications", v.split(/[,•\n]/).map((x) => x.trim()).filter(Boolean))} className="mt-3" multiline testId="resume-certifications" /></section>}
        </details>
      </article>
      <aside className="order-1 space-y-4"><SkillGapPanel skillGaps={skillGaps.map((item) => ({ ...item, skillKey: skillKey(item.skill) }))} confirmations={skillConfirmations} onConfirm={confirmSkill} /><section className="flex max-h-[70vh] min-h-[520px] flex-col rounded-xl bg-white p-5 shadow-sm" data-testid="eve-chat-panel"><div className="flex items-start justify-between gap-3"><div><p className="text-base font-semibold">AI Chat - Eve</p><p className="mt-1 text-xs text-slate-600">Eve compares your resume with this job and suggests changes. Nothing is applied until you approve it.</p></div><button type="button" data-testid="eve-chat-reset" onClick={resetChat} disabled={chatBusy || chatLoading} className="shrink-0 rounded-lg bg-black/[.05] px-3 py-1.5 text-xs text-slate-700 disabled:opacity-50">Start over</button></div><div className="min-h-0 flex-1 space-y-3 overflow-y-auto py-4" data-testid="eve-chat-history">{chatLoading && chatMessages.length === 0 && <p className="text-xs text-slate-500" data-testid="eve-chat-loading">Eve is comparing your resume with this job…</p>}{!chatLoading && chatMessages.length === 0 && <p className="rounded-lg bg-[#EEEAF8] p-3 text-sm">Tell me which part of your resume you would like to improve for this job.</p>}{chatMessages.map((item, index) => <div key={item.id || index} className={`whitespace-pre-wrap rounded-lg p-3 text-sm ${item.role === "user" ? "ml-6 bg-slate-100" : "mr-6 bg-[#EEEAF8]"}`}>{item.content}</div>)}{chatBusy && <p className="text-xs text-slate-500">Eve is thinking...</p>}</div>{pendingSuggestion && <ResumeSuggestionCard suggestion={pendingSuggestion} onApply={applySuggestion} onReject={rejectSuggestion} disabled={chatBusy} />}<form onSubmit={sendChat} className="flex gap-2"><input value={chatInput} onChange={(event) => setChatInput(event.target.value)} placeholder="Ask Eve about this job or your resume..." className="min-w-0 flex-1 rounded-lg border px-3 py-2 text-sm" aria-label="Message Eve" /><button type="submit" disabled={chatBusy || !chatInput.trim()} className="rounded-lg bg-[#70659A] px-4 py-2 text-sm text-white disabled:opacity-50">Send</button></form>{chatError && <p className="mt-2 text-xs text-red-700">{chatError}</p>}</section><section className="rounded-xl bg-[#EEEAF8] p-5 shadow-sm"><p className="text-sm font-semibold">ATS-friendly draft created</p><p className="mt-4 text-xs font-semibold uppercase tracking-wide text-[#62578F]">What changed</p><ul className="mt-3 space-y-2 text-sm"><li>• Summary shortened to the strongest two sentences</li><li>• Selected missing skills added</li><li>• Experience converted into concise bullet points</li><li>• Project descriptions reduced to key evidence</li></ul><p className="mt-4 text-xs text-slate-600">Only your existing information was reorganized. Review before saving.</p></section><section className="rounded-xl bg-white p-5 shadow-sm"><p className="text-xs font-bold tracking-wide text-slate-500">JOB MATCH</p><p className="mt-2 text-3xl font-bold">{oldScore == null ? "—" : `${oldScore}%`}</p><p className="mt-5 text-sm font-medium">Missing skills from the job description:</p><div className="mt-2 flex flex-wrap gap-2">{list(guidance?.missing_skills).map((skill) => <button type="button" key={skill} onClick={() => addSuggestedSkill(skill)} className="rounded-full bg-slate-100 px-2.5 py-1 text-xs hover:bg-slate-200">+ {skill}</button>)}</div>{guidance?.experience_requirement ? <div className="mt-5 border-t pt-4"><p className="text-xs font-medium">Experience comparison</p><p className="mt-2 text-xs text-slate-600">Required: {guidance.experience_requirement}</p><p className="text-xs text-slate-600">Your resume: {resume.experience_years ? `${resume.experience_years} years` : "Not specified"}</p></div> : <p className="mt-5 text-xs text-slate-600">No specific experience requirement provided.</p>}</section>
        {result && <section className="rounded-xl bg-emerald-50 p-5" data-testid="resume-save-result"><p className="font-semibold text-emerald-900">Resume updated ✓</p><p className="mt-3 text-sm">Previous match: {oldScore == null ? "—" : `${oldScore}%`}</p><p className="text-sm">New match: <strong><MatchOdometer from={oldScore} to={newScore} /></strong></p><p className="text-sm">Actual change: {change == null ? "—" : `${change >= 0 ? "+" : ""}${change} percentage points`}</p>{result.eligibility_warning && <p className="mt-1 text-xs text-amber-800" data-testid="resume-eligibility-warning">{result.eligibility_warning}</p>}{list(result.fallback_change_ids).length > 0 && <p className="mt-1 text-xs text-sky-900" data-testid="resume-fallback-notice">{list(result.fallback_change_ids).length === 1 ? "1 change" : `${list(result.fallback_change_ids).length} changes`} could not fit into your resume's layout and {list(result.fallback_change_ids).length === 1 ? "was" : "were"} added on an extra page at the end.</p>}{result.score_delta === 0 && !result.eligibility_warning && <p className="mt-1 text-xs text-slate-600">The score did not change; the saved evidence may need stronger job-relevant support.</p>}{result.newly_matched_skills?.length > 0 && <p className="mt-1 text-xs text-slate-600">Newly matched: {result.newly_matched_skills.join(", ")}</p>}{result.remaining_missing_skills?.length > 0 && <p className="mt-1 text-xs text-slate-600">Remaining gaps: {result.remaining_missing_skills.join(", ")}</p>}<button onClick={download} className="mt-4 w-full rounded-lg bg-white py-2 text-sm font-medium">Download Updated Resume</button><button onClick={() => openApplication({ ...guidance, id: guidance?.id || recommendationId })} disabled={!guidance?.job_url} className="mt-2 w-full rounded-lg bg-slate-900 py-2 text-sm font-medium text-white disabled:opacity-50">Apply Now</button></section>}
        {applicationFollowUpModal}</aside>
    </div>{claimWarning && <p className="mx-auto mt-4 max-w-[1180px] text-sm text-amber-700" data-testid="resume-claim-warning">{claimWarning}</p>}{error && <p className="mx-auto mt-4 max-w-[1180px] text-sm text-red-700">{error}</p>}
  </main>;
}
