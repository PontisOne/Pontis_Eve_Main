import React from "react";
import axios from "axios";
import { useNavigate, useSearchParams } from "react-router-dom";
import { motion, AnimatePresence } from "framer-motion";
import { toast } from "sonner";
import {
  FileText,
  Award,
  Check,
  Upload as UploadIcon,
  Plus,
  X,
  ArrowRight,
  ArrowLeft,
  Info,
} from "lucide-react";

import PhoneInput, { useCountryPhone } from "../components/onboarding/PhoneInput";
import VoiceIntake, { VOICE_MINIMUM_DURATION_MS } from "../components/onboarding/VoiceIntake";
import {
  loadOnboardingState,
  saveOnboardingState,
  resumableStep,
  isVoiceIntakeCompleteStatus,
} from "../lib/onboardingStorage";
import { mergeProfilesForDisplay, normalizeProfileForDisplay } from "../lib/profileNormalization";
import { API, buildResumeParseUrl } from "../lib/apiConfig";

const TYPEWRITER_LINES = [
  "Your resume is just the baseline.",
  "Now take a relaxed 3-5 minutes to tell Eve what you actually want next,",
  "and she'll build your Living Profile in the background,",
  "and match you with the right jobs and companies.",
];

const FALLBACK_SUMMARY = [
  {
    label: "Target roles",
    value: "Business Development, Growth Manager, AI Automation Specialist",
  },
  {
    label: "Compensation expectations",
    value: "₹15–30L in India · $120–160k CAD in Canada",
  },
  { label: "Locations", value: "Hyderabad and Canada — open to remote" },
  {
    label: "Standout strengths",
    value:
      "B2B SaaS sales, CRM strategy, revenue growth, ex-founder in AI automation",
  },
  { label: "Notable win", value: "Scaled ARR from $200k → $1M at ABC Growth" },
  {
    label: "Availability",
    value: "Actively looking · ready to start within 4 weeks",
  },
];

export const EVE_UNAVAILABLE_MESSAGE =
  "Eve is currently unavailable. Please come back after some time. Your resume is safe, and you can retry later.";
export const RESUME_UNREADABLE_MESSAGE =
  "We couldn't read any text in this resume. Please upload a text-based PDF or Word file, not a scanned image.";
export const RESUME_NETWORK_MESSAGE =
  "We couldn't reach Eve. Please check your internet connection and try again.";
export const RESUME_REUPLOAD_MESSAGE =
  "Please choose your resume file again to retry.";

// The backend stores RESUME_UNREADABLE_ERROR (app/resumes/service.py) as
// last_error when the file has no readable text.
function isUnreadableResumeError(lastError) {
  return String(lastError || "").toLowerCase().includes("read any text");
}

function isEveProviderFailure(error) {
  const status = error?.response?.status;
  const detail = String(error?.response?.data?.detail || error?.message || "").toLowerCase();
  return (
    [408, 429, 500, 502, 503, 504].includes(status) ||
    /(llm|token.?limit|max.?tokens|quota|rate.?limit|provider|sarvam|openai|groq|timeout|temporarily unavailable)/i.test(detail)
  );
}

function resumeFailureMessage(error) {
  if (!error?.response) return RESUME_NETWORK_MESSAGE;
  if (isEveProviderFailure(error)) return EVE_UNAVAILABLE_MESSAGE;
  return error?.response?.data?.detail || "Couldn't read that resume. Please try again.";
}

/* ---------- Layout primitives ---------- */

function ProgressDots({ step, total = 5 }) {
  return (
    <div className="flex items-center gap-1.5" data-testid="onboarding-progress-dots">
      {Array.from({ length: total }, (_, i) => i + 1).map((i) => (
        <motion.div
          key={i}
          layout
          className={`h-1 rounded-full transition-colors ${
            i === step
              ? "bg-[#1F1F1F] w-8"
              : i < step
              ? "bg-[#1F1F1F]/45 w-7"
              : "bg-black/[0.08] w-7"
          }`}
        />
      ))}
    </div>
  );
}

function PrimaryButton({ children, onClick, disabled, testId }) {
  return (
    <button
      onClick={onClick}
      disabled={disabled}
      data-testid={testId}
      className="w-full bg-[#1F1F1F] text-white text-[14px] font-medium rounded-full py-3.5 hover:bg-black transition-all disabled:bg-black/[0.08] disabled:text-[#B5B5B3] disabled:cursor-not-allowed flex items-center justify-center gap-2"
    >
      {children}
    </button>
  );
}

const stepMotion = {
  initial: { opacity: 0, y: 14 },
  animate: { opacity: 1, y: 0 },
  exit: { opacity: 0, y: -14 },
  transition: { duration: 0.42, ease: [0.4, 0, 0.2, 1] },
};

function Shell({ step, children, actions, hideActions = false, backButton }) {
  return (
    <div
      className="min-h-screen bg-[#FBFBF9] text-[#1F1F1F] flex flex-col"
      data-testid={`onboarding-step-${step}`}
    >
      <header className="w-full pt-8 pb-2 flex justify-center relative">
        {backButton && (
          <div className="absolute left-6 top-1/2 -translate-y-1/2">
            {backButton}
          </div>
        )}
        <ProgressDots step={step} />
      </header>

      <main className="flex-1 flex flex-col items-center justify-center px-6">
        <div className="w-full max-w-md">{children}</div>
      </main>

      {!hideActions && (
        <footer className="w-full pb-10 pt-6 flex justify-center px-6">
          <AnimatePresence mode="wait">
            <motion.div
              key={step}
              initial={{ opacity: 0, y: 8 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -8 }}
              transition={{ duration: 0.3, ease: "easeOut" }}
              className="w-full max-w-md"
            >
              {actions}
            </motion.div>
          </AnimatePresence>
        </footer>
      )}
    </div>
  );
}

/* ---------- Step 1: Phone with country dropdown ---------- */

function StepPhone({ phone, error }) {
  return (
    <div>
      <h1 className="text-[26px] font-medium tracking-tight leading-tight mb-8">
        What's your phone number?
      </h1>
      <PhoneInput
        country={phone.country}
        setCountry={phone.setCountry}
        digits={phone.digits}
        setDigits={phone.setDigits}
        formatted={phone.formatted}
      />
      <p className="text-[12.5px] text-[#9A9A98] mt-3 leading-relaxed">
        Where Eve sends your interview requests. (Kept completely private.)
      </p>
      {error && (
        <p className="mt-3 text-[12px] text-[#E11D48]" data-testid="onboarding-phone-error">{error}</p>
      )}
    </div>
  );
}

function StepJobSearchStatus({ value, onChange, onContinue, saving, error }) {
  const options = [
    ["happy_where_i_am", "Happy where I am"],
    ["actively_looking", "Actively looking"],
  ];
  return (
    <div data-testid="onboarding-job-search-status">
      <h1 className="text-[26px] font-medium tracking-tight leading-tight mb-8">
        Where are you at right now?
      </h1>
      <div className="space-y-3">
        {options.map(([option, label]) => (
          <button
            key={option}
            type="button"
            onClick={() => onChange(option)}
            data-testid={`job-search-status-${option}`}
            aria-pressed={value === option}
            className={`w-full text-left bg-white border rounded-xl px-4 py-4 transition-colors ${
              value === option
                ? "border-[#1F1F1F] bg-black/[0.03]"
                : "border-black/[0.06] hover:bg-black/[0.02]"
            }`}
          >
            <span className="text-[14px] font-medium text-[#1F1F1F]">{label}</span>
          </button>
        ))}
      </div>
      {error && <p className="mt-3 text-[12px] text-[#E11D48]" data-testid="job-search-status-error">{error}</p>}
      <div className="mt-8">
        <PrimaryButton disabled={!value || saving} onClick={onContinue} testId="onboarding-continue-job-search-status">
          {saving ? "Saving…" : "Continue"}
        </PrimaryButton>
      </div>
    </div>
  );
}

