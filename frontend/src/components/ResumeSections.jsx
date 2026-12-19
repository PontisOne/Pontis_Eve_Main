import React from "react";
import axios from "axios";
import { ArrowDown, ArrowUp, Check, ChevronDown, Pencil, Trash2, X } from "lucide-react";
import { API } from "../lib/apiConfig";

const list = (value) => (Array.isArray(value) ? value : []);
const tidy = (value) => String(value || "").replace(/\s+/g, " ").trim();

const KIND_LABELS = { section: "section", entry: "entry", bullet: "line", skill: "skill", added: "addition", item: "item" };
// Removing these leaves a recruiter with no way to know or reach the
// candidate: the panel asks first.
const RISKY = { name: "your name", email: "your email", phone: "your phone number" };

function IconButton({ label, title, onClick, disabled, danger = false, testId, children }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={title || label}
      disabled={disabled}
      onClick={onClick}
      className={`inline-flex h-6 w-6 items-center justify-center rounded-md text-slate-500 transition disabled:opacity-30 ${danger ? "hover:bg-red-50 hover:text-red-700" : "hover:bg-slate-100 hover:text-slate-900"}`}
      data-testid={testId}
    >
      {children}
    </button>
  );
}

function Actions({ node, label, disabled, onRemove, onMove, confirmRemove }) {
  const kind = KIND_LABELS[node.kind] || "item";
  const [asking, setAsking] = React.useState(false);
  const movable = node.kind !== "skill" && node.kind !== "added";
  const remove = () => {
    if (confirmRemove && !asking) { setAsking(true); return; }
    setAsking(false);
    onRemove(node);
  };
  if (asking) {
    return (
      <span className="flex shrink-0 items-center gap-1 rounded-md bg-red-50 px-1.5 text-[11px] text-red-800" data-testid="resume-section-confirm">
        {confirmRemove}
        <IconButton label={`Yes, remove ${kind}: ${label}`} onClick={remove} danger disabled={disabled}><Check size={13} /></IconButton>
        <IconButton label="Keep it" onClick={() => setAsking(false)}><X size={13} /></IconButton>
      </span>
    );
  }
  return (
    <span className="flex shrink-0 items-center opacity-60 transition group-hover:opacity-100 group-focus-within:opacity-100">
      {movable && (
        <>
          <IconButton label={`Move ${kind} up: ${label}`} title={node.move_note || "Move up"} disabled={disabled || !node.can_move_up} onClick={() => onMove(node, "up")} testId="resume-section-up"><ArrowUp size={13} /></IconButton>
          <IconButton label={`Move ${kind} down: ${label}`} title={node.move_note || "Move down"} disabled={disabled || !node.can_move_down} onClick={() => onMove(node, "down")} testId="resume-section-down"><ArrowDown size={13} /></IconButton>
        </>
      )}
      <IconButton label={`Remove ${kind}: ${label}`} title={node.can_remove ? `Remove this ${kind}` : "This can't be removed without breaking the layout"} disabled={disabled || !node.can_remove} onClick={remove} danger testId="resume-section-remove"><Trash2 size={13} /></IconButton>
    </span>
  );
}

function SkillChips({ nodes, disabled, onRemove }) {
  const groups = [];
  for (const node of nodes) {
    const name = node.kind === "added" ? "Added for this job" : tidy(node.group);
    const last = groups.at(-1);
    if (last && last.name === name) last.nodes.push(node);
    else groups.push({ name, nodes: [node] });
  }
  return (
    <div className="space-y-2 pt-1">
      {groups.map((group, index) => (
        <div key={`${group.name}-${index}`}>
          {group.name && <p className="mb-1 text-[11px] font-medium text-slate-500">{group.name}</p>}
          <ul className="flex flex-wrap gap-1.5">
            {group.nodes.map((node) => {
              const label = tidy(node.label);
              return (
                <li key={node.key} data-testid="resume-section-item" data-kind={node.kind} className={`inline-flex items-center gap-0.5 rounded-full py-0.5 pl-2.5 pr-0.5 text-xs ring-1 ${node.kind === "added" ? "bg-emerald-50 text-emerald-900 ring-emerald-200" : "bg-slate-50 text-slate-800 ring-slate-200"}`}>
                  <span className="max-w-[180px] truncate" title={label}>{label}</span>
                  <button type="button" aria-label={`Remove ${KIND_LABELS[node.kind] || "skill"}: ${label}`} title={node.kind === "added" ? "Undo this addition" : "Remove this skill"} disabled={disabled || !node.can_remove} onClick={() => onRemove(node)} className="inline-flex h-5 w-5 items-center justify-center rounded-full text-slate-400 hover:bg-red-100 hover:text-red-700 disabled:opacity-30" data-testid="resume-section-remove"><X size={11} /></button>
                </li>
              );
            })}
          </ul>
        </div>
      ))}
    </div>
  );
}

