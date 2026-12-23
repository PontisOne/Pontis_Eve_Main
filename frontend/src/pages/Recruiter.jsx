import React from "react";
import { useNavigate } from "react-router-dom";
import { API } from "../lib/apiConfig";

export function getPublicationStatus(job) {
  const status = String(job?.job_status || job?.status || "").trim().toLowerCase();
  if (status === "active") return "Active";
  if (status === "published") return "Published";
  if (status === "closed") return "Closed";
  if (status === "inactive") return "Inactive";
  return "Unknown";
}

export default function Recruiter() {
  const navigate = useNavigate();
  const [authorized, setAuthorized] = React.useState(null), [jobs, setJobs] = React.useState([]), [message, setMessage] = React.useState(""), [saving, setSaving] = React.useState(false), [loggingOut, setLoggingOut] = React.useState(false);
  const [form, setForm] = React.useState({ title: "", company_name: "", description: "", requirements: "", skills_required: [] });
  const loadJobs = React.useCallback(() => fetch(`${API}/recruiter/jobs`, { credentials: "include" }).then((r) => r.ok ? r.json() : Promise.reject()).then((data) => { setAuthorized(true); setJobs(data.jobs || []); }).catch(() => setAuthorized(false)), []);
  React.useEffect(() => { fetch(`${API}/recruiter/session`, { credentials: "include" }).then((r) => r.ok ? r.json() : Promise.reject()).then(loadJobs).catch(() => navigate("/", { replace: true })); }, [loadJobs, navigate]);
  const update = (key, value) => setForm((current) => ({ ...current, [key]: value }));
  const createJob = async (event) => { event.preventDefault(); setSaving(true); try { const response = await fetch(`${API}/recruiter/jobs`, { method: "POST", credentials: "include", headers: { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() }, body: JSON.stringify({ ...form, skills_required: (form.skills_required[0] || "").split(",").map((s) => s.trim()).filter(Boolean) }) }); const data = await response.json(); if (!response.ok) throw new Error(data.detail || "Could not create job."); setMessage(`Job saved; indexing is ${data.indexing_status}.`); setForm({ title: "", company_name: "", description: "", requirements: "", skills_required: [] }); await loadJobs(); } catch (error) { setMessage(error.message); } finally { setSaving(false); } };
  const logout = async () => { setLoggingOut(true); try { const response = await fetch(`${API}/recruiter/logout`, { method: "POST", credentials: "include" }); if (!response.ok) throw new Error(); navigate("/", { replace: true }); } catch { setMessage("Could not sign out. Please try again."); } finally { setLoggingOut(false); } };
  if (authorized === null) return <main className="flex min-h-screen items-center justify-center" aria-busy="true">Checking recruiter access…</main>;
  if (authorized === false) return null;
  return <main className="min-h-screen bg-[#FBFBF9] px-6 py-10 text-[#242424]"><div className="mx-auto max-w-4xl"><header className="flex items-center justify-between"><h1 className="text-2xl font-medium">Pontis Recruiter Portal</h1><button onClick={logout} disabled={loggingOut} className="rounded-full border px-4 py-2 text-sm">{loggingOut ? "Signing out…" : "Sign out"}</button></header><p className="mt-2 text-sm text-[#5F5F5F]">Welcome. Create and manage public Pontis roles.</p><section className="mt-8 rounded-2xl bg-white p-6"><h2 className="text-lg font-medium">Create Job</h2><form onSubmit={createJob} className="mt-4 grid gap-3"><input required value={form.title} onChange={(e) => update("title", e.target.value)} placeholder="Job title" className="rounded-full border px-4 py-3" /><input required value={form.company_name} onChange={(e) => update("company_name", e.target.value)} placeholder="Company name" className="rounded-full border px-4 py-3" /><input value={form.skills_required[0] || ""} onChange={(e) => update("skills_required", [e.target.value])} placeholder="Required skills" className="rounded-full border px-4 py-3" /><textarea required value={form.description} onChange={(e) => update("description", e.target.value)} placeholder="Job description" className="min-h-32 rounded-2xl border px-4 py-3" /><textarea value={form.requirements} onChange={(e) => update("requirements", e.target.value)} placeholder="Requirements" className="min-h-24 rounded-2xl border px-4 py-3" /><button disabled={saving} className="rounded-full bg-[#1F1F1F] px-5 py-3 text-white">{saving ? "Saving…" : "Create Job"}</button></form>{message && <p role="status" className="mt-3 text-sm">{message}</p>}</section><section className="mt-8"><h2 className="text-lg font-medium">Jobs</h2>{jobs.map((job) => <div key={job.id} className="mt-2 rounded-xl bg-white p-4"><p className="font-medium">{job.title}</p><p className="text-sm text-[#5F5F5F]">{job.location || "Location not specified"} · {getPublicationStatus(job)}</p></div>)}</section></div></main>;
}
