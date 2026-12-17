import React from "react";

const SECTION_LABELS = {
  header: "contact details",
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
  if (change?.action === "remove_text") return `Remove from ${section}`;
  if (change?.action === "replace_text") {
    return change.target_entry_identifier ? `Rewrite in ${change.target_entry_identifier}` : `Rewrite ${section}`;
  }
  if (change?.action === "add_entry") return `New ${section} entry`;
  return change?.target_entry_identifier ? `Add to ${change.target_entry_identifier}` : `Add to ${section}`;
}

const shortText = (value, max = 48) => {
  const text = String(value ?? "").replace(/\s+/g, " ").trim();
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
};

/** One line describing what was just done, for the undo message. */
export function summarizeChanges(changes) {
  const items = Array.isArray(changes) ? changes : [];
  if (items.length !== 1) return `Applied ${items.length} changes to your resume`;
  const [change] = items;
  const label = shortText(change?.content);
  if (change?.action === "remove_item") return `Removed "${shortText(String(change?.original_text || "").split("\n")[0])}"`;
  if (change?.action === "move_item") return `Moved "${shortText(String(change?.original_text || "").split("\n")[0], 36)}" ${change?.direction === "up" ? "up" : "down"}`;
  if (change?.action === "remove_text") return `Removed "${shortText(change?.original_text)}"`;
  if (change?.action === "replace_text" && change?.direct && change?.original_text) {
    return `Changed "${shortText(change.original_text, 30)}" to "${shortText(change.content, 30)}"`;
  }
  if (change?.action === "add_skill") return `Added "${label}" to your skills`;
  if (change?.section === "document") return "Updated a line on your resume";
  if (change?.action === "replace_text") return `Rewrote your ${SECTION_LABELS[change?.section] || "resume"}`;
  if (change?.action === "add_entry") return `Added a new ${SECTION_LABELS[change?.section] || "resume"} entry`;
  return `Added a point to ${change?.target_entry_identifier || SECTION_LABELS[change?.section] || "your resume"}`;
}

/**
 * Eve's proposed resume changes. Each one can be kept or left out; the
 * resume beside the chat previews them in place before anything is applied.
 */
export default function ResumeSuggestionCard({ suggestion, onApply, onReject, disabled = false, unplacedIds = [] }) {
  const changes = Array.isArray(suggestion?.document_changes) ? suggestion.document_changes : [];
  const unplaced = new Set(unplacedIds);
  const uid = React.useId();
  const ids = changes.map((change, index) => change.change_id || `index-${index}`);
  const signature = ids.join("|");
  const [selected, setSelected] = React.useState(() => new Set(ids));
  // A new suggestion starts with every change selected.
  React.useEffect(() => { setSelected(new Set(ids)); }, [signature]);
  const chosen = ids.filter((id) => selected.has(id) && !unplaced.has(id));
  const toggle = (id) => setSelected((old) => {
    const next = new Set(old);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });
  const title = changes.length > 1 ? `Eve suggests ${changes.length} changes` : "Eve suggests this change";
  const applyLabel = changes.length > 1 ? `Apply selected (${chosen.length})` : "Apply to Resume";
  return (
    <div className="mb-3 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm" data-testid="eve-suggestion">
      <p className="font-semibold">{title}</p>
      <p className="mt-0.5 text-[11px] text-slate-600">Previewed on your resume with a dashed outline.</p>
      <ul className="mt-2 max-h-56 space-y-2 overflow-y-auto">
        {changes.map((change, index) => {
          const id = ids[index];
          const misfit = unplaced.has(id);
          return (
            <li key={id} className={`rounded bg-white p-2 ${misfit ? "opacity-70" : ""}`} data-testid="eve-suggestion-change">
              <label htmlFor={`${uid}-${index}`} className="flex cursor-pointer items-start gap-2">
                {changes.length > 1 && (
                  <input
                    type="checkbox"
                    id={`${uid}-${index}`}
                    className="mt-0.5"
                    checked={selected.has(id) && !misfit}
                    disabled={disabled || misfit}
                    onChange={() => toggle(id)}
                    aria-label={`Keep: ${change.action === "remove_text" ? `remove ${change.original_text}` : change.content}`}
                    data-testid="eve-suggestion-toggle"
                  />
                )}
                <span className="min-w-0 flex-1">
                  <span className="block text-[11px] font-semibold uppercase tracking-wide text-slate-500">{describeChange(change)}</span>
                  {change.action === "replace_text" && change.original_text && (
                    <span className="mt-1 block text-xs text-slate-500 line-through" data-testid="eve-suggestion-before">{change.original_text}</span>
                  )}
                  <span className={`mt-1 block text-slate-900 ${change.action === "remove_text" ? "line-through" : ""}`}>{change.action === "remove_text" ? change.original_text : change.content}</span>
                  {misfit && (
                    <span className="mt-1 block text-[11px] text-amber-800" data-testid="eve-suggestion-misfit">
                      Doesn't fit an existing section of your resume, so it can't be added.
                    </span>
                  )}
                </span>
              </label>
            </li>
          );
        })}
      </ul>
      <div className="mt-3 flex gap-2">
        <button type="button" onClick={() => onApply(chosen)} disabled={disabled || !chosen.length} className="rounded bg-slate-900 px-3 py-2 text-xs text-white disabled:opacity-50">{applyLabel}</button>
        <button type="button" onClick={onReject} disabled={disabled} className="rounded bg-white px-3 py-2 text-xs disabled:opacity-50">{changes.length > 1 ? "Reject all" : "Reject"}</button>
      </div>
    </div>
  );
}
