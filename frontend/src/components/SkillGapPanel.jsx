const OPEN_GROUPS = [
  ["Missing", "missing"],
  ["Partially matched", "partially_matched"],
  ["Underrepresented", "underrepresented"],
];
const RANK = { missing: 0, partially_matched: 1, underrepresented: 2 };

/** What the candidate tells Eve when they answer a gap in one click. */
export function gapActionMessage(skill, kind) {
  if (kind === "lack") return `I don't have experience with ${skill} yet.`;
  if (kind === "strengthen") return `Help me show my ${skill} experience more clearly on my resume.`;
  if (kind === "experience") return `Add a short line about ${skill} to the role where I used it.`;
  return `I have experience with ${skill}. Please add it to my resume.`;
}

const REQUEST_LABELS = {
  have: "Sent to Eve. Continue in the chat below.",
  strengthen: "Sent to Eve. Continue in the chat below.",
  experience: "Sent to Eve. Continue in the chat below.",
  lack: "Noted. Eve won't add this skill.",
};

const isRequired = (item) => (item.requirement_type || "required") !== "preferred";

/** Required gaps first, then by how far the resume is from showing them. */
export function orderGaps(items) {
  return [...items].sort((a, b) =>
    Number(!isRequired(a)) - Number(!isRequired(b))
    || (RANK[a.classification] ?? 9) - (RANK[b.classification] ?? 9));
}

function GapActions({ item, confirmation, request, added, needsLine, onAction, disabled }) {
  const button = "rounded px-2 py-1 font-medium ring-1 disabled:opacity-50";
  // In the skills list but not yet in any role: offer the experience line.
  if (needsLine) {
    if (request === "experience") {
      return <p className="mt-2 text-[11px] font-medium text-[#62578F]" data-testid="skill-gap-status">{REQUEST_LABELS.experience}</p>;
    }
    return (
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <span className="text-[11px] font-medium text-emerald-700" data-testid="skill-gap-added">Added to your skills.</span>
        <button type="button" disabled={disabled} onClick={() => onAction(item, "experience")} className={`${button} bg-white ring-slate-200`} data-testid="skill-gap-experience">
          Add to experience
        </button>
      </div>
    );
  }
  if (item.classification === "matched") return null;
  // Already added (from the chat, a highlight or here): nothing more to do.
  if (added) {
    return (
      <p className="mt-2 text-[11px] font-medium text-emerald-700" data-testid="skill-gap-added">
        Added to your resume.
      </p>
    );
  }
  if (request || confirmation?.status === "denied") {
    return (
      <p className="mt-2 text-[11px] font-medium text-[#62578F]" data-testid="skill-gap-status">
        {REQUEST_LABELS[request || "lack"]}
      </p>
    );
  }
  if (item.classification === "underrepresented") {
    return (
      <div className="mt-2 flex flex-wrap gap-2">
        <button type="button" disabled={disabled} onClick={() => onAction(item, "strengthen")} className={`${button} bg-white ring-slate-200`} data-testid="skill-gap-strengthen">
          Show it better
        </button>
      </div>
    );
  }
  return (
    <div className="mt-2 flex flex-wrap gap-2">
      <button type="button" disabled={disabled} onClick={() => onAction(item, "have")} className={`${button} bg-[#70659A] text-white ring-[#70659A]`} data-testid="skill-gap-have">
        {item.requires_candidate_confirmation ? "Confirm experience" : "I have this"}
      </button>
      {item.classification === "partially_matched" && (
        <button type="button" disabled={disabled} onClick={() => onAction(item, "strengthen")} className={`${button} bg-white ring-slate-200`} data-testid="skill-gap-strengthen">
          Show it better
        </button>
      )}
      <button type="button" disabled={disabled} onClick={() => onAction(item, "lack")} className={`${button} bg-white ring-slate-200`} data-testid="skill-gap-lack">
        I don't have it
      </button>
    </div>
  );
}