function Line({ node, disabled, onRemove, onMove }) {
  const label = tidy(node.label);
  return (
    <li data-testid="resume-section-item" data-kind={node.kind}>
      <div className="group flex items-start gap-1.5 rounded-md px-1.5 py-1 hover:bg-slate-50">
        <span className={`mt-[7px] h-1 w-1 shrink-0 rounded-full ${node.kind === "added" ? "bg-emerald-500" : "bg-slate-400"}`} />
        <span className={`min-w-0 flex-1 text-xs leading-5 ${node.kind === "added" ? "text-emerald-800" : "text-slate-700"}`}>{label}</span>
        <Actions node={node} label={label} disabled={disabled} onRemove={onRemove} onMove={onMove} />
      </div>
      {node.move_note && !node.can_move_up && !node.can_move_down && node.kind !== "added" && <p className="ml-4 text-[10px] text-slate-400">{node.move_note}</p>}
    </li>
  );
}

function Entry({ node, disabled, onRemove, onMove }) {
  const label = tidy(node.label);
  const children = list(node.children);
  return (
    <li data-testid="resume-section-item" data-kind={node.kind} className="rounded-lg border border-slate-200 bg-white">
      <div className="group flex items-start gap-2 px-2.5 py-2">
        <p className="min-w-0 flex-1 text-[13px] font-medium leading-5 text-slate-900">{label}</p>
        <Actions node={node} label={label} disabled={disabled} onRemove={onRemove} onMove={onMove} confirmRemove="Remove this whole entry?" />
      </div>
      {node.move_note && !node.can_move_up && !node.can_move_down && <p className="-mt-1 px-2.5 pb-1 text-[10px] text-slate-400">{node.move_note}</p>}
      {children.length > 0 && (
        <ul className="border-t border-slate-100 px-1 py-1">
          {children.map((child) => <Line key={child.key} node={child} disabled={disabled} onRemove={onRemove} onMove={onMove} />)}
        </ul>
      )}
    </li>
  );
}

function Section({ node, disabled, onRemove, onMove }) {
  const [open, setOpen] = React.useState(true);
  const label = tidy(node.label);
  const children = list(node.children);
  const skills = node.section === "skills";
  return (
    <li data-testid="resume-section-item" data-kind={node.kind} className="rounded-xl bg-slate-50/70 p-2">
      <div className="group flex items-center gap-1">
        <button type="button" onClick={() => setOpen((value) => !value)} aria-expanded={open} className="flex min-w-0 flex-1 items-center gap-1.5 text-left">
          <ChevronDown size={14} className={`shrink-0 text-slate-400 transition ${open ? "" : "-rotate-90"}`} />
          <span className="truncate text-xs font-semibold uppercase tracking-wide text-slate-700" title={label}>{label}</span>
          <span className="text-[11px] text-slate-400">{children.length}</span>
        </button>
        <Actions node={node} label={label} disabled={disabled} onRemove={onRemove} onMove={onMove} confirmRemove="Remove the whole section?" />
      </div>
      {open && children.length > 0 && (
        skills
          ? <div className="px-1"><SkillChips nodes={children} disabled={disabled} onRemove={onRemove} /></div>
          : (
            <ul className="mt-1.5 space-y-1.5">
              {children.map((child) => (child.kind === "entry"
                ? <Entry key={child.key} node={child} disabled={disabled} onRemove={onRemove} onMove={onMove} />
                : <Line key={child.key} node={child} disabled={disabled} onRemove={onRemove} onMove={onMove} />))}
            </ul>
          )
      )}
    </li>
  );
}

