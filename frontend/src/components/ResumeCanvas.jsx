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

// Removing these leaves a recruiter with no way to know or reach the
// candidate, so the box asks first.
const RISKY_PARTS = {
  name: "your name",
  email: "your email",
  phone: "your phone number",
};

const EDITABLE_PARTS = new Set(["name", "headline", "email", "phone", "location", "link", "section", "bullet", "text", "item", "skill"]);
const REMOVABLE_PARTS = new Set(["name", "headline", "email", "phone", "location", "link", "bullet", "text", "item", "skill"]);

function PartEditor({ part, page, onSave, onRemove, onAskEve, onCancel }) {
  const editable = EDITABLE_PARTS.has(part.kind);
  const [text, setText] = React.useState(part.text);
  const [confirming, setConfirming] = React.useState(false);
  const [x0, , , y1] = part.bbox;
  const risky = RISKY_PARTS[part.kind];
  const remove = () => {
    if (risky && !confirming) {
      setConfirming(true);
      return;
    }
    onRemove(part);
  };
  return (
    <div
      className="absolute z-30 w-[min(520px,92%)] rounded-xl border border-[#70659A]/40 bg-white p-3 text-sm shadow-xl"
      style={{ left: percent(Math.min(x0, page.width * 0.4), page.width), top: percent(y1 + 3, page.height) }}
      data-testid="resume-part-editor"
    >
      <p className="text-[11px] font-semibold uppercase tracking-wide text-[#70659A]">{part.name}</p>
      {editable ? (
        <textarea
          value={text}
          onChange={(event) => setText(event.target.value)}
          rows={Math.min(5, Math.max(1, Math.ceil(text.length / 70)))}
          className="mt-1 w-full resize-y rounded-lg border px-2 py-1.5 text-sm"
          aria-label={`Edit ${part.name.toLowerCase()}`}
          // biome-ignore lint/a11y/noAutofocus: the editor opens on an explicit click
          autoFocus
        />
      ) : (
        <p className="mt-1 text-slate-800">{part.label || part.text}</p>
      )}
      {confirming && (
        <p className="mt-2 rounded-lg bg-amber-50 p-2 text-xs text-amber-900" data-testid="resume-part-confirm">
          Remove {risky} from this resume? Recruiters use it to know and reach you.
        </p>
      )}
      <div className="mt-2 flex flex-wrap justify-end gap-2">
        <button type="button" onClick={onCancel} className="rounded-lg px-3 py-1 text-xs text-slate-600 hover:bg-slate-100">
          Cancel
        </button>
        {onAskEve && (
          <button type="button" onClick={() => onAskEve(part)} className="rounded-lg bg-[#EEEAF8] px-3 py-1 text-xs font-medium text-[#2E2650]" data-testid="resume-part-ask">
            Ask Eve
          </button>
        )}
        {REMOVABLE_PARTS.has(part.kind) && onRemove && (
          <button type="button" onClick={remove} className="rounded-lg bg-red-50 px-3 py-1 text-xs font-medium text-red-700 hover:bg-red-100" data-testid="resume-part-remove">
            {confirming ? "Yes, remove it" : "Remove"}
          </button>
        )}
        {editable && (
          <button
            type="button"
            onClick={() => onSave(part, text.trim())}
            disabled={!text.trim() || text.trim() === part.text}
            className="rounded-lg bg-[#70659A] px-3 py-1 text-xs font-medium text-white disabled:opacity-50"
            data-testid="resume-part-save"
          >
            Save
          </button>
        )}
      </div>
    </div>
  );
}

function PageSkeleton() {
  return (
    <div
      className="relative w-full animate-pulse rounded border bg-white p-[8%] shadow"
      style={{ aspectRatio: "595 / 842" }}
      data-testid="resume-canvas-skeleton"
      role="status"
      aria-label="Loading your resume"
    >
      <div className="mx-auto h-5 w-1/2 rounded bg-slate-200" />
      <div className="mx-auto mt-3 h-3 w-2/3 rounded bg-slate-100" />
      {[0, 1, 2, 3].map((block) => (
        <div key={block} className="mt-8 space-y-2">
          <div className="h-3 w-1/4 rounded bg-slate-200" />
          <div className="h-2.5 w-full rounded bg-slate-100" />
          <div className="h-2.5 w-11/12 rounded bg-slate-100" />
          <div className="h-2.5 w-4/5 rounded bg-slate-100" />
        </div>
      ))}
    </div>
  );
}