function GapItem({ item, confirmations, requests, added, needsLine, onAction, disabled }) {
  return (
    <div className="rounded-lg bg-slate-50 p-2 text-xs" data-testid="skill-gap-item">
      <div className="flex justify-between gap-2">
        <span className="font-semibold">{item.skill}</span>
        <span className={isRequired(item) ? "font-medium text-slate-700" : "text-slate-500"}>{item.requirement_type || "required"}</span>
      </div>
      {item.explanation && <p className="mt-1 text-slate-600">{item.explanation}</p>}
      {item.candidate_evidence?.length > 0 && (
        <p className="mt-1 text-slate-500">Evidence: {item.candidate_evidence.join(", ")}</p>
      )}
      {onAction && (
        <GapActions
          item={item}
          confirmation={confirmations[item.skillKey]}
          request={requests[item.skillKey]}
          added={added.has(item.skillKey)}
          needsLine={needsLine.has(item.skillKey)}
          onAction={onAction}
          disabled={disabled}
        />
      )}
    </div>
  );
}

/**
 * This job's skill gaps as a short checklist: the next gap to answer is on
 * top, answered in one click; Eve then proposes the matching change.
 */
export default function SkillGapPanel({ skillGaps = [], confirmations = {}, requests = {}, added = new Set(), needsLine = new Set(), onAction, disabled = false, progress = null }) {
  const open = orderGaps(skillGaps.filter((item) => item.classification in RANK));
  const matched = skillGaps.filter((item) => item.classification === "matched");
  const next = open.find((item) => !requests[item.skillKey] && confirmations[item.skillKey]?.status !== "denied" && !added.has(item.skillKey));
  const rest = open.filter((item) => item !== next);
  const itemProps = { confirmations, requests, added, needsLine, onAction, disabled };
  const percentDone = progress?.total ? Math.round((progress.addressed / progress.total) * 100) : 0;
  return (
    <section className="rounded-xl bg-white p-5 shadow-sm" data-testid="skill-gap-analysis">
      <div className="flex items-baseline justify-between gap-2">
        <p className="text-sm font-semibold">Job-specific skill gaps</p>
        {progress?.total > 0 && (
          <p className="text-xs text-slate-600" data-testid="skill-gap-progress">{progress.addressed} of {progress.total} addressed</p>
        )}
      </div>
      {progress?.total > 0 && (
        <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
          <div className="h-full rounded-full bg-[#70659A] transition-all" style={{ width: `${percentDone}%` }} />
        </div>
      )}
      {next ? (
        <div className="mt-3 rounded-lg border border-[#70659A]/40 bg-[#EEEAF8] p-2" data-testid="skill-gap-next">
          <p className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-[#62578F]">Next step</p>
          <GapItem item={next} {...itemProps} />
        </div>
      ) : open.length === 0 ? (
        <p className="mt-3 text-xs text-slate-600" data-testid="skill-gap-none">Your resume covers this job's skills.</p>
      ) : (
        <p className="mt-3 text-xs text-slate-600" data-testid="skill-gap-all-answered">You've answered every gap. Finish any open suggestion in the chat.</p>
      )}
      {OPEN_GROUPS.map(([label, classification]) => {
        const items = rest.filter((item) => item.classification === classification);
        if (!items.length) return null;
        return (
          <div key={classification} className="mt-3">
            <p className="text-xs font-semibold uppercase tracking-wide text-[#62578F]">{label}</p>
            <div className="mt-2 space-y-2">
              {items.map((item) => <GapItem key={`${classification}-${item.skill}`} item={item} {...itemProps} />)}
            </div>
          </div>
        );
      })}
      {matched.length > 0 && (
        <details className="mt-3" data-testid="skill-gap-matched">
          <summary className="cursor-pointer text-xs font-semibold uppercase tracking-wide text-[#62578F]">Matched ({matched.length})</summary>
          <div className="mt-2 space-y-2">
            {matched.map((item) => <GapItem key={`matched-${item.skill}`} item={item} {...itemProps} />)}
          </div>
        </details>
      )}
    </section>
  );
}
