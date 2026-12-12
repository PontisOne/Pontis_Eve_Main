const SECTION_LABELS = {
  summary: "summary",
  skills: "skills",
  work_experience: "experience",
  projects: "projects",
  education: "education",
  certifications: "certifications",
};

export function describeChange(change) {
  const section = SECTION_LABELS[change?.section] || "resume";
  if (change?.action === "add_skill") return "Add skill";
  if (change?.action === "replace_text") {
    return change.target_entry_identifier ? `Rewrite in ${change.target_entry_identifier}` : `Rewrite ${section}`;
  }
  if (change?.action === "add_entry") return `New ${section} entry`;
  return change?.target_entry_identifier ? `Add to ${change.target_entry_identifier}` : `Add to ${section}`;
}

/** Eve's proposed resume changes, shown for explicit approval before saving. */
export default function ResumeSuggestionCard({ suggestion, onApply, onReject, disabled = false }) {
  const changes = Array.isArray(suggestion?.document_changes) ? suggestion.document_changes : [];
  const title = changes.length > 1 ? `Eve suggests ${changes.length} changes` : "Eve suggests this change";
  return (
    <div className="mb-3 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm" data-testid="eve-suggestion">
      <p className="font-semibold">{title}</p>
      <ul className="mt-2 max-h-56 space-y-2 overflow-y-auto">
        {changes.map((change, index) => (
          <li key={change.change_id || index} className="rounded bg-white p-2" data-testid="eve-suggestion-change">
            <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">{describeChange(change)}</p>
            {change.action === "replace_text" && change.original_text && (
              <p className="mt-1 text-xs text-slate-500 line-through" data-testid="eve-suggestion-before">{change.original_text}</p>
            )}
            <p className="mt-1 text-slate-900">{change.content}</p>
          </li>
        ))}
      </ul>
      <div className="mt-3 flex gap-2">
        <button type="button" onClick={onApply} disabled={disabled} className="rounded bg-slate-900 px-3 py-2 text-xs text-white disabled:opacity-50">Apply to Resume</button>
        <button type="button" onClick={onReject} disabled={disabled} className="rounded bg-white px-3 py-2 text-xs disabled:opacity-50">Reject</button>
      </div>
    </div>
  );
}
