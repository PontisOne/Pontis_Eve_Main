import React from "react";
import axios from "axios";
import { API } from "../lib/apiConfig";

const list = (value) => (Array.isArray(value) ? value : []);

const KIND_LABELS = { section: "section", entry: "entry", bullet: "line", skill: "skill", added: "addition" };

function ItemRow({ node, depth, disabled, onRemove, onMove }) {
  const kind = KIND_LABELS[node.kind] || "item";
  const label = String(node.label || "").replace(/\s+/g, " ").trim();
  const movable = node.kind !== "skill" && node.kind !== "added";
  return (
    <li data-testid="resume-section-item" data-kind={node.kind}>
      <div className={`group flex items-center gap-1 rounded px-1 py-0.5 hover:bg-slate-50 ${depth === 0 ? "font-semibold text-slate-900" : "text-slate-700"}`} style={{ paddingLeft: `${depth * 14 + 4}px` }}>
        <span className={`min-w-0 flex-1 truncate ${node.kind === "added" ? "text-emerald-800" : ""}`} title={label}>{label}</span>
        {movable && (
          <>
            <button type="button" aria-label={`Move ${kind} up: ${label}`} title={node.move_note || "Move up"} disabled={disabled || !node.can_move_up} onClick={() => onMove(node, "up")} className="rounded px-1 text-slate-500 hover:bg-slate-200 disabled:opacity-30" data-testid="resume-section-up">↑</button>
            <button type="button" aria-label={`Move ${kind} down: ${label}`} title={node.move_note || "Move down"} disabled={disabled || !node.can_move_down} onClick={() => onMove(node, "down")} className="rounded px-1 text-slate-500 hover:bg-slate-200 disabled:opacity-30" data-testid="resume-section-down">↓</button>
          </>
        )}
        <button type="button" aria-label={`Remove ${kind}: ${label}`} title={node.can_remove ? "Remove" : "This can't be removed without breaking the layout"} disabled={disabled || !node.can_remove} onClick={() => onRemove(node)} className="rounded px-1 text-slate-500 hover:bg-red-100 hover:text-red-700 disabled:opacity-30" data-testid="resume-section-remove">✕</button>
      </div>
      {node.move_note && depth > 0 && !node.can_move_up && !node.can_move_down && <p className="ml-6 text-[11px] text-slate-400">{node.move_note}</p>}
      {list(node.children).length > 0 && (
        <ul>
          {list(node.children).map((child) => <ItemRow key={child.key} node={child} depth={depth + 1} disabled={disabled} onRemove={onRemove} onMove={onMove} />)}
        </ul>
      )}
    </li>
  );
}

/**
 * The candidate's own resume as sections, entries, lines and skills, each
 * with remove (✕) and move (↑ ↓). Every action is a change written into the
 * candidate's own file, saved and scored like any other, with Undo.
 */
export default function ResumeSections({ candidateId, recommendationId, changes = [], removedIds = [], refreshKey, disabled = false, onRemove, onMove }) {
  const [state, setState] = React.useState({ loading: true, sections: [], supported: true });
  // Every field of the changes that alters the outline: it is read again
  // exactly when it can differ, with the latest changes.
  const signature = JSON.stringify([list(changes).map((change) => [change.change_id, change.action, change.item_key, change.direction, change.original_text, change.content]), list(removedIds)]);
  const latest = React.useRef({ changes, removedIds });
  latest.current = { changes, removedIds };
  React.useEffect(() => {
    if (!candidateId || !recommendationId || !signature) return undefined;
    let active = true;
    const body = { document_changes: list(latest.current.changes), removed_change_ids: list(latest.current.removedIds) };
    axios.post(`${API}/candidate/${candidateId}/jobs/${recommendationId}/resume/outline`, body, { __eveSilentError: true })
      .then(({ data }) => { if (active) setState({ loading: false, sections: list(data?.sections), supported: data?.supported !== false }); })
      .catch(() => { if (active) setState((old) => ({ ...old, loading: false })); });
    return () => { active = false; };
  }, [candidateId, recommendationId, signature, refreshKey]);
  if (!state.supported) return null;
  return (
    <details open className="rounded-xl bg-white p-4 text-sm shadow-sm" data-testid="resume-sections">
      <summary className="cursor-pointer text-base font-semibold">Sections of your resume</summary>
      <p className="mt-1 text-xs text-slate-600">Remove (✕) or move (↑ ↓) any part. Changes go straight into your resume and can be undone.</p>
      {state.loading && state.sections.length === 0
        ? <p className="mt-3 text-xs text-slate-500">Reading your resume…</p>
        : (
          <ul className="mt-3 max-h-80 space-y-1 overflow-y-auto">
            {state.sections.map((node) => <ItemRow key={node.key} node={node} depth={0} disabled={disabled} onRemove={onRemove} onMove={onMove} />)}
          </ul>
        )}
    </details>
  );
}
