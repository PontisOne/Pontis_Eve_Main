import React from "react";
import { Plus, Send, Pause, Play, ChevronDown, Phone, CircleCheck, LoaderCircle, Undo2 } from "lucide-react";
import { repairMojibake } from "@/lib/textEncoding";

function CallSummaryPill({ label, time }) {
  return (
    <div className="flex justify-center">
      <div
        data-testid="call-summary-pill"
        className="inline-flex items-center gap-2.5 bg-white border border-black/[0.06] rounded-full pl-2 pr-4 py-1.5 shadow-[0_1px_2px_rgba(0,0,0,0.03)]"
      >
        <span className="w-6 h-6 rounded-full bg-black/[0.04] flex items-center justify-center">
          <Phone
            className="w-3 h-3 text-[#4A4A48]"
            strokeWidth={1.75}
            fill="#4A4A48"
          />
        </span>
        <span className="text-[12px] text-[#1F1F1F] font-normal">
          {label}
        </span>
        <span className="text-[11px] text-[#9A9A98]">{time}</span>
      </div>
    </div>
  );
}
function DayDivider({ label }) {
  return (
    <div className="flex items-center justify-center py-1">
      <span className="text-[11px] font-normal text-[#9A9A98]">{label}</span>
    </div>
  );
}
function ActionSummary({ label }) {
  return (
    <div className="flex items-center justify-center py-2">
      <button
        data-testid="chat-action-summary"
        className="inline-flex items-center gap-1 text-[11.5px] text-[#9A9A98] hover:text-[#1F1F1F] transition-colors"
      >
        <span>{label}</span>
        <ChevronDown className="w-3 h-3" strokeWidth={1.75} />
      </button>
    </div>
  );
}

function formatEditValue(value) {
  if (value === null || value === undefined || value === "") return "";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return repairMojibake(String(value));
}

/**
 * Confirms an explicit profile edit Eve has already saved. The values come
 * from the backend's applied operations, not from Eve's wording, so the card
 * always shows exactly what is now on the profile.
 */
export function ProfileEditCard({ edit, onView }) {
  const changes = Array.isArray(edit?.changes) ? edit.changes : [];
  if (!changes.length) return null;
  const problems = Array.isArray(edit?.problems) ? edit.problems : [];
  return (
    <div
      data-testid="profile-edit-card"
      role="status"
      className="profile-edit-card mt-2 max-w-[92%] rounded-xl border border-[#D8D5E3] bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(0,0,0,0.03)]"
    >
      <div className="flex items-center gap-1.5 text-[12px] font-semibold text-[#3F7A4F]">
        <CircleCheck className="h-3.5 w-3.5" strokeWidth={2} aria-hidden="true" />
        <span>{edit?.undone ? "Changes undone" : "Profile updated"}</span>
      </div>
      <ul className="mt-2 space-y-2">
        {changes.map((change, index) => {
          const before = formatEditValue(change?.before);
          const after = formatEditValue(change?.after);
          return (
            <li key={`${change?.label}-${index}`} data-testid="profile-edit-change" className="text-[12px] leading-[1.5]">
              <p className="font-medium text-[#4A4A48]">
                {repairMojibake(String(change?.label || "Profile"))}
                {change?.count > 1 ? <span className="font-normal text-[#9A9A98]"> · {change.count} places</span> : null}
              </p>
              {before && (
                <p className="text-[#9A9A98] line-through decoration-[#C9C6D3]" data-testid="profile-edit-before">{before}</p>
              )}
              {after && <p className="text-[#1F1F1F]" data-testid="profile-edit-after">{after}</p>}
            </li>
          );
        })}
      </ul>
      {problems.length > 0 && (
        <p data-testid="profile-edit-problems" className="mt-2 text-[11.5px] text-[#8A5A00]">
          {problems.join(" ")}
        </p>
      )}
      {onView && (
        <button
          type="button"
          data-testid="profile-edit-view"
          onClick={() => onView(edit)}
          className="mt-2.5 text-[11.5px] font-medium text-[#6A5E9D] underline underline-offset-2 hover:text-[#1F1F1F]"
        >
          Show on profile
        </button>
      )}
    </div>
  );
}

