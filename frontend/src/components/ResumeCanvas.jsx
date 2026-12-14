import React from "react";
import axios from "axios";
import { API } from "../lib/apiConfig";
import { planLineEdit } from "../lib/resumeLineEdit";

const list = (value) => (Array.isArray(value) ? value : []);
const percent = (value, total) => `${(Number(value) / Number(total)) * 100}%`;

const overlaps = (a, b) => a[0] < b[2] && b[0] < a[2] && a[1] < b[3] && b[1] < a[3];

function boxStyle(bbox, page) {
  const [x0, y0, x1, y1] = bbox;
  return {
    left: percent(x0, page.width),
    top: percent(y0, page.height),
    width: percent(x1 - x0, page.width),
    height: percent(y1 - y0, page.height),
  };
}

function LineEditor({ line, page, error, onSave, onCancel }) {
  const [text, setText] = React.useState(line.text);
  const [x0, , , y1] = line.bbox;
  return (
    <div
      className="absolute z-20 w-[min(560px,90%)] rounded-lg border border-[#70659A] bg-white p-2 shadow-xl"
      style={{ left: percent(Math.min(x0, page.width * 0.4), page.width), top: percent(y1 + 2, page.height) }}
      data-testid="resume-canvas-line-editor"
    >
      <textarea
        value={text}
        onChange={(event) => setText(event.target.value)}
        rows={Math.min(4, Math.max(2, Math.ceil(text.length / 70)))}
        className="w-full resize-y rounded border px-2 py-1 text-sm"
        aria-label="Edit this line"
        // biome-ignore lint/a11y/noAutofocus: the editor opens on an explicit click
        autoFocus
      />
      {error && (
        <p className="mt-1 text-xs text-amber-800" data-testid="resume-canvas-edit-error">
          {error}
        </p>
      )}
      <div className="mt-2 flex justify-end gap-2">
        <button type="button" onClick={onCancel} className="rounded bg-black/[.05] px-3 py-1 text-xs">
          Cancel
        </button>
        <button
          type="button"
          onClick={() => onSave(text.trim())}
          disabled={!text.trim() || text.trim() === line.text}
          className="rounded bg-[#70659A] px-3 py-1 text-xs text-white disabled:opacity-50"
        >
          Update line
        </button>
      </div>
    </div>
  );
}

/**
 * The candidate's own uploaded resume, rendered by the server with this
 * job's approved changes. Changed lines are highlighted; any line can be
 * clicked and rewritten, which becomes an approved page edit.
 */