function StepWelcome({ name, onContinue }) {
  return (
    <div className="text-center" data-testid="onboarding-welcome">
      <h1 className="text-[28px] font-medium tracking-tight leading-tight mb-4">
        Hey {name}, I&apos;m Eve.
      </h1>
      <p className="text-[16.5px] leading-[1.5] text-[#1F1F1F] max-w-sm mx-auto">
        I watch the job market for you and only bring you roles worth your time.
      </p>
      <p className="text-[13.5px] text-[#9A9A98] mt-3 leading-relaxed max-w-xs mx-auto">
        First, a few quick details. It takes about a minute.
      </p>
      <div className="mt-8">
        <PrimaryButton onClick={onContinue} testId="onboarding-welcome-continue">
          Let&apos;s go
          <ArrowRight className="w-4 h-4" strokeWidth={2} />
        </PrimaryButton>
      </div>
    </div>
  );
}

/* ---------- Step 2: Uploads (red asterisk, multi certs) ---------- */

const RESUME_ACCEPT = ".pdf,.doc,.docx,application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document";

function ResumeRow({ file, onSelect, onClear }) {
  const inputRef = React.useRef(null);
  return (
    <div className="flex items-center justify-between bg-white border border-black/[0.06] rounded-xl px-4 py-3.5">
      <div className="flex items-center gap-3 min-w-0">
        <span className="w-9 h-9 rounded-lg bg-black/[0.03] flex items-center justify-center shrink-0">
          <FileText className="w-[18px] h-[18px] text-[#4A4A48]" strokeWidth={1.5} />
        </span>
        <div className="min-w-0">
          <div className="flex items-center gap-1">
            <span className="text-[13.5px] font-medium text-[#1F1F1F]">
              Resume / CV
            </span>
            <span
              className="text-[#E11D48] font-medium"
              aria-label="required"
              data-testid="resume-required-asterisk"
            >
              *
            </span>
          </div>
          {file ? (
            <p
              className="text-[12px] text-[#4A4A48] truncate mt-0.5 flex items-center gap-1 max-w-[240px]"
              data-testid="onboarding-resume-filename"
            >
              <Check className="w-3 h-3 text-[#2E7538]" strokeWidth={2.25} />
              {file.name}
            </p>
          ) : (
            <p className="text-[11.5px] text-[#9A9A98] mt-0.5">
              PDF, DOC, or DOCX · text-based files parse best
            </p>
          )}
        </div>
      </div>

      <input
        ref={inputRef}
        type="file"
        accept={RESUME_ACCEPT}
        className="hidden"
        onChange={(e) => e.target.files?.[0] && onSelect(e.target.files[0])}
        data-testid="onboarding-resume-input"
      />

      {file ? (
        <div className="flex items-center gap-1.5">
          <button
            onClick={() => inputRef.current?.click()}
            className="text-[12px] font-medium px-3 py-1.5 rounded-full bg-black/[0.04] hover:bg-black/[0.07] text-[#1F1F1F] transition-colors"
            data-testid="onboarding-resume-replace"
          >
            Replace
          </button>
          <button
            onClick={onClear}
            className="w-7 h-7 rounded-full hover:bg-black/[0.05] flex items-center justify-center text-[#9A9A98] hover:text-[#1F1F1F] transition-colors"
            aria-label="Remove resume"
            data-testid="onboarding-resume-clear"
          >
            <X className="w-3.5 h-3.5" strokeWidth={1.75} />
          </button>
        </div>
      ) : (
        <button
          onClick={() => inputRef.current?.click()}
          className="text-[12px] font-medium px-3.5 py-1.5 rounded-full bg-[#1F1F1F] text-white hover:bg-black transition-colors inline-flex items-center gap-1.5"
          data-testid="onboarding-resume-upload"
        >
          <UploadIcon className="w-3 h-3" strokeWidth={2} />
          Upload
        </button>
      )}
    </div>
  );
}