/**
 * Lists the candidate's recent chat edits so they pick exactly what to undo.
 * Nothing changes until they press Undo; each undo restores what that edit
 * replaced, so other edits stay as they are.
 */
export function UndoOptionsCard({ edit, onUndo, disabled = false }) {
  const options = Array.isArray(edit?.undo_options) ? edit.undo_options : [];
  const [selected, setSelected] = React.useState(
    () => new Set(options.filter((option) => option?.selected).map((option) => option.id)),
  );
  const [state, setState] = React.useState("idle"); // idle | working | done
  if (!options.length) return null;
  const done = state === "done";
  const toggle = (id) => {
    setSelected((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };
  const submit = async () => {
    if (!onUndo || !selected.size || state !== "idle") return;
    setState("working");
    const ok = await onUndo(options.filter((option) => selected.has(option.id)).map((option) => option.id));
    setState(ok ? "done" : "idle");
  };
  return (
    <div
      data-testid="undo-options-card"
      className="profile-edit-card mt-2 max-w-[92%] rounded-xl border border-[#D8D5E3] bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(0,0,0,0.03)]"
    >
      <div className="flex items-center gap-1.5 text-[12px] font-semibold text-[#4A4A48]">
        <Undo2 className="h-3.5 w-3.5" strokeWidth={2} aria-hidden="true" />
        <span>{done ? "Undone" : "Pick the changes to undo"}</span>
      </div>
      <ul className="mt-2 space-y-1.5">
        {options.map((option) => {
          const before = formatEditValue(option?.before);
          const after = formatEditValue(option?.after);
          const inputId = `undo-option-${option.id}`;
          return (
            <li key={option.id} data-testid="undo-option" className="text-[12px] leading-[1.5]">
              <label htmlFor={inputId} className="flex cursor-pointer items-start gap-2 rounded-lg px-1.5 py-1 hover:bg-[#F5F4F9]">
                <input
                  id={inputId}
                  type="checkbox"
                  data-testid="undo-option-checkbox"
                  className="mt-[3px] h-3.5 w-3.5 accent-[#6A5E9D]"
                  checked={selected.has(option.id)}
                  disabled={done || state === "working"}
                  onChange={() => toggle(option.id)}
                />
                <span className="min-w-0">
                  <span className="block font-medium text-[#4A4A48]">{repairMojibake(String(option?.label || "Profile edit"))}</span>
                  {after && <span className="block text-[#9A9A98] line-through decoration-[#C9C6D3]">{after}</span>}
                  {before ? (
                    <span className="block text-[#1F1F1F]">Back to: {before}</span>
                  ) : (
                    <span className="block text-[#1F1F1F]">{after ? "Remove it again" : "Put it back"}</span>
                  )}
                  {option?.exact === false && (
                    <span className="block text-[11px] text-[#8A5A00]">Restored from your resume</span>
                  )}
                </span>
              </label>
            </li>
          );
        })}
      </ul>
      {!done && (
        <button
          type="button"
          data-testid="undo-submit"
          onClick={submit}
          disabled={disabled || !selected.size || state !== "idle"}
          className="mt-2.5 inline-flex items-center gap-1.5 rounded-full bg-[#1F1F1F] px-3.5 py-1.5 text-[12px] font-medium text-white transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
        >
          {state === "working" && <LoaderCircle className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
          {state === "working"
            ? "Undoing…"
            : selected.size > 1
              ? `Undo ${selected.size} changes`
              : "Undo"}
        </button>
      )}
    </div>
  );
}

// Eve's new replies appear word by word, like someone typing. The reply is
// already complete and checked on the server; this only paces how it shows.
// Each message is revealed once per page load, never on a re-render, and
// never for people who prefer reduced motion.
const revealedMessageIds = new Set();
const REVEAL_TOTAL_MS = 1400;
const REVEAL_MIN_STEP_MS = 18;
const REVEAL_MAX_STEP_MS = 45;

function prefersReducedMotion() {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return true;
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

export function revealStepMs(wordCount) {
  if (wordCount <= 0) return REVEAL_MIN_STEP_MS;
  return Math.min(REVEAL_MAX_STEP_MS, Math.max(REVEAL_MIN_STEP_MS, Math.round(REVEAL_TOTAL_MS / wordCount)));
}

export function EveMessage({ id, content, reveal = false, onReveal }) {
  const text = repairMojibake(content);
  const words = React.useMemo(() => text.match(/\S+\s*/g) || [text], [text]);
  const [shown, setShown] = React.useState(() =>
    reveal && id && !revealedMessageIds.has(id) && !prefersReducedMotion() ? 0 : null,
  );
  const revealing = shown !== null;

  React.useEffect(() => {
    if (!revealing) return undefined;
    revealedMessageIds.add(id);
    const timer = window.setInterval(() => {
      setShown((count) => {
        if (count === null || count + 1 >= words.length) {
          window.clearInterval(timer);
          return null;
        }
        return count + 1;
      });
    }, revealStepMs(words.length));
    return () => window.clearInterval(timer);
  }, [id, revealing, words.length]);

  React.useEffect(() => {
    if (onReveal) onReveal();
  }, [shown, onReveal]);

  return (
    <div className="max-w-[92%] pr-2" data-testid="eve-message">
      <p className="text-[13.5px] leading-[1.65] text-[#1F1F1F] whitespace-pre-wrap font-normal">
        {revealing ? (
          <>
            <span className="sr-only">{text}</span>
            <span aria-hidden="true" data-testid="eve-message-revealing">
              {words.slice(0, shown + 1).join("")}
            </span>
          </>
        ) : (
          text
        )}
      </p>
    </div>
  );
}

function UserMessage({ content }) {
  return (
    <div className="flex justify-end">
      <div
        data-testid="user-message-bubble"
        className="max-w-[70%] bg-white border border-black/[0.06] rounded-2xl px-4 py-2 text-[13.5px] text-[#1F1F1F] font-normal shadow-[0_1px_2px_rgba(0,0,0,0.03)]"
      >
        {repairMojibake(content)}
      </div>
    </div>
  );
}

export default function ChatHub({
  chats,
  inputValue,
  setInputValue,
  onSend,
  sending,
  eveStarting = false,
  chatReady = true,
  onPause,
  onResume,
  paused = false,
  onMicClick,
  composerFocusToken,
  pendingConfirmation,
  confirmationState = "idle",
  onConfirm,
  onReject,
  chatError,
  onRetryChat,
  onViewProfileEdit,
  onUndoProfileEdits,
  onAddExperience,
  progressLabel,
  pauseLocked = false,
}) {
  const scrollRef = React.useRef(null);
  const inputRef = React.useRef(null);
  const fileInputRef = React.useRef(null);
  const [attachment, setAttachment] = React.useState(null);
  const [attachmentError, setAttachmentError] = React.useState("");

  const resizeInput = React.useCallback(() => {
    const input = inputRef.current;
    if (!input) return;

    const maxHeight = 160;
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, maxHeight)}px`;
    input.style.overflowY = input.scrollHeight > maxHeight ? "auto" : "hidden";
  }, []);

  const scrollToBottom = React.useCallback(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, []);

  React.useEffect(() => {
    scrollToBottom();
  }, [chats, sending, eveStarting, progressLabel, scrollToBottom]);

  React.useEffect(() => {
    resizeInput();
  }, [inputValue, resizeInput]);

  React.useEffect(() => {
    if (!composerFocusToken) return;
    inputRef.current?.focus();
  }, [composerFocusToken]);

  const handleAttachmentChange = async (event) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    const allowedTypes = new Set([
      "text/plain",
      "text/markdown",
      "text/csv",
      "application/json",
    ]);
    const allowedExtension = /\.(txt|md|csv|json|log)$/i.test(file.name);
    if (!allowedTypes.has(file.type) && !allowedExtension) {
      setAttachment(null);
      setAttachmentError("Use a text file");
      return;
    }
    if (file.size > 100_000) {
      setAttachment(null);
      setAttachmentError("File too large");
      return;
    }
    try {
      const content = typeof file.text === "function"
        ? await file.text()
        : await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ""));
          reader.onerror = reject;
          reader.readAsText(file);
        });
      setAttachment({ name: file.name, content: content.slice(0, 80_000) });
      setAttachmentError("");
    } catch {
      setAttachment(null);
      setAttachmentError("Couldn’t read file");
    }
  };

  const handleSubmit = async (event) => {
    event.preventDefault();
    const selectedAttachment = attachment;
    const result = await onSend(event, selectedAttachment);
    if (result !== false) setAttachment(null);
  };

  return (
    <section
      data-testid="center-ai-hub"
      className="h-full w-full flex flex-col bg-[#FBFBF9] min-h-0"
    >
      {/* Scrollable chat feed */}
      <div
        ref={scrollRef}
        className="flex-1 overflow-y-auto eve-scroll px-6 pt-6 pb-4 space-y-5"
      >
        {chats.map((c) => {
          if (c.isDayDivider) return <DayDivider key={c.id} label={c.label} />;
          if (c.isCallSummary)
            return (
              <CallSummaryPill key={c.id} label={c.label} time={c.time} />
            );
          if (c.isActionSummary)
            return <ActionSummary key={c.id} label={c.label} />;

          if (c.sender === "user") return <UserMessage key={c.id} content={c.content} />;
          return (
            <div key={c.id}>
              <EveMessage id={c.id} content={c.content} reveal={Boolean(c.reveal)} onReveal={scrollToBottom} />
              {c.profileEdit?.status === "undo_options" ? (
                <UndoOptionsCard edit={c.profileEdit} onUndo={onUndoProfileEdits} disabled={sending} />
              ) : (
                c.profileEdit && <ProfileEditCard edit={c.profileEdit} onView={onViewProfileEdit} />
              )}
            </div>
          );
        })}

        {(sending || eveStarting) && (
          <div
            data-testid="typing-indicator"
            role="status"
            aria-live="polite"
            className="flex items-center gap-2 pl-1 text-[12px] text-[#9A9A98]"
          >
            <span className="w-1.5 h-1.5 rounded-full bg-[#B5B5B3] animate-pulse" />
            <span
              className="w-1.5 h-1.5 rounded-full bg-[#B5B5B3] animate-pulse"
              style={{ animationDelay: "120ms" }}
            />
            <span
              className="w-1.5 h-1.5 rounded-full bg-[#B5B5B3] animate-pulse"
              style={{ animationDelay: "240ms" }}
            />
            <span className="ml-1" data-testid="chat-progress-label">
              {repairMojibake(progressLabel || (sending ? "Eve is working on it…" : "Eve is typing…"))}
            </span>
          </div>
        )}
      </div>

      {pendingConfirmation && (
        <div data-testid="pending-confirmation" className="mx-6 mb-3 rounded-xl border border-amber-200 bg-amber-50 p-3 text-[12px] text-[#4A4A48]">
          <p className="font-medium text-[#1F1F1F]">Confirm profile change</p>
          <p className="mt-1">
            {pendingConfirmation.field}: {String(pendingConfirmation.existing_value ?? "Not provided yet")} → {String(pendingConfirmation.proposed_value ?? "Not provided")}
          </p>
          {confirmationState === "processing" ? (
            <p className="mt-2">Processing…</p>
          ) : (
            <div className="mt-2 flex gap-2">
              <button type="button" data-testid="confirm-profile-change" onClick={onConfirm} className="rounded-full bg-[#1F1F1F] px-3 py-1.5 text-white">Confirm</button>
              <button type="button" data-testid="reject-profile-change" onClick={onReject} className="rounded-full border border-black/[0.12] bg-white px-3 py-1.5">Reject</button>
            </div>
          )}
        </div>
      )}

      {chatError && (
        <div data-testid="chat-error" className="mx-6 mb-3 rounded-xl border border-red-200 bg-red-50 p-3 text-[12px] text-red-800">
          <span>{chatError}</span>
          {onRetryChat && (
            <button type="button" data-testid="retry-chat" onClick={onRetryChat} className="ml-3 underline">
              Retry
            </button>
          )}
        </div>
      )}

      {attachmentError && (
        <p data-testid="chat-attachment-error" className="mx-6 mb-2 text-[11.5px] text-red-700">
          {attachmentError}
        </p>
      )}

      {/* Composer */}
      <div className="px-6 pb-6 pt-2">
        {onAddExperience && <button type="button" onClick={onAddExperience} className="mb-2 text-xs font-medium text-[#62578F] underline">Add work experience</button>}
        <form
          onSubmit={handleSubmit}
          data-testid="chat-input-area"
          aria-busy={sending}
          className="flex items-end gap-2 bg-white border border-black/[0.06] rounded-2xl pl-3 pr-1.5 py-1.5 shadow-[0_2px_6px_rgba(0,0,0,0.03)] focus-within:border-black/[0.14] transition-colors"
        >
          <input
            ref={fileInputRef}
            type="file"
            accept=".txt,.md,.csv,.json,.log,text/plain,text/markdown,text/csv,application/json"
            className="hidden"
            data-testid="chat-attach-input"
            onChange={handleAttachmentChange}
          />
          <button
            type="button"
            className="w-7 h-7 rounded-full flex items-center justify-center text-[#9A9A98] hover:bg-black/[0.04]"
            data-testid="chat-attach-btn"
            aria-label="Attach"
            disabled={sending || !chatReady}
            onClick={() => fileInputRef.current?.click()}
          >
            <Plus className="w-4 h-4" strokeWidth={1.75} />
          </button>
          {attachment && (
            <span data-testid="chat-attachment-chip" className="max-w-28 truncate rounded-md bg-[#F1F0ED] px-2 py-1 text-[11px] text-[#4A4A48]" title={attachment.name}>
              {attachment.name}
            </span>
          )}
          <textarea
            ref={inputRef}
            data-testid="chat-text-input"
            rows={1}
            wrap="soft"
            value={inputValue}
            onChange={(e) => {
              setInputValue(e.target.value);
              resizeInput();
            }}
            onKeyDown={(e) => {
              // Enter sends the message; Shift+Enter remains available for
              // composing a multiline message.
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                e.currentTarget.form?.requestSubmit();
              }
            }}
            placeholder={sending ? "You can type again once Eve is done…" : "Ask Eve anything…"}
            className="flex-1 min-w-0 max-h-40 resize-none bg-transparent border-none text-[13.5px] leading-5 text-[#1F1F1F] placeholder:text-[#B5B5B3] focus:outline-none py-1 font-normal"
            disabled={sending || !chatReady}
          />
          {onMicClick && (
            <button
              type="button"
              data-testid="chat-voice-btn"
              onClick={onMicClick}
              disabled={sending}
              className="w-8 h-8 rounded-full flex items-center justify-center text-[#9A9A98] hover:bg-black/[0.04] transition-colors"
              aria-label="Talk to Eve"
              title="Talk to Eve"
            >
              <Phone className="w-4 h-4" strokeWidth={1.75} />
            </button>
          )}
          {sending && pauseLocked ? (
            <button
              type="button"
              data-testid="chat-busy-btn"
              disabled
              className="w-8 h-8 rounded-full bg-[#1F1F1F] text-white flex items-center justify-center opacity-60 cursor-not-allowed"
              aria-label="Eve is updating your profile"
              title="Eve is updating your profile"
            >
              <LoaderCircle className="w-3.5 h-3.5 animate-spin" strokeWidth={2.25} />
            </button>
          ) : sending ? (
            <button
              type="button"
              data-testid="chat-pause-btn"
              onClick={onPause}
              className="w-8 h-8 rounded-full bg-[#1F1F1F] text-white flex items-center justify-center hover:bg-black transition-colors"
              aria-label="Pause Eve"
              title="Pause Eve"
            >
              <Pause className="w-3.5 h-3.5" strokeWidth={2.25} fill="currentColor" />
            </button>
          ) : paused ? (
            <button
              type="button"
              data-testid="chat-resume-btn"
              onClick={onResume}
              className="w-8 h-8 rounded-full bg-[#1F1F1F] text-white flex items-center justify-center hover:bg-black transition-colors"
              aria-label="Continue Eve"
              title="Continue Eve"
            >
              <Play className="w-3.5 h-3.5" strokeWidth={2.25} fill="currentColor" />
            </button>
          ) : (
            <button
              type="submit"
              data-testid="chat-send-btn"
              disabled={(!inputValue.trim() && !attachment) || !chatReady}
              className="w-8 h-8 rounded-full bg-[#1F1F1F] text-white flex items-center justify-center disabled:opacity-40 hover:bg-black transition-colors"
              aria-label="Send"
            >
              <Send className="w-3.5 h-3.5" strokeWidth={2} />
            </button>
          )}
        </form>
      </div>
    </section>
  );
}
