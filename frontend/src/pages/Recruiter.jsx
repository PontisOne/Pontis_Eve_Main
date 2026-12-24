import React from "react";
import { Check, Link2 } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { API } from "../lib/apiConfig";

export function getPublicationStatus(job) {
  return ({ active: "Active", published: "Published", closed: "Closed", inactive: "Inactive" })[String(job?.job_status || job?.status || "").toLowerCase()] || "Unknown";
}
const initialJob = { title: "", company_name: "", job_url: "", opportunity_type: "jobs", skills_required: "", experience_required: "", salary_range: "", location: "", remote_policy: "unknown", employment_type: "", description: "", requirements: "" };

function JobForm({ job, saving, onChange, onSubmit, onCancel }) {
  const inputs = [["title", "Job title", true], ["company_name", "Company name", true], ["job_url", "Job URL where candidates apply (https://…)", true], ["skills_required", "Required skills (comma separated)", true], ["experience_required", "Experience (Fresher or years)"], ["salary_range", "Salary (e.g. ₹8 LPA, Not disclosed)"], ["location", "Location"]];
  return <form onSubmit={onSubmit} className="grid gap-3">{inputs.map(([name, placeholder, required]) => <input key={name} name={name} type={name === "job_url" ? "url" : "text"} aria-label={placeholder} required={required} value={job[name] || ""} onChange={onChange} placeholder={placeholder} className="rounded-xl border px-4 py-3" />)}<div className="grid gap-3 sm:grid-cols-3"><select name="opportunity_type" value={job.opportunity_type} onChange={onChange} className="rounded-xl border px-4 py-3"><option value="jobs">Job</option><option value="intern">Internship</option></select><select name="remote_policy" value={job.remote_policy || "unknown"} onChange={onChange} className="rounded-xl border px-4 py-3"><option value="on-site">On-site</option><option value="hybrid">Hybrid</option><option value="remote">Remote</option></select><select name="employment_type" value={job.employment_type || ""} onChange={onChange} className="rounded-xl border px-4 py-3"><option value="">Employment type</option><option>Full-time</option><option>Part-time</option><option>Contract</option></select></div><textarea required name="description" value={job.description || ""} onChange={onChange} placeholder="Job description" className="min-h-32 rounded-xl border px-4 py-3" /><textarea required name="requirements" value={job.requirements || ""} onChange={onChange} placeholder="Requirements" className="min-h-24 rounded-xl border px-4 py-3" /><div className="flex justify-end gap-3"><button type="button" onClick={onCancel} className="rounded-full border px-5 py-3">Cancel</button><button type="submit" disabled={saving} className="rounded-full bg-[#1F1F1F] px-5 py-3 text-white">{saving ? "Saving…" : job.id ? "Update Job" : "Create Job"}</button></div></form>;
}

const skillsText = (skills) => Array.isArray(skills) ? skills.join(", ") : skills || "";

// Imported jobs can be shared but not edited or deleted from the portal.
function JobCard({ job, copied, onEdit, onCopyLink, onDelete }) {
  const details = [skillsText(job.skills_required), job.experience_required, job.salary_range, job.location, job.remote_policy, job.employment_type, getPublicationStatus(job)].filter(Boolean);
  const act = (handler) => (event) => { event.stopPropagation(); handler(job); };
  return (
    // biome-ignore lint/a11y/useKeyWithClickEvents: the title button below opens the editor from the keyboard.
    <article onClick={job.is_own ? () => onEdit(job) : undefined} className={`rounded-2xl bg-white p-5 shadow-sm ${job.is_own ? "cursor-pointer" : ""}`}>
      <div className="flex justify-between">
        <div><h3 className="font-medium">{job.is_own ? <button type="button" onClick={act(onEdit)} className="text-left">{job.title}</button> : job.title}</h3><p className="text-sm text-[#5F5F5F]">{job.company_name}</p></div>
        <span className="h-fit shrink-0 rounded-full bg-black/[0.06] px-3 py-1 text-xs">{job.opportunity_type === "intern" ? "Internship" : "Job"}</span>
      </div>
      <div className="mt-4 grid gap-1 text-sm text-[#5F5F5F]">{details.map((detail, index) => <span key={`${detail}-${index}`}>{detail}</span>)}</div>
      {job.is_own && !job.job_url && <p className="mt-3 text-sm text-red-700">Job URL missing. Edit this job and add it so candidates can apply.</p>}
      <div className="mt-4 flex gap-2">
        <button type="button" title={job.eve_url} onClick={act(onCopyLink)} className="inline-flex items-center gap-1.5 rounded-full bg-[#1F1F1F] px-4 py-2 text-xs text-white">
          {copied ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : <Link2 className="h-3.5 w-3.5" aria-hidden="true" />}{copied ? "Link copied" : "Copy job link"}
        </button>
        {job.is_own && <button type="button" onClick={act(onDelete)} className="rounded-full border px-4 py-2 text-xs">Delete</button>}
      </div>
    </article>
  );
}