function CertificationsRow({ files, onAdd, onRemove }) {
  const inputRef = React.useRef(null);
  return (
    <div className="bg-white border border-black/[0.06] rounded-xl px-4 py-3.5 space-y-2.5">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3 min-w-0">
          <span className="w-9 h-9 rounded-lg bg-black/[0.03] flex items-center justify-center shrink-0">
            <Award className="w-[18px] h-[18px] text-[#4A4A48]" strokeWidth={1.5} />
          </span>
          <div>
            <div className="flex items-center gap-2">
              <span className="text-[13.5px] font-medium text-[#1F1F1F]">
                Certifications
              </span>
              <span className="text-[10.5px] uppercase tracking-wide text-[#9A9A98]">
                Optional
              </span>
            </div>
            <p className="text-[11.5px] text-[#9A9A98] mt-0.5">
              Add as many as you'd like
            </p>
          </div>
        </div>

        <input
          ref={inputRef}
          type="file"
          multiple
          accept=".pdf,.png,.jpg,.jpeg"
          className="hidden"
          onChange={(e) => {
            const list = Array.from(e.target.files || []);
            if (list.length) onAdd(list);
            e.target.value = "";
          }}
          data-testid="onboarding-certs-input"
        />

        <div className="flex items-center gap-1.5">
          <button
            onClick={() => inputRef.current?.click()}
            className="text-[12px] font-medium px-3 py-1.5 rounded-full bg-white border border-black/[0.1] hover:bg-black/[0.03] text-[#1F1F1F] transition-colors inline-flex items-center gap-1"
            data-testid="onboarding-certs-add"
          >
            <Plus className="w-3 h-3" strokeWidth={2.25} />
            Add
          </button>
          <button
            onClick={() => inputRef.current?.click()}
            className="text-[12px] font-medium px-3.5 py-1.5 rounded-full bg-[#1F1F1F] text-white hover:bg-black transition-colors inline-flex items-center gap-1.5"
            data-testid="onboarding-certs-upload"
          >
            <UploadIcon className="w-3 h-3" strokeWidth={2} />
            Upload
          </button>
        </div>
      </div>

      {files.length > 0 && (
        <ul className="space-y-1.5 pt-1" data-testid="onboarding-certs-list">
          {files.map((f, i) => (
            <li
              key={`${f.name}-${i}`}
              className="flex items-center justify-between bg-black/[0.02] rounded-lg px-3 py-1.5"
            >
              <span className="text-[12px] text-[#4A4A48] truncate flex items-center gap-1.5 min-w-0">
                <Check className="w-3 h-3 text-[#2E7538] shrink-0" strokeWidth={2.25} />
                <span className="truncate">{f.name}</span>
              </span>
              <button
                onClick={() => onRemove(i)}
                className="w-6 h-6 rounded-full hover:bg-black/[0.05] flex items-center justify-center text-[#9A9A98] hover:text-[#1F1F1F] transition-colors ml-2 shrink-0"
                aria-label={`Remove ${f.name}`}
              >
                <X className="w-3 h-3" strokeWidth={1.75} />
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/* ---------- Verification helpers ---------- */

export function normalizeEmail(raw) {
  return String(raw || "").trim().toLowerCase();
}

export function normalizePhone(raw) {
  return String(raw || "").replace(/\D/g, "");
}

export function getOnboardingDisplayName(state) {
  const candidates = [
    state?.profile?.display_name,
    state?.profile?.name,
    state?.profile?.given_name,
    state?.parsedProfile?.name,
    state?.parsedProfile?.given_name,
  ];
  const name = candidates.find((value) => typeof value === "string" && value.trim());
  return name ? name.trim().split(/\s+/)[0] : "there";
}

/**
 * Returns an array of error message strings (empty = both match / no data to compare).
 * loginEmail  — email from the OAuth provider profile
 * enteredPhone — digits the candidate typed (any format; we strip non-digits)
 * resumeProfile — the parsed profile object returned by the backend
 */
export function checkVerificationErrors(loginEmail, enteredPhone, resumeProfile) {
  const errors = [];
  const resumeEmail = normalizeEmail(resumeProfile?.email);
  const loginNorm = normalizeEmail(loginEmail);
  if (loginNorm && resumeEmail && loginNorm !== resumeEmail) {
    errors.push("email");
  }
  const resumePhone = normalizePhone(resumeProfile?.phone);
  const enteredNorm = normalizePhone(enteredPhone);
  // Only compare the last N digits of the longer number to handle country-code differences
  if (enteredNorm && resumePhone) {
    const len = Math.min(enteredNorm.length, resumePhone.length, 10);
    if (enteredNorm.slice(-len) !== resumePhone.slice(-len)) {
      errors.push("phone");
    }
  }
  return errors;
}

function VerificationErrors({ errors }) {
  if (!errors || errors.length === 0) return null;
  const emailMismatch = errors.includes("email");
  const phoneMismatch = errors.includes("phone");
  const duplicateResume = errors.includes("duplicate_resume");
  return (
    <div className="mt-4 space-y-2" data-testid="verification-errors">
      {duplicateResume && (
        <p
          className="text-[12.5px] text-[#E11D48] leading-relaxed"
          data-testid="verification-error-duplicate-resume"
        >
          Duplicate resume. Please upload a different resume.
        </p>
      )}
      {emailMismatch && (
        <p
          className="text-[12.5px] text-[#E11D48] leading-relaxed"
          data-testid="verification-error-email"
        >
          The login email and email mentioned in your resume do not match. Please correct your details.
        </p>
      )}
      {phoneMismatch && (
        <p
          className="text-[12.5px] text-[#E11D48] leading-relaxed"
          data-testid="verification-error-phone"
        >
          The mobile number you entered and the mobile number mentioned in your resume do not match. Please correct your details.
        </p>
      )}
    </div>
  );
}

function StepUpload({
  resumeFile,
  setResumeFile,
  certsFiles,
  setCertsFiles,
  verificationErrors,
  parsingError,
  setParsingError,
}) {
  const selectResume = (file) => {
    const extension = file.name.toLowerCase().slice(file.name.lastIndexOf("."));
    if (![".pdf", ".doc", ".docx"].includes(extension)) {
      setParsingError("Unsupported resume type. Please upload a PDF, DOC, or DOCX file.");
      return;
    }
    setParsingError(null);
    setResumeFile(file);
  };
  return (
    <div>
      <h1 className="text-[26px] font-medium tracking-tight leading-tight mb-2">
        Let's build your profile.
      </h1>
      <p className="text-[13.5px] text-[#9A9A98] mb-8 leading-relaxed">
        Drop in a resume so Eve can extract your experience. Add certifications
        if you'd like them showcased too.
      </p>

      <div
        className="mb-3 flex items-start gap-2.5 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3"
        role="note"
        data-testid="resume-contact-match-note"
      >
        <Info className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" strokeWidth={2} />
        <p className="text-[12.5px] leading-relaxed text-amber-900">
          <span className="font-medium">Use matching contact details.</span>{" "}
          Your resume must show the email you signed in with and the phone
          number you entered, or the upload will fail.
        </p>
      </div>

      <div className="space-y-3">
        <ResumeRow
          file={resumeFile}
          onSelect={selectResume}
          onClear={() => setResumeFile(null)}
        />
        <CertificationsRow
          files={certsFiles}
          onAdd={(list) => setCertsFiles((prev) => [...prev, ...list])}
          onRemove={(idx) =>
            setCertsFiles((prev) => prev.filter((_, i) => i !== idx))
          }
        />
      </div>
      <VerificationErrors errors={verificationErrors} />
      {parsingError && <p className="mt-3 text-[12px] text-[#E11D48]" data-testid="resume-file-error">{parsingError}</p>}
    </div>
  );
}

/* ---------- Step 3: Parsing buffer with typewriter ---------- */

function useTypewriter(fullText, speed = 28) {
  const [count, setCount] = React.useState(0);
  const [done, setDone] = React.useState(false);

  React.useEffect(() => {
    setCount(0);
    setDone(false);
    let i = 0;
    const id = setInterval(() => {
      i += 1;
      setCount(i);
      if (i >= fullText.length) {
        clearInterval(id);
        setDone(true);
      }
    }, speed);
    return () => clearInterval(id);
  }, [fullText, speed]);

  return { text: fullText.slice(0, count), done };
}

function StepParsing({ onComplete, parsingReady, parsingError }) {
  const fullText = TYPEWRITER_LINES.join("\n");
  const { text, done: typewriterDone } = useTypewriter(fullText, 28);

  React.useEffect(() => {
    if (typewriterDone && parsingReady) {
      const t = setTimeout(onComplete, 900);
      return () => clearTimeout(t);
    }
  }, [typewriterDone, parsingReady, onComplete]);

  const showingLines = text.split("\n");

  return (
    <div className="flex flex-col items-center gap-8 text-center">
      <div className="relative w-11 h-11">
        <div className="absolute inset-0 rounded-full border-2 border-black/[0.06]" />
        <div className="absolute inset-0 rounded-full border-2 border-t-[#1F1F1F] border-r-transparent border-b-transparent border-l-transparent animate-spin" />
      </div>

      <div
        className="space-y-2"
        data-testid="onboarding-parsing-typewriter"
      >
        {TYPEWRITER_LINES.map((line, idx) => {
          const rendered = showingLines[idx] || "";
          const isCurrent =
            idx === showingLines.length - 1 && !typewriterDone;
          return (
            <p
              key={idx}
              className="text-[16.5px] leading-[1.5] text-[#1F1F1F] font-normal tracking-tight max-w-lg mx-auto min-h-[1.6em]"
            >
              {rendered}
              {isCurrent && (
                <span
                  className="inline-block w-[2px] h-[1em] bg-[#1F1F1F] ml-[1px] align-middle animate-pulse"
                  aria-hidden
                />
              )}
            </p>
          );
        })}
      </div>

      {parsingError && (
        <p
          className="text-[12px] text-[#E11D48] max-w-xs"
          data-testid="parsing-error"
        >
          {parsingError}
        </p>
      )}
    </div>
  );
}

function StepBuildProfile({ onTalkToEve, processingStatus, processingError, onRetry }) {
  const processing = processingStatus !== "completed";
  return (
    <div className="flex min-h-[560px] flex-col justify-between" data-testid="onboarding-build-profile">
      <div>
        <h1 className="text-[28px] font-semibold tracking-tight leading-tight mb-4">
          Let&apos;s build your profile
        </h1>
        <p className="text-[17px] leading-[1.45] text-[#5F5F5F]">
          This is what hiring managers see before they ask to meet you.
        </p>
        <p className="text-[17px] leading-[1.45] text-[#5F5F5F] mt-5">
          I already have some of it from your CV. A few questions will fill the gaps. You can talk to me on a quick call or type your answers.
        </p>
      </div>
      <div className="space-y-3 pt-10">
        {processingError && <p className="text-[12px] text-[#E11D48]" data-testid="resume-processing-error">{processingError}</p>}
        {processingError && <button type="button" onClick={onRetry} className="text-[13px] underline" data-testid="resume-processing-retry">Retry</button>}
        <PrimaryButton disabled={processing} onClick={onTalkToEve} testId="onboarding-talk-to-eve">
          Talk to Eve
        </PrimaryButton>
      </div>
    </div>
  );
}

function StepVoicePause({ percent, onContinueChat, onResumeCall, canResumeCall }) {
  const safePercent = Math.max(0, Math.min(100, Number(percent) || 0));
  return (
    <div className="flex min-h-[640px] flex-col justify-between" data-testid="onboarding-voice-pause">
      <div>
        <h1 className="text-[28px] font-semibold tracking-tight leading-tight mb-4">
          Want to pick this up later?
        </h1>
        <p className="text-[17px] leading-[1.45] text-[#5F5F5F]">
          Your profile is at {safePercent}%. I&apos;ll continue in your chat whenever you&apos;re ready.
        </p>
        <div className="mt-8 h-3 w-full overflow-hidden rounded-full bg-[#E4E1D9]" aria-label={`Profile strength ${safePercent}%`}>
          <div className="h-full rounded-full bg-[#E47755] transition-[width] duration-500" style={{ width: `${safePercent}%` }} />
        </div>
      </div>
      <div className="space-y-3 pt-10">
        <PrimaryButton onClick={onContinueChat} testId="onboarding-continue-in-chat">
          Continue in chat
        </PrimaryButton>
        {canResumeCall && <button
          type="button"
          onClick={onResumeCall}
          data-testid="onboarding-resume-call"
          className="w-full rounded-full border border-[#D9D5CB] bg-transparent py-3.5 text-[14px] font-medium text-[#1F1F1F] transition-colors hover:bg-black/[0.03]"
        >
          Resume call
        </button>}
      </div>
    </div>
  );
}

/* ---------- Step 4: Voice intake — handled by VoiceIntake component ---------- */

/* ---------- Step 5: Bridge ---------- */

function nonEmptyText(value) {
  return typeof value === "string" ? value.replace(/\s+/g, " ").trim() : "";
}

function voiceIntakeTurns(profile) {
  const intake = profile?.voice_intake_resume || profile?.raw_data?.voice_intake;
  return Array.isArray(intake?.completed_turns) ? intake.completed_turns : [];
}

// The recap must be grounded in what the candidate said, rather than in a
// generated profile narrative. These are the intake prompts that ask about
// current work; their answers are stored with the completed Voice Intake.
function currentWorkSummary(profile) {
  const turn = voiceIntakeTurns(profile).find(({ question, answer }) => {
    const prompt = nonEmptyText(question).toLowerCase();
    const response = nonEmptyText(answer);
    if (!response) return false;
    // Career preferences belong under Looking for / Additional information,
    // never under Current role, even when the intake question mentions a
    // project or current work.
    if (/\b(?:anything\s+(?:better|else)|interested\s+in\s+working|looking\s+for|prefer(?:ably)?|new\s+(?:topics?|environment|kind)|different\s+categor(?:y|ies))\b/i.test(response)) {
      return false;
    }
    return /responsibilit|current (?:work|role|job)|what do you do/.test(prompt);
  });
  const answer = nonEmptyText(turn?.answer);
  if (!answer) return "";

  // Keep the candidate's wording, only shortening an unusually long answer
  // at a sentence boundary. This cannot add responsibilities or technologies.
  if (answer.length <= 280) return answer;
  const shortened = answer.slice(0, 280);
  const lastSentence = Math.max(shortened.lastIndexOf(". "), shortened.lastIndexOf("! "), shortened.lastIndexOf("? "));
  return `${(lastSentence > 80 ? shortened.slice(0, lastSentence + 1) : shortened).trim()}…`;
}

function listValue(value) {
  return Array.isArray(value)
    ? value.map(nonEmptyText).filter(Boolean).join(", ")
    : nonEmptyText(value);
}

function uniqueList(value) {
  const values = Array.isArray(value) ? value : [value];
  const seen = new Set();
  return values
    .map((item) => nonEmptyText(typeof item === "object" ? item?.name : item))
    .filter((item) => {
      const key = item.toLowerCase();
      if (!item || seen.has(key)) return false;
      seen.add(key);
      return true;
    });
}

function voiceSummarySource(profile) {
  const source = profile?.voice_intake_summary_source || profile?.raw_data?.voice_intake_summary;
  return source && typeof source === "object" ? source : {};
}

function summarySkills(value) {
  return uniqueList(value)
    // The intake parser can occasionally return a whole responsibility clause
    // as one "skill". Do not split it: the individual terms are ambiguous and
    // must stay with the current-work answer instead.
    .filter((skill) => !/[,.!?;]|\b(?:i|we)\s+(?:build|develop|maintain|work|handle|lead)\b/i.test(skill))
    .filter((skill) => !/\b(?:data integration|debugging|testing|clean code|rest api development)\b/i.test(skill));
}

function dynamicProfessionalSummary({ overview, roleAndCompany, responsibilities, lookingFor }) {
  // A role/company line is useful context, but is not itself a professional
  // summary. Keep this section grounded in a real intake overview, work detail,
  // or stated target role.
  const normalizedOverview = overview.toLowerCase().replace(/[^a-z0-9]/g, "");
  const normalizedRole = roleAndCompany.toLowerCase().replace(/[^a-z0-9]/g, "");
  if (overview && normalizedOverview !== normalizedRole) return overview;
  const supportingFacts = [responsibilities, lookingFor && `Looking for ${lookingFor}.`]
    .map(nonEmptyText)
    .filter(Boolean);
  return supportingFacts.length
    ? [roleAndCompany, ...supportingFacts].filter(Boolean).join(" ")
    : "";
}

export function buildSummary(profile = {}) {
  // This source is deliberately local to the post-intake recap. The normal
  // profile display merge continues to preserve its established behavior.
  const voice = voiceSummarySource(profile);
  const hasVoiceSource = Object.keys(voice).length > 0;
  const current = Array.isArray(profile.experience) ? profile.experience[0] : {};
  // Voice extraction is an optional, candidate-provided supplement. It can be
  // sparse when Groq fails, so never let an empty extracted field mask the
  // canonical profile/work-history value returned by the API.
  const firstNonEmpty = (...values) => values.map(nonEmptyText).find(Boolean) || "";
  const role = firstNonEmpty(
    voice.current_role,
    voice.headline,
    profile.current_role,
    profile.headline,
    current?.title,
  );
  const company = firstNonEmpty(
    voice.current_company,
    profile.current_company,
    current?.company,
  );
  const roleAndCompany = [role, company].filter(Boolean).join(" at ");
  const experienceYearsValue = voice.experience_years ?? profile.experience_years ?? profile.total_experience_years;
  const experienceYears = experienceYearsValue === null || experienceYearsValue === undefined || experienceYearsValue === ""
    ? ""
    : nonEmptyText(String(experienceYearsValue));
  const responsibilities = firstNonEmpty(
    hasVoiceSource ? currentWorkSummary(voice).trim() : "",
    currentWorkSummary(profile),
  );
  const lookingFor = listValue(
    voice.preferred_roles?.length ? voice.preferred_roles : voice.raw_data?.preferred_roles?.length
      ? voice.raw_data.preferred_roles
      : (profile.preferred_roles || profile.raw_data?.preferred_roles),
  );
  const skills = summarySkills(
    (voice.keySkills?.length || voice.skills?.length)
      ? (voice.keySkills || voice.skills)
      : (profile.keySkills || profile.skills),
  );
  const certifications = uniqueList(
    voice.certifications?.length ? voice.certifications : voice.raw_data?.certifications?.length
      ? voice.raw_data.certifications
      : (profile.certifications || profile.raw_data?.certifications),
  ).join(", ");
  const preferredLocations = uniqueList(voice.preferred_locations?.length ? voice.preferred_locations : profile.preferred_locations || profile.raw_data?.preferred_locations);
  const salary = firstNonEmpty(voice.expected_salary, voice.salary_expectation, profile.salary_expectation, profile.expected_salary);
  const employmentTypes = uniqueList(voice.employment_types?.length ? voice.employment_types : profile.employment_types || profile.raw_data?.employment_types);
  const workArrangement = firstNonEmpty(voice.remote_preference, profile.remote_preference, profile.raw_data?.remote_preference);
  const availability = firstNonEmpty(voice.availability, voice.notice_period, profile.availability, profile.notice_period);
  const relocation = voice.willing_to_relocate ?? profile.willing_to_relocate;
  const careerGoals = firstNonEmpty(voice.role_preference_bio, voice.career_goals, profile.career_goals);
  const education = Array.isArray(voice.education) && voice.education.length ? voice.education : profile.education;
  const projects = Array.isArray(voice.projects) && voice.projects.length ? voice.projects : profile.projects;
  const previousExperience = (Array.isArray(voice.work_experience) && voice.work_experience.length ? voice.work_experience : profile.experience || [])
    .filter((item) => nonEmptyText(item?.title || item?.role).toLowerCase() !== nonEmptyText(role).toLowerCase())
    .map((item) => [nonEmptyText(item?.title || item?.role), nonEmptyText(item?.company)].filter(Boolean).join(" at "))
    .filter((item, index, items) => item && items.findIndex((candidate) => candidate.toLowerCase() === item.toLowerCase()) === index);
  const additionalInformation = firstNonEmpty(
    voice.additional_information,
    voice.raw_data?.additional_information,
    profile.additional_information,
    profile.raw_data?.additional_information,
  );
  const items = [];

  const overview = firstNonEmpty(voice.summary, voice.bio, profile.summary, profile.bio);
  const professionalSummary = dynamicProfessionalSummary({ overview, roleAndCompany, responsibilities, lookingFor });
  if (professionalSummary) items.push({ label: "Summary", value: professionalSummary });

  if (roleAndCompany) {
    items.push({
      label: "Current role",
      value: [roleAndCompany, experienceYears && `${experienceYears} years of experience`].filter(Boolean).join(" · "),
    });
  }

  if (lookingFor) items.push({ label: "Looking for", value: lookingFor });
  if (skills.length) items.push({ label: "Skills", value: skills.join(", ") });
  if (certifications) items.push({ label: "Certifications", value: certifications });
  if (previousExperience.length) items.push({ label: "Previous experience", value: previousExperience.join(", ") });
  if (preferredLocations.length) items.push({ label: "Preferred locations", value: preferredLocations.join(", ") });
  if (salary) items.push({ label: "Salary expectations", value: salary });
  const preferences = [employmentTypes.length && `Employment: ${employmentTypes.join(", ")}`, workArrangement && `Work arrangement: ${workArrangement}`, availability && `Availability: ${availability}`].filter(Boolean).join(" · ");
  if (preferences) items.push({ label: "Job preferences", value: preferences });
  if (typeof relocation === "boolean") items.push({ label: "Relocation preference", value: relocation ? "Open to relocation" : "Not open to relocation" });
  if (careerGoals && careerGoals.toLowerCase() !== lookingFor.toLowerCase()) items.push({ label: "Career goals", value: careerGoals });
  const educationText = (Array.isArray(education) ? education : []).map((item) => [nonEmptyText(item?.degree), nonEmptyText(item?.institution)].filter(Boolean).join(" at ")).filter(Boolean).join(", ");
  const projectText = (Array.isArray(projects) ? projects : []).map((item) => nonEmptyText(item?.title || item?.name)).filter(Boolean).join(", ");
  if (educationText || projectText) items.push({ label: "Education & projects", value: [educationText && `Education: ${educationText}`, projectText && `Projects: ${projectText}`].filter(Boolean).join(" · ") });
  if (additionalInformation) items.push({ label: "Additional information", value: additionalInformation });
  return items;
}

function StepBridge({ profile, voiceIntakeCompleted }) {
  const items = buildSummary(profile);
  React.useEffect(() => {
    try {
      const timing = JSON.parse(sessionStorage.getItem("eve_voice_intake_timing") || "null");
      if (!timing?.call_end_at_ms) return;
      const summaryAtMs = performance.now();
      console.info("[voice-intake-timing]", {
        event: "summary_displayed",
        request_id: timing.request_id || null,
        vapi_call_id: timing.vapi_call_id || null,
        transcript_revision: timing.transcript_revision || null,
        call_end_to_response_ms: timing.response_at_ms ? Math.round(timing.response_at_ms - timing.call_end_at_ms) : null,
        call_end_to_summary_ms: Math.round(summaryAtMs - timing.call_end_at_ms),
        outcome: timing.outcome || "no_backend_response",
      });
      sessionStorage.removeItem("eve_voice_intake_timing");
    } catch (_) {
      // Timing is diagnostic only; storage restrictions must not affect onboarding.
    }
  }, []);
  return (
    <div>
      <h1 className="text-[26px] font-medium tracking-tight leading-tight mb-2">
        Here's what Eve understood.
      </h1>
      <p className="text-[13.5px] text-[#9A9A98] mb-4 leading-relaxed">
        A quick recap before you head into your dashboard. You can edit any of
        this later.
      </p>

      {voiceIntakeCompleted ? (
        <div
          className="flex items-center gap-2 bg-[#E7F2E4] rounded-xl px-4 py-3 mb-6"
          data-testid="voice-intake-complete-banner"
        >
          <span className="w-2 h-2 rounded-full bg-[#2E7538] shrink-0" />
          <p className="text-[12.5px] text-[#2E7538] font-medium">
            Voice intake complete — your profile has been updated.
          </p>
        </div>
      ) : (
        <div
          className="flex items-center gap-2 bg-[#FFF7E6] rounded-xl px-4 py-3 mb-6"
          data-testid="voice-intake-partial-banner"
        >
          <span className="w-2 h-2 rounded-full bg-[#B7791F] shrink-0" />
          <p className="text-[12.5px] text-[#8A5A12] font-medium">
            You can continue your voice intake later from the dashboard.
          </p>
        </div>
      )}

      <ul className="space-y-5" data-testid="onboarding-summary-list">
        {items.map((item) => (
          <li key={item.label} className="flex items-start gap-3">
            <span className="mt-[9px] w-1 h-1 rounded-full bg-[#1F1F1F] shrink-0" />
            <div className="min-w-0">
              <p className="text-[11px] uppercase tracking-wide text-[#9A9A98] font-normal">
                {item.label}
              </p>
              {item.value && (
                <p className="text-[13.5px] text-[#1F1F1F] mt-0.5 leading-relaxed font-normal">
                  {item.value}
                </p>
              )}
              {item.detail && (
                <p className="text-[13.5px] text-[#1F1F1F] mt-0.5 leading-relaxed font-normal">
                  {item.detail}
                </p>
              )}
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}

/* ---------- Main container ---------- */

export default function Onboarding() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();  

  // Accept backend redirect profile data when present.
  // Process the OAuth param synchronously so storage is ready before any effect runs.
  const profileParam = searchParams.get("profile");
  const candidateIdParam = searchParams.get("candidate_id");
  const candidateTokenParam = searchParams.get("candidate_token");
  const resumeVoiceParam = searchParams.get("resume_voice");
  const isOAuthCallback = !!profileParam;

  // useMemo runs synchronously during render — save to storage before effects fire.
  const persisted = React.useMemo(() => {
    const source = searchParams.get("source");
    const jobId = searchParams.get("job_id");
    if ((source === "linkedin" || source === "recruiter_link") && jobId) {
      const current = loadOnboardingState();
      const next = {
        ...current,
        applicationContext: current.applicationContext || { source, job_id: jobId },
      };
      saveOnboardingState(next);
      return next;
    }
    if (profileParam) {
      try {
        const profile = JSON.parse(decodeURIComponent(profileParam));
        const current = loadOnboardingState();
        const next = {
          ...current,
          authenticated: true,
          profile,
          candidateId: candidateIdParam || current.candidateId || null,
          candidateToken: candidateTokenParam || current.candidateToken || null,
        };
        saveOnboardingState(next);
        return next;
      } catch (_) {}
    }
    return loadOnboardingState();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const [step, setStep] = React.useState(() => {
    const base = resumableStep(persisted);
    // If coming from dashboard "Chat with Eve" with incomplete voice intake, jump to step 4
    if (resumeVoiceParam && persisted.parsedProfile && !persisted.voiceIntakeCompleted) return 4;
    return base;
  });

  // Persist the exact visible onboarding step so a refresh resumes the same
  // point instead of inferring a later step from partial backend state.
  React.useEffect(() => {
    saveOnboardingState({ ...loadOnboardingState(), step });
  }, [step]);
  const [showWelcome, setShowWelcome] = React.useState(
    () => persisted.isFirstTime === true && persisted.welcomeSeen !== true
  );
  const [showJobSearchStatus, setShowJobSearchStatus] = React.useState(
    () => !persisted.applicationContext && Boolean(persisted.jobSearchStatusPending) && !persisted.jobSearchStatus
  );
  const [jobSearchStatus, setJobSearchStatus] = React.useState(
    persisted.jobSearchStatus || persisted.parsedProfile?.job_search_status || null
  );
  const [jobSearchStatusSaving, setJobSearchStatusSaving] = React.useState(false);
  const [jobSearchStatusError, setJobSearchStatusError] = React.useState(null);
  const [phoneSaving, setPhoneSaving] = React.useState(false);
  const [phoneSaveError, setPhoneSaveError] = React.useState(null);

  // Guard: must have gone through authentication.
  React.useEffect(() => {
    const state = loadOnboardingState();
    if (!state.authenticated) {
      navigate("/", { replace: true });
      return;
    }
    // Clean the URL after saving the param
    if (isOAuthCallback || resumeVoiceParam) {
      navigate("/onboarding", { replace: true });
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Welcome-back toast when the user actually returns mid-flow.
  React.useEffect(() => {
    const initialStep = resumableStep(persisted);
    const hasProgress =
      !!persisted.phoneDigits ||
      !!persisted.parsedProfile ||
      !!persisted.resumeMeta;
    if (initialStep >= 2 && hasProgress) {
      const t = setTimeout(() => {
        toast.custom(
          () => (
            <div
              data-testid="welcome-back-toast"
              className="flex items-center gap-2.5 bg-white border border-[#2DD4BF]/45 rounded-full pl-3 pr-4 py-2 shadow-[0_6px_24px_rgba(20,184,166,0.18)]"
            >
              <span className="w-1.5 h-1.5 rounded-full bg-[#2DD4BF] shrink-0" />
              <span className="text-[12.5px] text-[#1F1F1F] font-normal">
                Welcome back — picking up on Step {initialStep}
              </span>
            </div>
          ),
          { duration: 4500 }
        );
      }, 450);
      return () => clearTimeout(t);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const phone = useCountryPhone({
    initialCountry: persisted.countryCode || "US",
    initialDigits: persisted.phoneDigits || "",
  });

  const [resumeFile, setResumeFile] = React.useState(null); // real File, can't persist
  const [certsFiles, setCertsFiles] = React.useState([]);
  const [parsedProfile, setParsedProfile] = React.useState(persisted.parsedProfile);
  const [candidateId, setCandidateId] = React.useState(persisted.candidateId ?? null);
  const [parsingReady, setParsingReady] = React.useState(!!persisted.parsedProfile);
  const [parsingError, setParsingError] = React.useState(null);
  const [resumeProcessingStatus, setResumeProcessingStatus] = React.useState(persisted.resumeProcessingStatus || (persisted.parsedProfile ? "completed" : null));
  const [verificationErrors, setVerificationErrors] = React.useState([]);

  React.useEffect(() => {
    if (!candidateId) return undefined;
    let cancelled = false;
    const state = loadOnboardingState();
    axios.get(`${API}/candidate/${candidateId}/profile`, {
      headers: state.candidateToken ? { Authorization: `Bearer ${state.candidateToken}` } : {},
      __eveSilentError: true,
    }).then(({ data }) => {
      if (cancelled || !data) return;
      setParsedProfile((previous) => {
        const next = { ...(previous || {}), ...data };
        if (data.display_name !== undefined) {
          next.display_name = data.display_name;
          next.name = data.display_name;
        }
        saveOnboardingState({ ...loadOnboardingState(), parsedProfile: next });
        return next;
      });
    }).catch(() => {});
    return () => { cancelled = true; };
  }, [candidateId]);

  const [transcription, setTranscription] = React.useState(!!persisted.transcription);
  const [muted, setMuted] = React.useState(!!persisted.muted);
  const [voiceElapsedMs, setVoiceElapsedMs] = React.useState(
    persisted.voiceElapsedMs || 0
  );
  const [voiceIntakeCompleted, setVoiceIntakeCompleted] = React.useState(
    !!persisted.voiceIntakeCompleted
  );
  const [showVoicePause, setShowVoicePause] = React.useState(
    !!persisted.voicePausePending && !persisted.voiceIntakeCompleted
  );
  const [voiceResumeAllowed, setVoiceResumeAllowed] = React.useState(
    !!persisted.voicePausePending &&
      !!persisted.voiceResumeAllowed &&
      !persisted.voiceIntakeCompleted
  );
  const [profileStrengthPercent, setProfileStrengthPercent] = React.useState(
    persisted.parsedProfile?.profile_strength_percent ?? persisted.parsedProfile?.strengthPercent ?? 0
  );

  // Track how long the candidate stays on the voice intake screen (Step 4).
  const voiceStartRef = React.useRef(null);
  React.useEffect(() => {
    if (step === 4) {
      voiceStartRef.current = Date.now();
    } else {
      voiceStartRef.current = null;
    }
  }, [step]);

  const finishVoiceIntake = React.useCallback((intakeResult) => {
    const startedAt = voiceStartRef.current;
    const elapsed = startedAt ? Date.now() - startedAt : 0;
    if (elapsed < VOICE_MINIMUM_DURATION_MS) {
      toast.info("Please continue the voice intake for at least one minute.");
      return;
    }
    if (startedAt) {
      setVoiceElapsedMs(elapsed);
    }
    const completed = isVoiceIntakeCompleteStatus(intakeResult?.status);
    setVoiceIntakeCompleted(completed);
    setVoiceResumeAllowed(false);
    const mergedProfile = mergeProfilesForDisplay(
      parsedProfile || {},
      intakeResult?.profile || intakeResult?.profile_updates || {}
    );
    // Retain the authoritative intake response only for the immediate summary
    // handoff. It prevents a resume-first display merge from showing stale
    // current-role data in this one recap.
    mergedProfile.voice_intake_summary_source =
      intakeResult?.profile?.voice_intake_summary_source ||
      intakeResult?.profile_updates?.voice_intake_summary_source ||
      intakeResult?.profile ||
      intakeResult?.profile_updates ||
      {};
    setParsedProfile(mergedProfile);

    const s = loadOnboardingState();
    saveOnboardingState({
      ...s,
      parsedProfile: mergedProfile,
      voiceIntakeCompleted: completed,
    });

    setStep(5);
  }, [parsedProfile]);

  const pauseVoiceIntake = React.useCallback(async (pauseResult) => {
    const state = loadOnboardingState();
    const canResumeCall = pauseResult?.candidateInitiated === true;
    setVoiceResumeAllowed(canResumeCall);
    setShowVoicePause(true);
    saveOnboardingState({ ...state, voicePausePending: true, voiceResumeAllowed: canResumeCall, voiceIntakeCompleted: false });
    try {
      const response = await axios.get(`${API}/candidate/${candidateId}/profile/strength`, {
        headers: state.candidateToken ? { Authorization: `Bearer ${state.candidateToken}` } : {},
      });
      setProfileStrengthPercent(response.data?.percent ?? response.data?.profile_strength_percent ?? 0);
    } catch {
      const fallback = parsedProfile?.profile_strength_percent ?? parsedProfile?.strengthPercent ?? 0;
      setProfileStrengthPercent(fallback);
    }
  }, [candidateId, parsedProfile]);

  // Persist state whenever the shape changes
  React.useEffect(() => {
    const current = loadOnboardingState();
    saveOnboardingState({
      // Preserve auth fields — never let the persist effect wipe them
      authenticated: current.authenticated,
      profile: current.profile,
      newlyOnboarded: current.newlyOnboarded,
      activeTab: current.activeTab,
      isFirstTime: current.isFirstTime,
      welcomeSeen: current.welcomeSeen,
      jobSearchStatus,
      jobSearchStatusPending: showJobSearchStatus,
      voicePausePending: showVoicePause,
      voiceResumeAllowed,
      voiceIntakeProgress: current.voiceIntakeProgress,
      isOpenToMatches: current.isOpenToMatches,
      step,
      countryCode: phone.country.code,
      phoneDigits: phone.digits,
      resumeMeta: resumeFile
        ? { name: resumeFile.name, size: resumeFile.size }
        : persisted.resumeMeta,
      certsMeta: certsFiles.length
        ? certsFiles.map((f) => ({ name: f.name, size: f.size }))
        : persisted.certsMeta,
      parsedProfile,
      candidateId,
      candidateToken: current.candidateToken ?? null,
      googleRegistrationToken: current.googleRegistrationToken ?? null,
      applicationContext: current.applicationContext ?? null,
      transcription,
      muted,
      voiceElapsedMs,
      voiceIntakeCompleted,
    });
  }, [
    step,
    phone.country.code,
    phone.digits,
    resumeFile,
    certsFiles,
    parsedProfile,
    candidateId,
    transcription,
    muted,
    voiceElapsedMs,
    voiceIntakeCompleted,
    jobSearchStatus,
    showJobSearchStatus,
    showVoicePause,
    voiceResumeAllowed,
    persisted.resumeMeta,
    persisted.certsMeta,
  ]);

  const firstName = (parsedProfile?.display_name || parsedProfile?.name || "there")
    .split(" ")[0];

  const kickOffParsing = React.useCallback(async () => {
    if (!resumeFile) return;
    setParsingReady(false);
    setParsingError(null);
    try {
      const fd = new FormData();
      fd.append("file", resumeFile);
      const applicationContext = loadOnboardingState().applicationContext;
      if (applicationContext?.source && applicationContext?.job_id) {
        fd.append("application_context", JSON.stringify(applicationContext));
      }
      // If we already have a candidateId (e.g. test candidate re-onboarding),
      // pass it so the backend updates the existing record instead of creating a duplicate.
      const existingId = candidateId || loadOnboardingState().candidateId;
      const url = buildResumeParseUrl(existingId);
      const existingToken = loadOnboardingState().candidateToken;
      const googleRegistrationToken = loadOnboardingState().googleRegistrationToken;
      const res = await axios.post(url, fd, {
        headers: {
          "Content-Type": "multipart/form-data",
          ...(existingId && existingToken ? { Authorization: `Bearer ${existingToken}` } : {}),
          ...(!existingId && googleRegistrationToken
            ? { "X-Google-Registration": googleRegistrationToken }
            : {}),
        },
      });
      const { candidate_id, candidate_token, parsing_status } = res.data;
      if (parsing_status) {
        if (candidate_id) setCandidateId(candidate_id);
        setResumeProcessingStatus(parsing_status);
        saveOnboardingState({ ...loadOnboardingState(), candidateId: candidate_id, candidateToken: candidate_token || loadOnboardingState().candidateToken, resumeProcessingStatus: parsing_status, step: 3 });
        setParsingReady(false);
        return true;
      }
      // Keep the persisted ID with the parsed profile as well as React/storage
      // state. VoiceIntake uses this as a safe handoff while the new-candidate
      // state update is settling.
      // Immediately persist the new candidate_id to storage before any state update
      // so Dashboard always reads the correct ID even if it mounts before the effect runs
      if (candidate_id) {
        const current = loadOnboardingState();
        saveOnboardingState({ ...current, candidateId: candidate_id, candidateToken: candidate_token || current.candidateToken || null, googleRegistrationToken: null });
      }
      if (candidate_id) {
        setCandidateId(candidate_id);
        if (candidate_token) {
          const current = loadOnboardingState();
          saveOnboardingState({ ...current, candidateId: candidate_id, candidateToken: candidate_token, googleRegistrationToken: null });
        }
        // Upload any pending certs now that we have a candidate_id
        if (certsFiles.length > 0) {
          const uploadToken = candidate_token || loadOnboardingState().candidateToken;
          await Promise.all(certsFiles.map((certFile) => {
            const fd2 = new FormData();
            fd2.append("file", certFile);
            return axios.post(`${API}/candidate/${candidate_id}/certificates/upload`, fd2, {
              headers: uploadToken ? { Authorization: `Bearer ${uploadToken}` } : {},
            });
          }));
        }
      }
      const legacyProfile = { ...res.data, candidate_id };
      delete legacyProfile.candidate_token;
      delete legacyProfile.candidate_id;
      const vErrors = checkVerificationErrors(loadOnboardingState().profile?.email, phone.formatted, legacyProfile);
      setVerificationErrors(vErrors);
      if (vErrors.length > 0) {
        setParsingReady(false);
        return false;
      }
      setParsedProfile({ ...legacyProfile, candidate_id });
      setParsingReady(true);
      setResumeProcessingStatus("completed");
      saveOnboardingState({ ...loadOnboardingState(), candidateId: candidate_id, candidateToken: candidate_token || loadOnboardingState().candidateToken, resumeProcessingStatus: "completed", step: 3 });
      setParsingReady(false);
    } catch (err) {
      console.error("resume parse failed");
      if (err?.response?.status === 409) {
        setVerificationErrors(["duplicate_resume"]);
        setParsingReady(false);
        return false;
      }
      setParsingError(resumeFailureMessage(err));
      setParsingReady(false);
      return false;
    }
  }, [resumeFile, certsFiles, candidateId, phone.formatted]);

  React.useEffect(() => {
    if (step !== 3 || !candidateId || resumeProcessingStatus === "completed") return undefined;
    let stopped = false;
    let timer = null;
    const startedAt = Date.now();
    // Each check waits for the previous one to finish, so a slow server
    // never gets a pile of overlapping requests; after a minute it checks
    // less often.
    const scheduleNext = () => {
      if (stopped) return;
      const delay = Date.now() - startedAt > 60000 ? 4000 : 2000;
      timer = window.setTimeout(async () => {
        await poll();
        scheduleNext();
      }, delay);
    };
    const poll = async () => {
      try {
        const token = loadOnboardingState().candidateToken;
        const response = await axios.get(`${API}/candidate/${candidateId}/profile`, { headers: token ? { Authorization: `Bearer ${token}` } : {} });
        if (stopped) return;
        const status = response.data?.parsing_status;
        setResumeProcessingStatus(status);
        if (status === "completed") {
          const profileResponse = await axios.get(`${API}/candidate/${candidateId}/profile`, { headers: token ? { Authorization: `Bearer ${token}` } : {} });
          const profile = { ...profileResponse.data, candidate_id: candidateId };
          setParsedProfile(profile);
          setParsingReady(true);
          saveOnboardingState({ ...loadOnboardingState(), parsedProfile: profile, resumeProcessingStatus: status, step: 3 });
        } else if (status === "failed") {
          const lastError = response.data?.last_error || "We couldn't process that resume. Please retry.";
          const lowerError = lastError.toLowerCase();
          const identityError = lowerError.includes("email") && lowerError.includes("login")
            ? "email"
            : lowerError.includes("mobile number") || lowerError.includes("phone")
              ? "phone"
              : null;
          if (identityError) {
            setVerificationErrors([identityError]);
            setParsingError(null);
            setStep(2);
          } else if (isUnreadableResumeError(lastError)) {
            setParsingError(RESUME_UNREADABLE_MESSAGE);
          } else {
            setParsingError(EVE_UNAVAILABLE_MESSAGE);
          }
        }
        const statusError = String(response.data?.last_error || "").toLowerCase();
        const resumeStep = status === "failed"
          && ((statusError.includes("email") && statusError.includes("login"))
            || statusError.includes("mobile number")
            || statusError.includes("phone"))
          ? 2
          : 3;
        saveOnboardingState({ ...loadOnboardingState(), resumeProcessingStatus: status, step: resumeStep });
      } catch {
        if (!stopped) setParsingError("We couldn't check resume processing. Please try again.");
      }
    };
    poll().then(scheduleNext);
    return () => { stopped = true; if (timer) window.clearTimeout(timer); };
  }, [step, candidateId, resumeProcessingStatus]);

  // LinkedIn Apply candidates have already supplied job intent. Once the
  // required resume parse is persisted, enter the shared dashboard directly;
  // normal candidates continue through Voice Intake and the summary.
  React.useEffect(() => {
    if (!persisted.applicationContext || !candidateId || resumeProcessingStatus !== "completed") return;
    const current = loadOnboardingState();
    saveOnboardingState({ ...current, voiceIntakeCompleted: true, newlyOnboarded: true });
    navigate("/dashboard", { replace: true });
  }, [candidateId, resumeProcessingStatus, navigate, persisted.applicationContext]);

  const retryResumeProcessing = React.useCallback(async () => {
    const token = loadOnboardingState().candidateToken;
    setParsingError(null);
    if (resumeFile) {
      setResumeProcessingStatus("pending");
      await kickOffParsing();
      return;
    }
    try {
      await axios.post(`${API}/candidate/${candidateId}/resume-processing/retry`, {}, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
        __eveSilentError: true,
      });
      // Only now: "pending" restarts the status poll, which would otherwise
      // read the old "failed" status and undo a redirect to the upload step.
      setResumeProcessingStatus("pending");
    } catch (err) {
      if (err?.response?.status === 404) {
        // The server keeps a copy only after a successful read, so a resume
        // that failed the first time has to be chosen again.
        setResumeProcessingStatus(null);
        setParsingError(RESUME_REUPLOAD_MESSAGE);
        setStep(2);
        saveOnboardingState({ ...loadOnboardingState(), resumeProcessingStatus: null, step: 2 });
        return;
      }
      setResumeProcessingStatus("failed");
      setParsingError(resumeFailureMessage(err));
    }
  }, [candidateId, resumeFile, kickOffParsing]);

  const handleContinueUpload = async () => {
    setVerificationErrors([]);
    setStep(3);
    const accepted = await kickOffParsing();
    if (accepted === false) setStep(2);
  };

  const actions = (() => {
    if (step === 1) {
      return (
        <PrimaryButton
          disabled={!phone.isValid || phoneSaving}
          onClick={async () => {
            const saved = await saveCandidatePhone();
            if (!saved) return;
            if (persisted.applicationContext || jobSearchStatus) {
              setStep(2);
              return;
            }
            saveOnboardingState({ ...loadOnboardingState(), jobSearchStatusPending: true });
            setShowJobSearchStatus(true);
          }}
          testId="onboarding-continue-phone"
        >
          Continue
        </PrimaryButton>
      );
    }
    if (step === 2) {
      return (
        <PrimaryButton
          disabled={!resumeFile}
          onClick={handleContinueUpload}
          testId="onboarding-continue-upload"
        >
          Continue
        </PrimaryButton>
      );
    }
    if (step === 4) {
      return null; // VoiceIntake manages its own end-call button
    }
    if (step === 5) {
      return (
        <PrimaryButton
          onClick={() => {
            const s = loadOnboardingState();
            // Reaching the summary is the successful voice-intake handoff.
            // Persist completion before navigation so the dashboard guard
            // accepts this intentional transition.
            saveOnboardingState({ ...s, newlyOnboarded: true, voiceIntakeCompleted: true });
            navigate("/dashboard");
          }}
          testId="onboarding-enter-dashboard"
        >
          Continue to home
          <ArrowRight className="w-4 h-4" strokeWidth={2} />
        </PrimaryButton>
      );
    }
    return null;
  })();

  const stepBackButton = step === 2 ? (
    <button
      onClick={() => {
        if (showJobSearchStatus) {
          setShowJobSearchStatus(false);
          setJobSearchStatusError(null);
        }
        setStep((currentStep) => Math.max(1, currentStep - 1));
      }}
      data-testid="onboarding-step-back"
      className="flex items-center gap-1 text-[13px] font-bold text-[#1F1F1F] hover:opacity-70 transition-opacity"
    >
      <ArrowLeft className="w-4 h-4" strokeWidth={2.5} />
      Back
    </button>
  ) : null;

  const continueFromWelcome = () => {
    const current = loadOnboardingState();
    saveOnboardingState({ ...current, welcomeSeen: true });
    setShowWelcome(false);
  };

  const continueInChat = () => {
    const current = loadOnboardingState();
    saveOnboardingState({ ...current, voicePausePending: false });
    setShowVoicePause(false);
    setStep(5);
  };

  const resumeVoiceCall = () => {
    const current = loadOnboardingState();
    saveOnboardingState({ ...current, voicePausePending: false });
    setShowVoicePause(false);
    setStep(4);
  };

  // The number entered here is the account's identity phone; the backend
  // rejects any resume whose mobile number differs from it.
  const saveCandidatePhone = async () => {
    const state = loadOnboardingState();
    if (!state.candidateId) {
      setPhoneSaveError("Your account is still being set up. Please sign in again and try once more.");
      return false;
    }
    setPhoneSaving(true);
    setPhoneSaveError(null);
    try {
      await axios.put(`${API}/candidate/${state.candidateId}/phone`,
        { phone: phone.e164 },
        { withCredentials: true, headers: state.candidateToken ? { Authorization: `Bearer ${state.candidateToken}` } : {} });
      setVerificationErrors((current) => current.filter((error) => error !== "phone"));
      return true;
    } catch (error) {
      const detail = error?.response?.data?.detail;
      setPhoneSaveError(typeof detail === "string" ? detail : "Couldn’t save your mobile number. Please try again.");
      return false;
    } finally {
      setPhoneSaving(false);
    }
  };

  const saveJobSearchStatus = async () => {
    const state = loadOnboardingState();
    if (!state.candidateId) {
      setJobSearchStatusError("Your account is still being set up. Please sign in again and try once more.");
      return;
    }
    setJobSearchStatusSaving(true);
    setJobSearchStatusError(null);
    try {
      await axios.put(`${API}/candidate/${state.candidateId}/job-search-status`,
        { status: jobSearchStatus },
        { withCredentials: true, headers: state.candidateToken ? { Authorization: `Bearer ${state.candidateToken}` } : {} });
      saveOnboardingState({ ...state, jobSearchStatus, jobSearchStatusPending: false });
      setShowJobSearchStatus(false);
      setStep(2);
    } catch (error) {
      setJobSearchStatusError(error?.response?.data?.detail || "Couldn’t save your job search status. Please try again.");
    } finally {
      setJobSearchStatusSaving(false);
    }
  };

  if (showWelcome) {
    const welcomeName = getOnboardingDisplayName(persisted);
    return (
      <Shell step={1} actions={null} hideActions>
        <AnimatePresence mode="wait">
          <motion.div key="welcome" {...stepMotion}>
            <StepWelcome name={welcomeName} onContinue={continueFromWelcome} />
          </motion.div>
        </AnimatePresence>
      </Shell>
    );
  }

  if (showJobSearchStatus) {
    return (
      <Shell step={2} actions={null} hideActions backButton={(
        <button
          type="button"
          onClick={() => {
            setShowJobSearchStatus(false);
            setJobSearchStatusError(null);
            setStep(1);
          }}
          data-testid="onboarding-job-status-back"
          className="flex items-center gap-1 text-[13px] font-bold text-[#1F1F1F] hover:opacity-70 transition-opacity"
        >
          <ArrowLeft className="w-4 h-4" strokeWidth={2.5} />
          Back to mobile number
        </button>
      )}>
        <AnimatePresence mode="wait">
          <motion.div key="job-search-status" {...stepMotion}>
            <StepJobSearchStatus
              value={jobSearchStatus}
              onChange={setJobSearchStatus}
              onContinue={saveJobSearchStatus}
              saving={jobSearchStatusSaving}
              error={jobSearchStatusError}
            />
          </motion.div>
        </AnimatePresence>
      </Shell>
    );
  }

  if (showVoicePause) {
    return (
      <Shell step={4} actions={null} hideActions>
        <AnimatePresence mode="wait">
          <motion.div key="voice-pause" {...stepMotion}>
            <StepVoicePause
              percent={profileStrengthPercent}
              onContinueChat={continueInChat}
              onResumeCall={resumeVoiceCall}
              canResumeCall={voiceResumeAllowed}
            />
          </motion.div>
        </AnimatePresence>
      </Shell>
    );
  }

  return (
    <Shell step={step} actions={actions} hideActions={step === 3 || step === 4} backButton={stepBackButton}>
      <AnimatePresence mode="wait">
        <motion.div key={step} {...stepMotion}>
          {step === 1 && <StepPhone phone={phone} error={phoneSaveError} />}
          {step === 2 && (
            <StepUpload
              resumeFile={resumeFile}
              setResumeFile={setResumeFile}
              certsFiles={certsFiles}
              setCertsFiles={setCertsFiles}
              verificationErrors={verificationErrors}
              parsingError={parsingError}
              setParsingError={setParsingError}
            />
          )}
          {step === 3 && (parsedProfile || resumeProcessingStatus) ? (
            <StepBuildProfile
              onTalkToEve={() => setStep(4)}
              processingStatus={resumeProcessingStatus}
              processingError={parsingError}
              onRetry={retryResumeProcessing}
            />
          ) : null}
          {step === 3 && !parsedProfile && !resumeProcessingStatus ? (
            <StepParsing
              onComplete={() => {}}
              parsingReady={parsingReady}
              parsingError={parsingError}
            />
          ) : null}
          {step === 4 && (
            <VoiceIntake
              firstName={firstName}
              candidateId={candidateId}
              candidateProfile={parsedProfile}
              onComplete={finishVoiceIntake}
              onPause={pauseVoiceIntake}
            />
          )}
          {step === 5 && <StepBridge profile={parsedProfile} voiceIntakeCompleted={voiceIntakeCompleted} />}
        </motion.div>
      </AnimatePresence>
    </Shell>
  );
}