/**
 * The candidate's own uploaded resume, rendered by the server with this
 * job's changes. Applied changes are green; Eve's open suggestions are
 * previewed with a dashed outline. Clicking a highlight shows what changed
 * (with Undo, or Accept/Reject for a suggestion); any other line can be
 * clicked and rewritten, which becomes an approved page edit.
 */
export default function ResumeCanvas({
  candidateId,
  recommendationId,
  changes,
  previewChanges,
  removedIds,
  savedChanges,
  refreshKey,
  onEditLine,
  onUnavailable,
  onUndo,
  onAcceptPreview,
  onRejectPreview,
  onRendered,
  onEditPart,
  onRemovePart,
  onAskEve,
}) {
  // "Edit on resume": boxes around every part, and editing, only when on.
  const [editMode, setEditMode] = React.useState(false);
  const [selectedPart, setSelectedPart] = React.useState(null);
  const [draft, setDraft] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState("");
  const [editing, setEditing] = React.useState(null);
  const [editError, setEditError] = React.useState("");
  const [attempt, setAttempt] = React.useState(0);
  const [selectedMark, setSelectedMark] = React.useState(null);
  const unsaved = list(changes);
  const preview = list(previewChanges);
  const removed = list(removedIds);
  const requestRef = React.useRef(null);
  requestRef.current = { document_changes: [...unsaved, ...preview], removed_change_ids: removed };
  const renderedRef = React.useRef(onRendered);
  renderedRef.current = onRendered;
  // Re-render only when the changes themselves differ, not on every parent render.
  const signature = JSON.stringify([
    [...unsaved, ...preview].map((change) => [change.change_id, change.content, change.original_text]),
    removed,
  ]);

  // `signature`, `refreshKey` and `attempt` trigger a render; the request is read from a ref.
  React.useEffect(() => {
    if (!candidateId || !recommendationId) return undefined;
    let active = true;
    setBusy(true);
    setError("");
    const timer = window.setTimeout(() => {
      axios
        .post(
          `${API}/candidate/${candidateId}/jobs/${recommendationId}/resume/draft`,
          requestRef.current,
          { __eveSilentError: true },
        )
        .then(({ data }) => {
          if (!active) return;
          setDraft(data);
          setSelectedMark(null);
          renderedRef.current?.(data);
        })
        .catch((failure) => {
          if (!active) return;
          const detail = failure?.response?.data?.detail;
          setError(typeof detail === "string" ? detail : "Your resume could not be rendered right now.");
          // No stored upload to edit: the page offers the text view instead.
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
  }, [candidateId, recommendationId, signature, refreshKey, attempt]);

  const unsavedIds = new Set(unsaved.map((change) => change.change_id));
  const previewIds = new Set(preview.map((change) => change.change_id));
  // A suggestion that does not fit is shown on its card, not as a lost change.
  const unplacedCount = list(draft?.unplaced_change_ids).filter((id) => !previewIds.has(id)).length;
  const known = new Map([...list(savedChanges), ...unsaved, ...preview].map((change) => [change.change_id, change]));
  const hasHighlights = list(draft?.pages).some((page) => list(page.highlights).length > 0);

  const openEditor = (pageIndex, index) => {
    setEditError("");
    setSelectedMark(null);
    setSelectedPart(null);
    setEditing({ pageIndex, index });
  };
  const saveLine = (page, line, text) => {
    const touching = list(page.highlights).filter((item) => overlaps(item.bbox, line.bbox) && !previewIds.has(item.change_id));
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

  const markPopover = (page, pageIndex, mark) => {
    const change = known.get(mark.change_id);
    const isPreview = previewIds.has(mark.change_id);
    const lineIndex = list(page.lines).findIndex((line) => overlaps(line.bbox, mark.bbox));
    const [x0, , , y1] = mark.bbox;
    const close = () => setSelectedMark(null);
    return (
      <div
        className="absolute z-30 w-[min(340px,90%)] rounded-lg border border-slate-200 bg-white p-3 text-xs shadow-xl"
        style={{ left: percent(Math.min(x0, page.width * 0.5), page.width), top: percent(y1 + 2, page.height) }}
        data-testid="resume-canvas-mark-popover"
      >
        <p className="font-semibold text-slate-700">{isPreview ? "Eve's suggestion (not applied yet)" : "Added for this job"}</p>
        {change?.content && <p className="mt-1 text-slate-900">{change.content}</p>}
        <div className="mt-2 flex flex-wrap gap-2">
          {isPreview ? (
            <>
              <button type="button" onClick={() => { close(); onAcceptPreview?.(mark.change_id); }} className="rounded bg-slate-900 px-3 py-1 text-white" data-testid="resume-canvas-accept">Accept</button>
              <button type="button" onClick={() => { close(); onRejectPreview?.(mark.change_id); }} className="rounded bg-black/[.05] px-3 py-1" data-testid="resume-canvas-reject">Reject</button>
            </>
          ) : (
            <>
              {onUndo && <button type="button" onClick={() => { close(); onUndo([mark.change_id]); }} className="rounded bg-slate-900 px-3 py-1 text-white" data-testid="resume-canvas-undo">Undo this change</button>}
              {lineIndex >= 0 && <button type="button" onClick={() => openEditor(pageIndex, lineIndex)} className="rounded bg-black/[.05] px-3 py-1" data-testid="resume-canvas-edit-marked">Edit this line</button>}
            </>
          )}
          <button type="button" onClick={close} className="rounded px-2 py-1 text-slate-500">Close</button>
        </div>
      </div>
    );
  };

  return (
    <div data-testid="resume-canvas">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Your resume</p>
        <div className="flex items-center gap-3">
          <p className="text-xs text-slate-500">
            {busy ? "Updating…" : editMode ? "Click any box to edit or remove that part." : "Turn on Edit on resume to change any part."}
          </p>
          <button
            type="button"
            role="switch"
            aria-checked={editMode}
            onClick={() => { setEditMode((value) => !value); setEditing(null); setSelectedPart(null); }}
            className={`inline-flex items-center gap-2 rounded-full px-3 py-1 text-xs font-medium ring-1 transition ${editMode ? "bg-[#70659A] text-white ring-[#70659A]" : "bg-white text-slate-700 ring-slate-300 hover:bg-slate-50"}`}
            data-testid="resume-edit-toggle"
          >
            <span className={`inline-block h-3 w-6 rounded-full p-0.5 transition ${editMode ? "bg-white/40" : "bg-slate-200"}`}>
              <span className={`block h-2 w-2 rounded-full bg-white shadow transition ${editMode ? "translate-x-3" : ""}`} />
            </span>
            Edit on resume
          </button>
        </div>
      </div>
      {hasHighlights && (
        <div className="mb-2 flex flex-wrap gap-4 text-[11px] text-slate-600" data-testid="resume-canvas-legend">
          <span className="inline-flex items-center gap-1.5"><span className="inline-block h-3 w-5 rounded-sm bg-green-400/40 ring-1 ring-green-500/50" />Added for this job</span>
          {preview.length > 0 && <span className="inline-flex items-center gap-1.5"><span className="inline-block h-3 w-5 rounded-sm border-2 border-dashed border-violet-500 bg-violet-300/20" />Eve's suggestion, not applied yet</span>}
        </div>
      )}
      {error && (
        <div className="mb-3 flex items-center justify-between gap-3 rounded bg-amber-50 p-3 text-sm text-amber-800" data-testid="resume-canvas-error">
          <p>{error}{draft ? " Showing the last version that loaded." : ""}</p>
          <button
            type="button"
            onClick={() => setAttempt((value) => value + 1)}
            disabled={busy}
            className="shrink-0 rounded bg-white px-3 py-1 text-xs font-medium ring-1 ring-amber-300 disabled:opacity-50"
            data-testid="resume-canvas-retry"
          >
            Try again
          </button>
        </div>
      )}
      {!error && draft?.warning && (
        <p className="mb-3 rounded bg-amber-50 p-3 text-xs text-amber-800" data-testid="resume-canvas-warning">
          {draft.warning}
        </p>
      )}
      {unplacedCount > 0 && (
        <p className="mb-3 rounded bg-amber-50 p-3 text-xs text-amber-900" data-testid="resume-canvas-unplaced">
          {unplacedCount === 1 ? "1 change doesn't" : `${unplacedCount} changes don't`} fit into an existing
          section of your resume, so {unplacedCount === 1 ? "it is" : "they are"} left out. No new section is
          added.
        </p>
      )}
      {!draft && busy && <PageSkeleton />}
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
            {editMode && list(page.parts).length > 0 && [...list(page.parts)].sort((a, b) => a.depth - b.depth).map((part, index) => {
              const active = selectedPart?.pageIndex === pageIndex && selectedPart.part === part;
              return (
                <button
                  key={`${part.id}-${index}`}
                  type="button"
                  title={`${part.name}: ${part.label || part.text}`}
                  aria-label={`Edit ${part.name.toLowerCase()}: ${part.label || part.text}`}
                  onClick={(event) => { event.stopPropagation(); setEditing(null); setSelectedMark(null); setSelectedPart({ pageIndex, part }); }}
                  className={`group absolute rounded-sm border border-dashed transition ${active ? "border-[#70659A] bg-[#70659A]/10" : "border-[#70659A]/35 hover:border-[#70659A] hover:bg-[#70659A]/5"}`}
                  style={{ ...boxStyle([part.bbox[0] - 2, part.bbox[1] - 1, part.bbox[2] + 2, part.bbox[3] + 1], page), zIndex: 5 + part.depth }}
                  data-testid="resume-canvas-part"
                  data-kind={part.kind}
                >
                  <span className="pointer-events-none absolute -top-3.5 left-0 hidden rounded bg-[#70659A] px-1 text-[9px] font-medium leading-3 text-white group-hover:block">{part.name}</span>
                </button>
              );
            })}
            {editMode && list(page.parts).length === 0 && list(page.lines).map((line, index) => (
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
            {list(page.highlights).map((mark, index) => {
              const isPreview = previewIds.has(mark.change_id);
              const content = known.get(mark.change_id)?.content || "";
              return (
                <button
                  key={`${mark.change_id}-${index}`}
                  type="button"
                  title={isPreview ? "Eve's suggestion" : "Added for this job"}
                  aria-label={isPreview ? `Eve's suggestion: ${content}` : `Change for this job: ${content}`}
                  onClick={() => { setEditing(null); setSelectedMark({ pageIndex, index }); }}
                  className={`absolute z-10 rounded-sm ${isPreview ? "border-2 border-dashed border-violet-500 bg-violet-300/20" : "bg-green-400/30 ring-1 ring-green-500/40"}`}
                  style={boxStyle(mark.bbox, page)}
                  data-testid={isPreview ? "resume-canvas-preview" : "resume-canvas-highlight"}
                />
              );
            })}
            {selectedPart?.pageIndex === pageIndex && (
              <PartEditor
                key={`${selectedPart.part.id}-${selectedPart.part.bbox.join(",")}`}
                part={selectedPart.part}
                page={page}
                onCancel={() => setSelectedPart(null)}
                onSave={(part, text) => { setSelectedPart(null); onEditPart?.(part, text); }}
                onRemove={onRemovePart ? (part) => { setSelectedPart(null); onRemovePart(part); } : null}
                onAskEve={onAskEve ? (part) => { setSelectedPart(null); onAskEve(part); } : null}
              />
            )}
            {selectedMark?.pageIndex === pageIndex && page.highlights?.[selectedMark.index]
              && markPopover(page, pageIndex, page.highlights[selectedMark.index])}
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
