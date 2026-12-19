import axios from "axios";
import { ChevronDown, ChevronRight, ExternalLink } from "lucide-react";
import React from "react";
import { EARLIER_MATCHES } from "@/constants/testIds";
import { API } from "@/lib/apiConfig";

/**
 * Matches the candidate had already seen when they asked Eve for better
 * jobs. Collapsed by default under the New jobs list, and hidden when empty.
 * `refreshKey` changes whenever the jobs list reloads.
 */
export default function EarlierMatches({ candidateId, refreshKey }) {
  const [jobs, setJobs] = React.useState([]);
  const [open, setOpen] = React.useState(false);

  React.useEffect(() => {
    if (!candidateId) return undefined;
    let cancelled = false;
    axios
      .get(`${API}/candidate/${candidateId}/earlier-jobs`, { __eveSilentError: true })
      .then((res) => {
        if (!cancelled) setJobs(Array.isArray(res.data) ? res.data : []);
      })
      .catch(() => {
        if (!cancelled) setJobs([]);
      });
    return () => {
      cancelled = true;
    };
  }, [candidateId, refreshKey]);

  if (!jobs.length) return null;
  const Chevron = open ? ChevronDown : ChevronRight;
  return (
    <section data-testid={EARLIER_MATCHES.section} className="mt-6 border-t border-[#ECEBE7] pt-4">
      <button
        type="button"
        data-testid={EARLIER_MATCHES.toggle}
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        className="flex w-full items-center gap-1.5 text-left text-[13px] font-medium text-[#4A4A48]"
      >
        <Chevron className="h-4 w-4" aria-hidden="true" />
        Earlier matches ({jobs.length})
      </button>
      {open && (
        <ul data-testid={EARLIER_MATCHES.list} className="mt-3 space-y-2">
          {jobs.map((job) => (
            <li
              key={job.id}
              data-testid={EARLIER_MATCHES.item}
              className="flex items-start justify-between gap-3 rounded-lg border border-[#ECEBE7] px-3 py-2.5"
            >
              <div className="min-w-0">
                <p className="truncate text-[13.5px] text-[#1F1F1F]">{job.title}</p>
                <p className="truncate text-[12px] text-[#9A9A98]">
                  {job.company}
                  {job.company && job.location ? " " : ""}
                  {job.location}
                </p>
              </div>
              {job.job_url && (
                <a
                  href={job.job_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="flex shrink-0 items-center gap-1 text-[12px] text-[#4A4A48] underline underline-offset-2"
                >
                  View
                  <ExternalLink className="h-3 w-3" aria-hidden="true" />
                </a>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
