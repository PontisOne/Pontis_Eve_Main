import React from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { API } from "../lib/apiConfig";
import { loadOnboardingState, saveOnboardingState } from "../lib/onboardingStorage";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

export default function JobLink() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const jobId = params.get("job_id");
  const [job, setJob] = React.useState(null);
  const [error, setError] = React.useState(null);
  React.useEffect(() => {
    if (!jobId || !UUID.test(jobId)) { setError("This application link is invalid."); return; }
    fetch(`${API}/public/jobs/${encodeURIComponent(jobId)}`)
      .then((response) => { if (!response.ok) throw new Error(); return response.json(); })
      .then(setJob).catch(() => setError("This job is no longer available."));
  }, [jobId]);
  const apply = () => {
    const state = loadOnboardingState();
    const context = { source: "recruiter_link", job_id: jobId };
    if (state.authenticated && state.candidateId) { saveOnboardingState({ ...state, applicationContext: context }); navigate("/dashboard", { replace: true }); }
    else navigate(`/?source=recruiter_link&job_id=${encodeURIComponent(jobId)}`, { replace: true });
  };
  if (error) return <main className="flex min-h-screen items-center justify-center px-6 text-center">{error}</main>;
  if (!job) return <main className="flex min-h-screen items-center justify-center">Loading job…</main>;
  return <main className="min-h-screen bg-[#FBFBF9] px-6 py-12 text-[#242424]"><article className="mx-auto max-w-3xl rounded-2xl bg-white p-8"><p className="text-sm text-[#5F5F5F]">{job.company_name}</p><h1 className="mt-2 text-3xl font-medium">{job.title}</h1><p className="mt-2 text-sm text-[#5F5F5F]">{job.location || "Location not specified"}</p><p className="mt-8 whitespace-pre-wrap text-sm leading-6">{job.description}</p>{job.requirements && <><h2 className="mt-6 font-medium">Requirements</h2><p className="mt-2 whitespace-pre-wrap text-sm leading-6">{job.requirements}</p></>}<button type="button" onClick={apply} className="mt-8 rounded-full bg-[#1F1F1F] px-6 py-3 text-sm text-white">Apply</button></article></main>;
}