export default function Recruiter() {
  const navigate = useNavigate(); const [authorized, setAuthorized] = React.useState(null); const [jobs, setJobs] = React.useState([]); const [editor, setEditor] = React.useState(null); const [saving, setSaving] = React.useState(false); const [message, setMessage] = React.useState(""); const [copiedId, setCopiedId] = React.useState(null); const [confirmDelete, setConfirmDelete] = React.useState(null);
  const [total, setTotal] = React.useState(0); const [nextCursor, setNextCursor] = React.useState(null); const [loadingMore, setLoadingMore] = React.useState(false);
  const fetchPage = React.useCallback(async (cursor) => { const r = await fetch(`${API}/recruiter/jobs${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`, { credentials: "include" }); if (!r.ok) throw new Error("Could not load jobs."); const data = await r.json(); setTotal(data.total ?? 0); setNextCursor(data.next_cursor || null); return data.jobs || []; }, []);
  const loadJobs = React.useCallback(async () => { setJobs(await fetchPage()); setAuthorized(true); }, [fetchPage]);
  const showMore = async () => { if (loadingMore) return; setLoadingMore(true); try { const more = await fetchPage(nextCursor); setJobs((current) => [...current, ...more]); } catch { setMessage("Could not load more jobs. Please try again."); } finally { setLoadingMore(false); } };
  const openEditor = (job) => setEditor({ ...job, skills_required: skillsText(job.skills_required), opportunity_type: job.opportunity_type || "jobs" });
  // If the browser blocks copying, show the link so it can be copied by hand.
  const copyLink = async (job) => { try { await navigator.clipboard.writeText(job.eve_url); setCopiedId(job.id); } catch { setMessage(`Could not copy automatically. Job link: ${job.eve_url}`); } };
  React.useEffect(() => { if (!copiedId) return undefined; const timer = setTimeout(() => setCopiedId(null), 2000); return () => clearTimeout(timer); }, [copiedId]);
  React.useEffect(() => { fetch(`${API}/recruiter/session`, { credentials: "include" }).then((r) => r.ok ? loadJobs() : Promise.reject()).catch(() => navigate("/", { replace: true })); }, [loadJobs, navigate]);
  const change = (e) => setEditor((current) => ({ ...current, [e.target.name]: e.target.value }));
  const save = async (event) => { event.preventDefault(); if (saving) return; const formElement = event.currentTarget; const form = new FormData(formElement); setSaving(true); const body = { ...editor, title: form.get("title"), company_name: form.get("company_name"), job_url: String(form.get("job_url") || "").trim(), opportunity_type: form.get("opportunity_type"), skills_required: String(form.get("skills_required") || "").split(",").map((s) => s.trim()).filter(Boolean), experience_required: form.get("experience_required"), salary_range: form.get("salary_range"), location: form.get("location"), remote_policy: form.get("remote_policy"), employment_type: form.get("employment_type"), description: form.get("description"), requirements: form.get("requirements") }; try { const r = await fetch(`${API}/recruiter/jobs${editor.id ? `/${editor.id}` : ""}`, { method: editor.id ? "PATCH" : "POST", credentials: "include", headers: { "Content-Type": "application/json", ...(editor.id ? {} : { "Idempotency-Key": crypto.randomUUID() }) }, body: JSON.stringify(body) }); const data = await r.json(); if (!r.ok) throw new Error(data.detail || "Could not save job."); formElement.reset(); setEditor(null); setMessage(editor.id ? "Job updated." : "Job created."); if (editor.id) setJobs((current) => current.map((job) => job.id === editor.id ? { ...job, ...body, job_url: data.job_url } : job)); else await loadJobs(); } catch (error) { setMessage(error.message); } finally { setSaving(false); } };
  const remove = async () => { const r = await fetch(`${API}/recruiter/jobs/${confirmDelete.id}`, { method: "DELETE", credentials: "include" }); setConfirmDelete(null); if (!r.ok) { setMessage("Could not delete this job."); return; } setMessage("Job permanently deleted."); setJobs((current) => current.filter((job) => job.id !== confirmDelete.id)); setTotal((current) => current - 1); };
  if (authorized === null) return <main className="flex min-h-screen items-center justify-center">Checking recruiter access…</main>; if (authorized === false) return null;
  return <main className="min-h-screen bg-[#FBFBF9] px-6 py-10 text-[#242424]"><div className="mx-auto max-w-5xl"><h1 className="text-2xl font-medium">Pontis Recruiter Portal</h1><p className="mt-2 text-sm text-[#5F5F5F]">Welcome. Create and manage public Pontis roles.</p><div className="mt-8 flex justify-between"><h2 className="text-lg">Jobs ({total})</h2><button type="button" onClick={() => setEditor({ ...initialJob })} className="rounded-full bg-[#1F1F1F] px-5 py-3 text-white">+ Create Job</button></div>{message && <p role="status" className="mt-3 text-sm">{message}</p>}<section className="mt-4 grid gap-4 md:grid-cols-2">{jobs.map((job) => <JobCard key={job.id} job={job} copied={copiedId === job.id} onEdit={openEditor} onCopyLink={copyLink} onDelete={setConfirmDelete} />)}</section>{nextCursor && <div className="mt-6 flex justify-center"><button type="button" disabled={loadingMore} onClick={showMore} className="rounded-full border px-5 py-3 text-sm disabled:opacity-60">{loadingMore ? "Loading…" : "Show more"}</button></div>}{editor && <div className="fixed inset-0 z-20 flex items-center justify-center bg-black/30 p-4"><div className="max-h-[90vh] w-full max-w-2xl overflow-auto rounded-2xl bg-white p-6"><h2 className="mb-4 text-xl">{editor.id ? "Edit Job" : "Create Job"}</h2><JobForm job={editor} saving={saving} onChange={change} onSubmit={save} onCancel={() => setEditor(null)} /></div></div>}{confirmDelete && <div className="fixed inset-0 z-30 flex items-center justify-center bg-black/30 p-4"><div className="rounded-2xl bg-white p-6"><h2>Are you sure you want to permanently delete this job?</h2><div className="mt-5 flex justify-end gap-3"><button type="button" onClick={() => setConfirmDelete(null)} className="rounded-full border px-5 py-3">Cancel</button><button type="button" onClick={remove} className="rounded-full bg-red-600 px-5 py-3 text-white">Delete Permanently</button></div></div></div>}</div></main>;
}