export default function ResumeCanvas({
  candidateId,
  recommendationId,
  changes,
  savedChanges,
  refreshKey,
  onEditLine,
  onUnavailable,
}) {
  const [draft, setDraft] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState("");
  const [editing, setEditing] = React.useState(null);
  const [editError, setEditError] = React.useState("");
  const unsaved = list(changes);
  const unsavedRef = React.useRef(unsaved);
  unsavedRef.current = unsaved;
  // Re-render only when the changes themselves differ, not on every parent render.
  const signature = JSON.stringify(unsaved.map((change) => [change.change_id, change.content, change.original_text]));

  // `signature` and `refreshKey` trigger a re-render; the changes are read from a ref.
  React.useEffect(() => {
    if (!candidateId || !recommendationId) return undefined;
    let active = true;
    setBusy(true);
    setError("");
    const timer = window.setTimeout(() => {
      axios
        .post(
          `${API}/candidate/${candidateId}/jobs/${recommendationId}/resume/draft`,
          { document_changes: unsavedRef.current },
          { __eveSilentError: true },
        )
        .then(({ data }) => {
          if (active) setDraft(data);
        })
        .catch((failure) => {
          if (!active) return;
          const detail = failure?.response?.data?.detail;
          setError(typeof detail === "string" ? detail : "Your resume could not be rendered right now.");
          // No stored upload to edit: the page offers the text editor instead.
          if (failure?.response?.status === 404) onUnavailable?.();
        })
        .finally(() => {
          if (active) setBusy(false);
        });
    }, 300);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [candidateId, recommendationId, signature, refreshKey]);

  const unsavedIds = new Set(unsaved.map((change) => change.change_id));
  const fallbackCount = list(draft?.fallback_change_ids).length;

  const known = new Map([...list(savedChanges), ...unsaved].map((change) => [change.change_id, change]));
  const openEditor = (pageIndex, index) => {
    setEditError("");
    setEditing({ pageIndex, index });
  };
  const saveLine = (page, line, text) => {
    const touching = list(page.highlights).filter((item) => overlaps(item.bbox, line.bbox));
    if (touching.some((item) => String(item.change_id).endsWith(":heading"))) {
      setEditError("Section headings added for this job cannot be edited here.");
      return;
    }
    const marks = [...new Set(touching.map((item) => item.change_id))]
      .map((id) => known.get(id))
      .filter(Boolean)
      .map((change) => ({ ...change, saved: !unsavedIds.has(change.change_id) }));
    const plan = planLineEdit(line.text, text, marks);
    if (plan.kind === "error") {
      setEditError(plan.message);
      return;
    }
    setEditing(null);
    if (plan.kind !== "none") onEditLine?.(plan);
  };

  return (
    <div data-testid="resume-canvas">
      <div className="mb-2 flex items-center justify-between">
        <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Your resume</p>
        <p className="text-xs text-slate-500">
          {busy ? "Updating…" : "Green lines are changes for this job. Click any line to edit it."}
        </p>
      </div>
      {error && (
        <p className="mb-3 rounded bg-amber-50 p-3 text-sm text-amber-800" data-testid="resume-canvas-error">
          {error}
        </p>
      )}
      {fallbackCount > 0 && (
        <p className="mb-3 rounded bg-sky-50 p-3 text-xs text-sky-900" data-testid="resume-canvas-fallback">
          {fallbackCount === 1 ? "1 change" : `${fallbackCount} changes`} could not fit into your resume's
          layout, so {fallbackCount === 1 ? "it is" : "they are"} added on an extra page at the end.
        </p>
      )}
      {!draft && busy && <p className="rounded bg-slate-100 p-3 text-sm text-slate-600">Loading your resume…</p>}
      <div className={`space-y-4 transition-opacity ${busy && draft ? "opacity-70" : ""}`}>
        {list(draft?.pages).map((page, pageIndex) => (
          <div
            key={pageIndex}
            className="relative w-full overflow-visible rounded border bg-white shadow"
            style={{ aspectRatio: `${page.width} / ${page.height}` }}
            data-testid={`resume-canvas-page-${pageIndex}`}
          >
            <img
              src={page.image}
              alt={`Resume page ${pageIndex + 1}`}
              className="absolute inset-0 h-full w-full select-none"
              draggable={false}
            />
            {list(page.highlights).map((mark, index) => (
              <div
                key={`${mark.change_id}-${index}`}
                className="pointer-events-none absolute rounded-sm bg-green-400/30 ring-1 ring-green-500/40"
                style={boxStyle(mark.bbox, page)}
                data-testid="resume-canvas-highlight"
              />
            ))}
            {list(page.lines).map((line, index) => (
              <button
                key={index}
                type="button"
                title="Edit this line"
                aria-label={`Edit line: ${line.text}`}
                onClick={() => openEditor(pageIndex, index)}
                className="absolute rounded-sm hover:bg-amber-200/30 hover:ring-1 hover:ring-amber-400 focus:outline-none focus:ring-1 focus:ring-[#70659A]"
                style={boxStyle(line.bbox, page)}
                data-testid="resume-canvas-line"
              />
            ))}
            {editing?.pageIndex === pageIndex && page.lines[editing.index] && (
              <LineEditor
                line={page.lines[editing.index]}
                page={page}
                error={editError}
                onCancel={() => setEditing(null)}
                onSave={(text) => saveLine(page, page.lines[editing.index], text)}
              />
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