function Field({ field, disabled, onEdit, onRemove }) {
  const [editing, setEditing] = React.useState(false);
  const [asking, setAsking] = React.useState(false);
  const [value, setValue] = React.useState(field.text);
  const risky = RISKY[field.kind];
  const save = () => {
    const next = value.trim();
    setEditing(false);
    if (next && next !== field.text) onEdit(field, next);
  };
  return (
    <li className="group flex items-center gap-2 px-1 py-1" data-testid="resume-personal-field" data-kind={field.kind}>
      <span className="w-16 shrink-0 text-[11px] text-slate-500">{field.label}</span>
      {editing ? (
        <form className="flex min-w-0 flex-1 items-center gap-1" onSubmit={(event) => { event.preventDefault(); save(); }}>
          <input value={value} onChange={(event) => setValue(event.target.value)} aria-label={`Edit ${field.label.toLowerCase()}`} className="min-w-0 flex-1 rounded-md border px-2 py-0.5 text-xs" />
          <IconButton label={`Save ${field.label.toLowerCase()}`} onClick={save} disabled={disabled || !value.trim()}><Check size={13} /></IconButton>
          <IconButton label="Cancel" onClick={() => { setEditing(false); setValue(field.text); }}><X size={13} /></IconButton>
        </form>
      ) : asking ? (
        <span className="flex min-w-0 flex-1 items-center gap-1 rounded-md bg-red-50 px-1.5 text-[11px] text-red-800" data-testid="resume-section-confirm">
          <span className="flex-1">Remove {risky}? Recruiters use it to know and reach you.</span>
          <IconButton label={`Yes, remove ${field.label.toLowerCase()}: ${field.text}`} onClick={() => { setAsking(false); onRemove(field); }} danger disabled={disabled}><Check size={13} /></IconButton>
          <IconButton label="Keep it" onClick={() => setAsking(false)}><X size={13} /></IconButton>
        </span>
      ) : (
        <>
          <span className="min-w-0 flex-1 truncate text-xs text-slate-900" title={field.text}>{field.text}</span>
          <span className="flex shrink-0 opacity-60 transition group-hover:opacity-100 group-focus-within:opacity-100">
            <IconButton label={`Edit ${field.label.toLowerCase()}: ${field.text}`} onClick={() => setEditing(true)} disabled={disabled}><Pencil size={12} /></IconButton>
            <IconButton label={`Remove ${field.label.toLowerCase()}: ${field.text}`} onClick={() => (risky ? setAsking(true) : onRemove(field))} disabled={disabled} danger><Trash2 size={12} /></IconButton>
          </span>
        </>
      )}
    </li>
  );
}

/**
 * The candidate's own resume, part by part, as Eve reads it: personal info,
 * then each section with its entries, lines and skills. Every action is a
 * change written into the candidate's own file for this job only, saved and
 * scored like any other, with Undo.
 */
export default function ResumeSections({ candidateId, recommendationId, changes = [], removedIds = [], refreshKey, disabled = false, onRemove, onMove, onEditField, onRemoveField }) {
  const [state, setState] = React.useState({ loading: true, sections: [], header: [], supported: true });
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
      .then(({ data }) => { if (active) setState({ loading: false, sections: list(data?.sections), header: list(data?.header), supported: data?.supported !== false }); })
      .catch(() => { if (active) setState((old) => ({ ...old, loading: false })); });
    return () => { active = false; };
  }, [candidateId, recommendationId, signature, refreshKey]);
  if (!state.supported) return null;
  return (
    <details open className="group/panel rounded-xl bg-white p-4 text-sm shadow-sm" data-testid="resume-sections">
      <summary className="flex cursor-pointer list-none items-center justify-between gap-2">
        <span className="text-base font-semibold">Your resume, part by part</span>
        <ChevronDown size={16} className="text-slate-400 transition group-open/panel:rotate-180" />
      </summary>
      <p className="mt-1 text-xs text-slate-600">This is how Eve reads your resume. Remove or reorder any part here, or turn on Edit on resume to change its wording. Changes apply to this job only and can be undone.</p>
      {state.loading && state.sections.length === 0
        ? <p className="mt-3 text-xs text-slate-500">Reading your resume…</p>
        : (
          <div className="mt-3 max-h-[26rem] space-y-2 overflow-y-auto pr-1">
            {state.header.length > 0 && onEditField && (
              <div className="rounded-xl bg-slate-50/70 p-2" data-testid="resume-personal-info">
                <p className="px-1 text-xs font-semibold uppercase tracking-wide text-slate-700">Personal info</p>
                <ul className="mt-1">
                  {state.header.map((field) => <Field key={`${field.key}-${field.text}`} field={field} disabled={disabled} onEdit={onEditField} onRemove={onRemoveField} />)}
                </ul>
              </div>
            )}
            <ul className="space-y-2">
              {state.sections.map((node) => <Section key={node.key} node={node} disabled={disabled} onRemove={onRemove} onMove={onMove} />)}
            </ul>
          </div>
        )}
    </details>
  );
}
