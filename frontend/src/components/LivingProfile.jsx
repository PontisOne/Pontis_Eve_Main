import axios from "axios";
import DOMPurify from "dompurify";
import {
  Bookmark,
  BookmarkCheck,
  BriefcaseBusiness,
  Camera,
  CircleDollarSign,
  Clock3,
  Download,
  Info,
  LockKeyhole,
  MapPin,
  Monitor,
  Pencil,
  Plus,
  Sparkles,
  Trash2,
  UserCircle2,
  X,
} from "lucide-react";
import React from "react";
import { API, BACKEND_URL } from "../lib/apiConfig";
import { normalizeJobDescription } from "../lib/jobDescription";
import { formatEmploymentType } from "../lib/jobFormatting";
import { loadOnboardingState } from "../lib/onboardingStorage";
import { buildProfileBio } from "../lib/profileBio";
import {
  formatEducationDateRange,
  formatEducationScore,
  formatExperienceDuration,
  normalizeProfileForDisplay,
} from "../lib/profileNormalization";
import { useApplicationFollowUp } from "./ApplicationFollowUp";
import { ImproveMatchModal, JobDetailModal, NotInterestedReasonModal } from "./SwipeJobCard";

const REPLACEMENT_ACCEPT = ".pdf,.doc,.docx,application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document";
const REPLACEMENT_MIMES = new Set(["application/pdf", "application/msword", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"]);

function _sanitizeHtml(str) {
  if (!str || typeof str !== "string") return "";
  return DOMPurify.sanitize(str, { USE_PROFILES: { html: true } });
}

function JobDescriptionContent({ source }) {
  return (
    <div className="space-y-3">
      {normalizeJobDescription(source).map((block) => {
        const blockKey = `${block.type}-${block.text || block.items?.join("|") || ""}`;
        if (block.type === "heading")
          return (
            <h4 key={blockKey} className="font-medium text-[#1F1F1F]">
              {block.text}
            </h4>
          );
        if (block.type === "ul")
          return (
            <ul key={blockKey} className="list-disc space-y-1 pl-5">
              {block.items.map((item) => (
                <li key={`${blockKey}-${item}`}>{item}</li>
              ))}
            </ul>
          );
        if (block.type === "ol")
          return (
            <ol key={blockKey} className="list-decimal space-y-1 pl-5">
              {block.items.map((item) => (
                <li key={`${blockKey}-${item}`}>{item}</li>
              ))}
            </ol>
          );
        return <p key={blockKey}>{block.text}</p>;
      })}
    </div>
  );
}

function _relativePostedTime(value) {
  if (!value) return "";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const seconds = Math.max(0, Math.floor((Date.now() - date.getTime()) / 1000));
  if (seconds < 60) return "Just now";
  const units = [
    [86400, "day"],
    [3600, "hour"],
    [60, "minute"],
  ];
  const unit = units.find(([size]) => seconds >= size);
  if (!unit) return "Just now";
  const count = Math.floor(seconds / unit[0]);
  return `${count} ${unit[1]}${count === 1 ? "" : "s"} ago`;
}

function _matchReasonText(reason) {
  if (!reason) return "";
  if (typeof reason === "string") return reason;
  const explanation = reason.match_explanation || reason;
  return [
    ...(explanation.strong || []),
    ...(explanation.partial || []),
    ...(explanation.constraints || []),
  ]
    .filter(Boolean)
    .join(" ┬╖ ");
}

function ProfileStrengthBar({ percent }) {
  const previousPercent = React.useRef(percent);
  const [isImproving, setIsImproving] = React.useState(false);
  const meterLabel =
    percent >= 90 ? "Excellent" : percent >= 70 ? "Strong" : percent >= 40 ? "Good" : "Weak";
  let fillColorClass = "bg-[#2E7538]";

  if (percent <= 55) {
    fillColorClass = "bg-[#C94C4C]";
  } else if (percent < 90) {
    fillColorClass = "bg-[#D9822B]";
  }

  React.useEffect(() => {
    const hasImproved = percent > previousPercent.current;
    previousPercent.current = percent;

    if (!hasImproved) return undefined;

    setIsImproving(true);
    const timeoutId = window.setTimeout(() => setIsImproving(false), 1400);
    return () => window.clearTimeout(timeoutId);
  }, [percent]);

  return (
    <div
      data-testid="profile-strength-bar"
      className={`profile-strength-meter group relative flex items-center gap-2.5 ${isImproving ? "profile-strength-meter--improving" : ""}`}
    >
      <span
        aria-live="polite"
        aria-describedby="profile-strength-tooltip"
        className="profile-strength-meter__label text-[11.5px] text-[#62578F] font-medium"
      >
        Profile Strength:{" "}
        <span className="text-[#1F1F1F] font-medium">
          {meterLabel}
        </span>
      </span>
      <div
        role="progressbar"
        aria-label="Profile Strength"
        aria-describedby="profile-strength-tooltip"
        tabIndex={0}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        className="profile-strength-meter__track w-[90px] h-1.5 rounded-full bg-[#DED8F0] overflow-hidden"
      >
        <div
          className={`profile-strength-meter__fill h-full ${fillColorClass} rounded-full transition-all duration-700 ease-out`}
          style={{ width: `${percent}%` }}
        />
      </div>
      <span
        id="profile-strength-tooltip"
        role="tooltip"
        data-testid="profile-strength-tooltip"
        className="pointer-events-none absolute left-0 top-full z-50 mt-2 w-max max-w-[min(260px,calc(100vw-2rem))] whitespace-normal rounded-md bg-[#1F1F1F] px-2.5 py-1.5 text-[11px] font-normal leading-snug text-white opacity-0 shadow-lg transition-opacity group-hover:opacity-100 group-focus-within:opacity-100"
      >
        Improve your profile strength to get better opportunities.
      </span>
    </div>
  );
}

function OpenToMatchesBadge({ isOpen, onToggle }) {
  return (
    <div className="inline-flex items-center gap-2">
      <span className="text-[12px] font-medium text-[#4A4A48]">Open to opportunities</span>
      <button
        type="button"
        role="switch"
        aria-checked={isOpen}
        aria-label="Open to opportunities"
        data-testid="open-to-matches-badge"
        onClick={onToggle}
        className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#2E7538] ${
          isOpen ? "bg-[#2E7538]" : "bg-[#C7C7C5]"
        }`}
      >
        <span
          className={`pointer-events-none inline-block h-4 w-4 rounded-full bg-white shadow-sm transition-transform ${
            isOpen ? "translate-x-4" : "translate-x-0"
          }`}
        />
      </button>
      <span className={`text-[11px] font-medium ${isOpen ? "text-[#2E7538]" : "text-[#9A9A98]"}`}>
        {isOpen ? "On" : "Off"}
      </span>
    </div>
  );
}

function SectionLabel({ children, updated = false }) {
  return (
    <div className="flex items-center gap-3 mb-4">
      <h3 className="shrink-0 text-[11px] font-semibold uppercase tracking-[0.14em] text-[#4A4A48]">
        {children}
      </h3>
      {updated && (
        <span data-testid="profile-section-updated" className="profile-updated-badge">
          Updated
        </span>
      )}
      <div className="h-px flex-1 bg-black/[0.08]" />
    </div>
  );
}

const profileSectionId = (name) => ["profile", name].join("-");

export function generateBio(profile) {
  return buildProfileBio(profile);
}

/* --- Hover-only rows (no card background by default) --- */

function _ExperienceRow({ exp }) {
  return (
    <div data-testid={`experience-row-${exp.id}`} className="eve-hover-row px-3 py-3 -mx-3">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h4 className="text-[13.5px] font-medium text-[#1F1F1F]">{exp.title}</h4>
          <p className="text-[12px] text-[#9A9A98] mt-0.5 font-normal">
            {exp.company} ┬╖ {exp.dates}
          </p>
        </div>
      </div>
      <p className="text-[12.5px] text-[#4A4A48] mt-2 leading-relaxed font-normal">
        {exp.description}
      </p>
    </div>
  );
}

function _EducationRow({ edu }) {
  return (
    <div data-testid={`education-row-${edu.id}`} className="eve-hover-row px-3 py-3 -mx-3">
      <h4 className="text-[13px] font-medium text-[#1F1F1F]">{edu.degree}</h4>
      <p className="text-[12px] text-[#9A9A98] mt-0.5 font-normal">
        {edu.institution} ┬╖ {edu.dates}
      </p>
    </div>
  );
}

function groupExperienceByEmployment(experience) {
  const groups = new Map();

  (experience || []).forEach((exp, index) => {
    const title = exp?.title || exp?.role || "Role not provided";
    const company = exp?.company || exp?.company_name || "";
    // An employment entry can arrive as one record per project.  Group those
    // records by employer so the employment context is rendered once, rather
    // than once for every project title.
    const key = company.trim().toLowerCase() || `unassigned-employment-${index}`;
    const projects =
      Array.isArray(exp?.projects) && exp.projects.length
        ? exp.projects.map((project, projectIndex) => ({
            id: project?.id || `${exp?.id || index}-project-${projectIndex}`,
            title: project?.title || project?.name || title,
            description: project?.description || project?.summary || "",
          }))
        : [
            {
              id: exp?.id || `project-${index}`,
              title:
                exp?.project_title ||
                exp?.projectTitle ||
                exp?.project_name ||
                exp?.projectName ||
                title,
              description:
                exp?.project_description ||
                exp?.projectDescription ||
                exp?.description ||
                exp?.summary ||
                "",
            },
          ];

    const resumePoints = Array.isArray(exp?.resume_points) ? exp.resume_points : [];
    if (!groups.has(key)) groups.set(key, { ...exp, title, company, projects, resume_points: [...resumePoints] });
    else {
      const group = groups.get(key);
      group.projects.push(...projects);
      resumePoints.forEach((point) => {
        if (!group.resume_points.includes(point)) group.resume_points.push(point);
      });
    }
  });

  return [...groups.values()];
}

function _formatEducationDates(education) {
  const year = (value) => String(value ?? "").match(/(?:18|19|20|21)\d{2}/)?.[0];
  const startYear = year(education?.start_date ?? education?.startDate);
  const endYear = year(education?.end_date ?? education?.endDate);

  if (startYear && endYear) return `${startYear} – ${endYear}`;
  return education?.dates || "";
}

const PROFILE_LINE_SPLIT = /(?<=[.!?])\s+|\n+/;

function profileLineKey(value) {
  return String(value ?? "")
    .replace(/^[–•\-*\s]+/, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase()
    .replace(/[.!?;:,\s]+$/, "");
}

/** True when `text` is something the candidate just changed from chat. */
export function isProfileTextUpdated(text, highlights = []) {
  const target = profileLineKey(text);
  if (!target) return false;
  return highlights.some((highlight) => {
    const wanted = profileLineKey(highlight?.text);
    if (!wanted) return false;
    return highlight?.match === "substring" ? target.includes(wanted) : target === wanted;
  });
}

function profileRoleKey(value) {
  return String(value ?? "").replace(/\s+/g, " ").trim().toLowerCase();
}

/**
 * True when a chat edit targeted one of `fields` ("start", "end", "title",
 * "company" or "line") on this role. Dates are shown formatted, so a start
 * date edit is matched by its target rather than by its text.
 */
export function isRoleFieldUpdated(exp, fields, highlights = []) {
  const company = profileRoleKey(exp?.company);
  const titles = [exp?.title, ...(exp?.projects || []).map((project) => project?.title)]
    .map(profileRoleKey)
    .filter(Boolean);
  return highlights.some((highlight) => {
    const target = highlight?.target;
    if (!target || !fields.includes(target.field)) return false;
    if (profileRoleKey(target.company) !== company) return false;
    const title = profileRoleKey(target.title);
    return !title || titles.includes(title);
  });
}

function descriptionLines(description) {
  return String(description || "")
    .split(PROFILE_LINE_SPLIT)
    .map((item) => item.replace(/^[–•-]\s*/, "").trim())
    .filter(Boolean);
}

function ExperienceDescription({ text, highlights }) {
  const lines = descriptionLines(text);
  if (!lines.length) return null;
  const lineClass = (line) =>
    isProfileTextUpdated(line, highlights) ? " profile-line--updated" : "";
  if (lines.length === 1) {
    return (
      <p className={`mt-1 text-[12.5px] leading-relaxed text-[#4A4A48]${lineClass(lines[0])}`}>
        {lines[0]}
      </p>
    );
  }
  return (
    <ul className="mt-1 space-y-1 text-[12.5px] leading-relaxed text-[#4A4A48]" data-testid="experience-lines">
      {lines.map((line, index) => (
        <li key={`${index}-${line}`} className={`profile-line${lineClass(line)}`}>
          {line}
        </li>
      ))}
    </ul>
  );
}

/** Every resume line of a role, behind a toggle under its short summary. */
export function ResumeDetails({ id, points }) {
  const [open, setOpen] = React.useState(false);
  const lines = (Array.isArray(points) ? points : [])
    .map((point) => String(point ?? "").trim())
    .filter(Boolean);
  if (!lines.length) return null;
  return (
    <div className="mt-2">
      <button
        type="button"
        onClick={() => setOpen((current) => !current)}
        aria-expanded={open}
        data-testid={`experience-resume-toggle-${id}`}
        className="text-[11.5px] font-medium text-[#6A5E9D] hover:underline"
      >
        {open ? "Hide full resume details" : "Show full resume details"}
      </button>
      {open && (
        <ul
          className="mt-1.5 list-disc space-y-1 pl-4 text-[12px] leading-relaxed text-[#5A5A58]"
          data-testid={`experience-resume-points-${id}`}
        >
          {lines.map((line, index) => (
            <li key={`${index}-${line}`}>{line}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Resume skills the short skill list leaves out, behind a toggle. */
export function MoreResumeSkills({ shown, all }) {
  const [open, setOpen] = React.useState(false);
  const shownKeys = new Set((shown || []).map((skill) => String(skill).trim().toLowerCase()));
  const extra = [];
  (Array.isArray(all) ? all : []).forEach((skill) => {
    const key = String(skill ?? "").trim().toLowerCase();
    if (key && !shownKeys.has(key)) {
      shownKeys.add(key);
      extra.push(String(skill).trim());
    }
  });
  if (!extra.length) return null;
  return (
    <div className="mt-2">
      <button
        type="button"
        onClick={() => setOpen((current) => !current)}
        aria-expanded={open}
        data-testid="skills-resume-toggle"
        className="text-[11.5px] font-medium text-[#6A5E9D] hover:underline"
      >
        {open ? "Hide other resume skills" : `Show ${extra.length} more from your resume`}
      </button>
      {open && (
        <div className="mt-2 flex flex-wrap gap-2" data-testid="skills-resume-extra">
          {extra.map((skill) => (
            <span
              key={skill}
              className="border border-black/[0.07] bg-[#FAFAF8] text-[#5A5A58] text-[12px] px-3 py-1.5 rounded-full font-medium"
            >
              {skill}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function ResumeExperienceEntry({ exp, highlights = [] }) {
  const _highlights = String(exp.description || exp.summary || "")
    .split(/\n+|(?<=\.)\s+(?=[A-Z])/)
    .map((item) => item.replace(/^[–•-]\s*/, "").trim())
    .filter(Boolean);

  return (
    <div
      data-testid={`experience-row-${exp.id}`}
      className="relative border-l border-[#D8D5E3] pl-5 pb-7 last:pb-0"
    >
      <span className="absolute -left-[4.5px] top-1.5 h-2 w-2 rounded-full border-2 border-[#7B6FB8] bg-[#FDFDFC]" />
      <div className="flex flex-col gap-1 sm:flex-row sm:items-baseline sm:justify-between sm:gap-4">
        <h4 className={`text-[14px] font-semibold leading-snug text-[#1F1F1F]${isProfileTextUpdated(exp.title, highlights) || isRoleFieldUpdated(exp, ["title"], highlights) ? " profile-line--updated" : ""}`}>
          {exp.title || "Role not provided"}
        </h4>
        {exp.dates && (
          <p
            data-testid={`experience-dates-${exp.id}`}
            className={`shrink-0 text-[11.5px] font-medium text-[#777774]${isRoleFieldUpdated(exp, ["start", "end"], highlights) ? " profile-line--updated" : ""}`}
          >
            {exp.dates}
          </p>
        )}
      </div>
      {exp.company && (
        <p className={`mt-0.5 text-[12.5px] font-medium text-[#6A5E9D]${isProfileTextUpdated(exp.company, highlights) || isRoleFieldUpdated(exp, ["company"], highlights) ? " profile-line--updated" : ""}`}>{exp.company}</p>
      )}
      {exp.projects?.length > 0 && (
        <div className="mt-3 space-y-3">
          {exp.projects.map((project, projectIndex) => (
            <div key={project.id} data-testid={`experience-project-${project.id}`}>
              {!(projectIndex === 0 && project.title === exp.title) && (
                <h5 className="text-[12.5px] font-semibold text-[#1F1F1F]">{project.title}</h5>
              )}
              {project.description && (
                <ExperienceDescription text={project.description} highlights={highlights} />
              )}
            </div>
          ))}
        </div>
      )}
      <ResumeDetails id={exp.id} points={exp.resume_points} />
    </div>
  );
}

function ResumeEducationEntry({ edu }) {
  const dates = formatEducationDateRange(edu);
  const score = formatEducationScore(edu);

  return (
    <div
      data-testid={`education-row-${edu.id}`}
      className="border-b border-black/[0.06] py-3 first:pt-0 last:border-b-0 last:pb-0"
    >
      <div className="flex flex-col gap-1 sm:flex-row sm:items-baseline sm:justify-between sm:gap-4">
        <h4 className="text-[13px] font-semibold text-[#1F1F1F]">
          {edu.degree || "Education not provided"}
        </h4>
      </div>
      {edu.institution && <p className="mt-0.5 text-[12px] text-[#4A4A48]">{edu.institution}</p>}
      {(dates || score) && (
        <p className="mt-1 text-[11.5px] text-[#777774]">
          {[dates, score].filter(Boolean).join(" | ")}
        </p>
      )}
    </div>
  );
}

const ALLOWED_PHOTO_TYPES = ["image/jpeg", "image/png", "image/webp"];
const MAX_PHOTO_BYTES = 5 * 1024 * 1024; // 5 MB
const DEFAULT_VISIBLE_EXPERIENCES = 3;

function resolvePhotoSrc(photoUrl) {
  if (!photoUrl) return null;
  if (/^https?:\/\//i.test(photoUrl)) return photoUrl;
  if (!BACKEND_URL) return photoUrl;

  try {
    return new URL(photoUrl, BACKEND_URL).toString();
  } catch {
    return photoUrl;
  }
}

export function ProfilePhotoUpload({ user, candidateId, onPhotoChange }) {
  const inputRef = React.useRef(null);
  const [uploading, setUploading] = React.useState(false);
  const [photoUrl, setPhotoUrl] = React.useState(user.avatar || null);
  const [renderedPhotoSrc, setRenderedPhotoSrc] = React.useState(null);
  const [deleting, setDeleting] = React.useState(false);
  const resolvedPhotoSrc = React.useMemo(() => resolvePhotoSrc(photoUrl), [photoUrl]);
  const resolvedCandidateId =
    candidateId ?? user.candidate_id ?? user.candidateId ?? user.id ?? null;

  React.useEffect(() => {
    setPhotoUrl(user.avatar || null);
  }, [user.avatar]);

  React.useEffect(() => {
    if (!resolvedPhotoSrc) {
      setRenderedPhotoSrc(null);
      return undefined;
    }

    if (/^https?:\/\//i.test(photoUrl)) {
      setRenderedPhotoSrc(resolvedPhotoSrc);
      return undefined;
    }

    let active = true;
    let objectUrl = null;
    const candidateToken = loadOnboardingState().candidateToken;

    axios
      .get(photoUrl, {
        responseType: "blob",
        headers: candidateToken ? { Authorization: `Bearer ${candidateToken}` } : {},
      })
      .then((response) => {
        if (!active) return;
        objectUrl = window.URL.createObjectURL(response.data);
        setRenderedPhotoSrc(objectUrl);
      })
      .catch(() => {
        if (active) setRenderedPhotoSrc(null);
      });

    return () => {
      active = false;
      if (objectUrl) window.URL.revokeObjectURL(objectUrl);
    };
  }, [photoUrl, resolvedPhotoSrc]);

  const clearInput = () => {
    if (inputRef.current) inputRef.current.value = "";
  };

  const handleFile = async (file) => {
    if (!file || !resolvedCandidateId) return;
    if (!ALLOWED_PHOTO_TYPES.includes(file.type)) {
      alert("Please upload a JPG, JPEG, PNG, or WebP image.");
      return;
    }
    if (file.size > MAX_PHOTO_BYTES) {
      alert("Image must be smaller than 5 MB.");
      return;
    }
    setUploading(true);
    try {
      const fd = new FormData();
      fd.append("file", file);
      const res = await axios.post(`${API}/candidate/${resolvedCandidateId}/photo`, fd);
      const url = res.data?.photo_url;
      setPhotoUrl(url);
      onPhotoChange?.(url);
    } catch {
      alert("Photo upload failed. Please try again.");
    } finally {
      setUploading(false);
      clearInput();
    }
  };

  const handleDelete = async () => {
    if (!resolvedCandidateId || !photoUrl || deleting || uploading) return;
    const confirmDelete = window.confirm("Delete your profile photo?");
    if (!confirmDelete) return;
    setDeleting(true);
    try {
      await axios.delete(`${API}/candidate/${resolvedCandidateId}/photo`);
      setPhotoUrl(null);
      onPhotoChange?.(null);
    } catch {
      alert("Photo delete failed. Please try again.");
    } finally {
      setDeleting(false);
      clearInput();
    }
  };

  return (
    <div className="relative w-14 h-14 shrink-0 group" data-testid="candidate-photo">
      {photoUrl && renderedPhotoSrc ? (
        <img
          src={renderedPhotoSrc}
          alt={user.name || "Candidate profile photo"}
          className="w-14 h-14 rounded-full object-cover"
        />
      ) : (
        <div
          data-testid="candidate-photo-placeholder"
          className="w-14 h-14 rounded-full bg-[#E7E3F0] flex items-center justify-center border border-black/[0.04]"
        >
          <UserCircle2 className="w-7 h-7 text-[#7B6FB8]" strokeWidth={1.5} />
        </div>
      )}
      <button
        type="button"
        onClick={() => inputRef.current?.click()}
        disabled={uploading || deleting}
        aria-label="Upload profile photo"
        className="absolute inset-0 rounded-full flex items-center justify-center bg-black/0 group-hover:bg-black/30 transition-colors disabled:opacity-50"
      >
        <Camera
          className="w-5 h-5 text-white opacity-0 group-hover:opacity-100 transition-opacity"
          strokeWidth={1.75}
        />
      </button>
      {photoUrl && (
        <button
          type="button"
          onClick={handleDelete}
          disabled={uploading || deleting}
          aria-label="Delete profile photo"
          className="absolute -bottom-1 -right-1 inline-flex h-6 w-6 items-center justify-center rounded-full border border-black/[0.08] bg-white text-[#4A4A48] shadow-sm opacity-0 transition-opacity group-hover:opacity-100 hover:bg-[#F7F7F5] disabled:opacity-40"
        >
          <Trash2 className="h-3.5 w-3.5" strokeWidth={1.75} />
        </button>
      )}
      <input
        ref={inputRef}
        type="file"
        accept="image/jpeg,image/png,image/webp"
        className="hidden"
        onChange={(e) => e.target.files?.[0] && handleFile(e.target.files[0])}
      />
    </div>
  );
}

const editorInput =
  "w-full rounded-lg border border-black/10 bg-white px-3 py-2 text-[13px] text-[#1F1F1F] outline-none focus:border-[#7B6FB8] focus:ring-2 focus:ring-[#7B6FB8]/10";

function csv(values) {
  return (values || []).join(", ");
}
function parseCsv(value) {
  return value
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

function parseExperienceDuration(value) {
  const text = String(value ?? "").trim().toLowerCase();
  if (!text) return 0;
  const years = Number(text.match(/(\d+(?:\.\d+)?)\s*years?/)?.[1] || 0);
  const months = Number(text.match(/(\d+)\s*months?/)?.[1] || 0);
  if (years || months) return years + months / 12;
  return Number(text) || 0;
}

function buildProfileEditorDraft(profile) {
  return {
    name: profile.name || "",
    headline: profile.headline || profile.current_role || "",
    location: profile.location || "",
    experience_years: formatExperienceDuration(profile.experience_years),
    availability: profile.availability || "",
    salary_expectation: profile.salary_expectation || "",
    bio: profile.bio || generateBio(profile),
    work_experience: (profile.experience || []).map((item) => ({
      ...item,
      title: item.title || "",
      company: item.company || "",
      dates: item.dates || "",
      description: item.description || item.summary || "",
    })),
    education: (profile.education || []).map((item) => ({
      ...item,
      degree: item.degree || "",
      institution: item.institution || "",
      dates: item.dates || "",
    })),
    skills: csv(profile.keySkills),
    certifications: Array.isArray(profile.certifications)
      ? profile.certifications.map((certification) => String(certification ?? ""))
      : parseCsv(String(profile.certifications ?? "")),
    preferred_roles: csv(profile.preferred_roles),
    employment_types: csv(profile.employment_types),
    willing_to_relocate: profile.willing_to_relocate === true,
    additional_information: profile.additional_information || "",
    hobbies: csv(profile.hobbies || profile.interests || profile.raw_data?.hobbies),
  };
}

export function ProfileEditor({ profile, candidateId, onClose, onSaved }) {
  const [draft, setDraft] = React.useState(() => buildProfileEditorDraft(profile));
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState("");
  const field = (key, value) => setDraft((current) => ({ ...current, [key]: value }));
  const recordField = (section, index, key, value) =>
    setDraft((current) => ({
      ...current,
      [section]: current[section].map((item, i) =>
        i === index ? { ...item, [key]: value } : item,
      ),
    }));
  const removeRecord = (section, index) =>
    setDraft((current) => ({
      ...current,
      [section]: current[section].filter((_, i) => i !== index),
    }));
  const save = async () => {
    setSaving(true);
    setError("");
    try {
      await axios.put(`${API}/candidate/${candidateId}/profile`, {
        ...draft,
        experience_years: parseExperienceDuration(draft.experience_years),
        skills: parseCsv(draft.skills),
        certifications: draft.certifications
          .map((certification) => certification.trim())
          .filter(Boolean),
        preferred_roles: parseCsv(draft.preferred_roles),
        employment_types: parseCsv(draft.employment_types),
        willing_to_relocate: draft.willing_to_relocate === true,
        hobbies: parseCsv(draft.hobbies),
      });
      await onSaved?.();
      onClose();
    } catch (err) {
      setError(err?.response?.data?.detail || "Could not save the profile. Please try again.");
    } finally {
      setSaving(false);
    }
  };
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-black/35 p-3 sm:p-6"
      role="dialog"
      aria-modal="true"
      aria-label="Edit profile"
    >
      <div className="flex max-h-[calc(100vh-1.5rem)] w-full max-w-3xl flex-col overflow-hidden rounded-2xl bg-[#FDFDFC] shadow-2xl sm:max-h-[92vh]">
        <div className="flex shrink-0 items-start justify-between gap-4 border-b px-5 py-4 sm:px-6">
          <div className="min-w-0 pr-2">
            <h2 className="text-lg font-semibold">Edit profile</h2>
            <p className="text-xs text-[#777774]">Update any section of your candidate profile.</p>
          </div>
          <button type="button" onClick={onClose} aria-label="Close profile editor" className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-[#555552] transition-colors hover:bg-black/[0.06] hover:text-[#1F1F1F] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#7B6FB8]">
            <X className="h-5 w-5" />
          </button>
        </div>
        <div className="min-h-0 space-y-7 overflow-y-auto px-5 py-5 sm:px-6">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            {[
              ["name", "Full name"],
              ["headline", "Professional headline"],
              ["location", "Location"],
              ["experience_years", "Years of experience"],
              ["availability", "Availability"],
              ["salary_expectation", "Salary expectation"],
            ].map(([key, label]) => (
              <label key={key} className="text-xs font-medium text-[#4A4A48]">
                {label}
                <input
                  type="text"
                  min="0"
                  value={draft[key]}
                  onChange={(e) => field(key, e.target.value)}
                  className={`${editorInput} mt-1`}
                />
              </label>
            ))}
          </div>
          <label className="block text-xs font-medium text-[#4A4A48]">
            Summary
            <textarea
              rows="4"
              value={draft.bio}
              onChange={(e) => field("bio", e.target.value)}
              className={`${editorInput} mt-1 resize-y`}
            />
          </label>
          <div>
            <div className="mb-2 flex items-center justify-between">
              <h3 className="text-sm font-semibold">Work experience</h3>
              <button
                type="button"
                onClick={() =>
                  field("work_experience", [
                    ...draft.work_experience,
                    { title: "", company: "", dates: "", description: "" },
                  ])
                }
                className="flex items-center gap-1 text-xs text-[#62578F]"
              >
                <Plus className="h-3.5 w-3.5" />
                Add experience
              </button>
            </div>
            {draft.work_experience.map((item, index) => (
              <div
                key={`work-experience-${index}`}
                className="relative mb-4 grid gap-3 rounded-xl border p-3 pt-12 sm:grid-cols-2"
              >
                <button
                  type="button"
                  onClick={() => removeRecord("work_experience", index)}
                  className="absolute right-2 top-2 inline-flex h-8 w-8 items-center justify-center rounded-full text-[#777774] transition-colors hover:bg-black/[0.06] hover:text-[#1F1F1F] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#7B6FB8]"
                  aria-label="Remove experience"
                >
                  <X className="h-4 w-4" />
                </button>
                {[
                  ["title", "Job title"],
                  ["company", "Company"],
                  ["dates", "Dates"],
                ].map(([key, label]) => (
                  <input
                    key={key}
                    aria-label={label}
                    placeholder={label}
                    value={item[key]}
                    onChange={(e) => recordField("work_experience", index, key, e.target.value)}
                    className={editorInput}
                  />
                ))}
                <textarea
                  aria-label="Description"
                  placeholder="Description"
                  value={item.description}
                  onChange={(e) =>
                    recordField("work_experience", index, "description", e.target.value)
                  }
                  className={`${editorInput} sm:col-span-2`}
                  rows="3"
                />
              </div>
            ))}
          </div>
          <div>
            <div className="mb-2 flex items-center justify-between">
              <h3 className="text-sm font-semibold">Education</h3>
              <button
                type="button"
                onClick={() =>
                  field("education", [
                    ...draft.education,
                    { degree: "", institution: "", dates: "" },
                  ])
                }
                className="flex items-center gap-1 text-xs text-[#62578F]"
              >
                <Plus className="h-3.5 w-3.5" />
                Add education
              </button>
            </div>
            {draft.education.map((item, index) => (
              <div
                key={`education-${index}`}
                className="relative mb-4 grid gap-3 rounded-xl border p-3 pt-12 sm:grid-cols-3"
              >
                <button
                  type="button"
                  onClick={() => removeRecord("education", index)}
                  className="absolute right-2 top-2 inline-flex h-8 w-8 items-center justify-center rounded-full text-[#777774] transition-colors hover:bg-black/[0.06] hover:text-[#1F1F1F] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#7B6FB8]"
                  aria-label="Remove education"
                >
                  <X className="h-4 w-4" />
                </button>
                {[
                  ["degree", "Degree"],
                  ["institution", "Institution"],
                  ["dates", "Dates"],
                ].map(([key, label]) => (
                  <input
                    key={key}
                    aria-label={label}
                    placeholder={label}
                    value={item[key]}
                    onChange={(e) => recordField("education", index, key, e.target.value)}
                    className={editorInput}
                  />
                ))}
              </div>
            ))}
          </div>
          <label className="block text-xs font-medium text-[#4A4A48]">
            Skills
            <input
              value={draft.skills}
              onChange={(e) => field("skills", e.target.value)}
              placeholder="Separate entries with commas"
              className={`${editorInput} mt-1`}
            />
          </label>
          <div>
            <div className="mb-2 flex items-center justify-between">
              <h3 className="text-sm font-semibold">Certifications</h3>
              <button
                type="button"
                onClick={() => field("certifications", [...draft.certifications, ""])}
                className="flex items-center gap-1 text-xs text-[#62578F]"
              >
                <Plus className="h-3.5 w-3.5" />
                Add certificate
              </button>
            </div>
            <div className="space-y-2">
              {draft.certifications.map((certification, index) => (
                <div key={`certification-${index}`} className="flex items-center gap-2">
                  <input
                    aria-label="Certificate name"
                    value={certification}
                    onChange={(event) =>
                      field(
                        "certifications",
                        draft.certifications.map((current, currentIndex) =>
                          currentIndex === index ? event.target.value : current,
                        ),
                      )
                    }
                    className={editorInput}
                  />
                  <button
                    type="button"
                    aria-label="Remove certificate"
                    onClick={() =>
                      field(
                        "certifications",
                        draft.certifications.filter((_, currentIndex) => currentIndex !== index),
                      )
                    }
                    className="shrink-0 text-[#777774] hover:text-[#1F1F1F]"
                  >
                    <X className="h-4 w-4" />
                  </button>
                </div>
              ))}
            </div>
          </div>
          {[
            ["preferred_roles", "Preferred roles"],
            ["employment_types", "Employment types"],
            ["hobbies", "Hobbies & interests"],
          ].map(([key, label]) => (
            <label key={key} className="block text-xs font-medium text-[#4A4A48]">
              {label}
              <input
                value={draft[key]}
                onChange={(e) => field(key, e.target.value)}
                placeholder="Separate entries with commas"
                className={`${editorInput} mt-1`}
              />
            </label>
          ))}
          <label className="block text-xs font-medium text-[#4A4A48]">
            Additional information
            <textarea
              rows="3"
              value={draft.additional_information}
              onChange={(e) => field("additional_information", e.target.value)}
              className={`${editorInput} mt-1 resize-y`}
            />
          </label>
          {error && (
            <p className="text-sm text-red-700" role="alert">
              {error}
            </p>
          )}
        </div>
        <div className="flex shrink-0 justify-end gap-3 border-t px-5 py-4 sm:px-6">
          <button
            type="button"
            onClick={onClose}
            disabled={saving}
            className="rounded-full border px-4 py-2 text-sm"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={save}
            disabled={saving || !candidateId}
            className="rounded-full bg-[#1F1F1F] px-5 py-2 text-sm font-medium text-white disabled:opacity-50"
          >
            {saving ? "Saving…" : "Save profile"}
          </button>
        </div>
      </div>
    </div>
  );
}

export function ProfileTab({
  user,
  candidateId,
  onToggleOpenToMatches,
  onPhotoChange,
  onProfileUpdated,
  highlightedSections = [],
  highlights = [],
  // Sections whose change is marked on the exact line or field: they show the
  // "Updated" badge but not the whole-section glow.
  quietSections = [],
}) {
  const profile = normalizeProfileForDisplay(user);
  // The active dashboard candidate is authoritative. Profile data can be a
  // stale snapshot while the initial profile request is resolving.
  const profileCandidateId =
    candidateId ?? profile.candidate_id ?? profile.candidateId ?? profile.id ?? null;
  const [showAllExperiences, setShowAllExperiences] = React.useState(false);
  const [editing, setEditing] = React.useState(false);
  const groupedExperience = React.useMemo(
    () => groupExperienceByEmployment(profile.experience),
    [profile.experience],
  );
  const experienceCount = groupedExperience.length;
  React.useEffect(() => {
    if (!highlights.length) return;
    const hidden = groupedExperience.slice(DEFAULT_VISIBLE_EXPERIENCES);
    const touched = hidden.some((exp) =>
      isRoleFieldUpdated(exp, ["start", "end", "title", "company", "line"], highlights) ||
      [exp.title, exp.company, ...(exp.projects || []).flatMap((project) => descriptionLines(project.description))]
        .some((text) => isProfileTextUpdated(text, highlights)),
    );
    // Show the role the candidate just edited even when it is collapsed.
    if (touched) setShowAllExperiences(true);
  }, [groupedExperience, highlights]);
  const visibleExperiences = showAllExperiences
    ? groupedExperience
    : groupedExperience.slice(0, DEFAULT_VISIBLE_EXPERIENCES);
  const hobbies =
    [
      profile.hobbies,
      profile.interests,
      profile.raw_data?.hobbies,
      profile.raw_data?.interests,
    ].find((value) => Array.isArray(value) && value.length > 0) || [];

  return (
    <div className="space-y-8" data-testid="living-profile-content">
      {/* Header */}
      <div
        data-testid="profile-header-card"
        className={`relative rounded-2xl p-6 border border-black/[0.05] shadow-[0_1px_0_rgba(0,0,0,0.02)] overflow-hidden transition-opacity ${
          profile.isOpenToMatches ? "" : "opacity-60"
        }`}
        style={{
          background: profile.isOpenToMatches
            ? "linear-gradient(180deg, #EFEFED 0%, #F4F4F2 45%, #FAFAF8 100%)"
            : "linear-gradient(180deg, #E8E8E8 0%, #EFEFEF 45%, #F5F5F5 100%)",
        }}
      >
        <button
          type="button"
          onClick={() => setEditing(true)}
          data-testid="edit-profile-btn"
          className="absolute right-5 top-5 z-10 inline-flex items-center gap-1.5 rounded-full border border-black/10 bg-white/90 px-3 py-1.5 text-[12px] font-medium text-[#343432] shadow-sm hover:bg-white"
        >
          <Pencil className="h-3.5 w-3.5" />
          Edit profile
        </button>
        <div className="flex items-start justify-between gap-5">
          <div className="flex-1 min-w-0">
            <h2 className="text-[19px] font-semibold text-[#1F1F1F] leading-tight tracking-tight">
              {profile.name || "Your Profile"}
            </h2>
            {profile.headline && (
              <p className="text-[13px] text-[#4A4A48] mt-2 leading-relaxed font-normal">
                {profile.headline}
              </p>
            )}
            <div className="mt-5 flex items-center gap-3 flex-wrap">
              {profile.location && (
                <span className="inline-flex items-center gap-1.5 text-[12px] text-[#4A4A48] font-normal">
                  <MapPin className="w-3.5 h-3.5 text-[#9A9A98]" strokeWidth={1.75} />
                  {profile.location}
                </span>
              )}
              {experienceCount > 0 && formatExperienceDuration(profile.experience_years) && (
                <span className="text-[12px] text-[#4A4A48] font-normal">
                  {formatExperienceDuration(profile.experience_years)} exp
                </span>
              )}
              <OpenToMatchesBadge
                isOpen={profile.isOpenToMatches}
                onToggle={onToggleOpenToMatches}
              />
            </div>
            {profile.availability && (
              <p className="mt-2 text-[12px] text-[#2E7538] font-normal">
                Availability: {profile.availability}
              </p>
            )}
            {profile.salary_expectation && (
              <p className="mt-1 text-[12px] text-[#4A4A48] font-normal">
                Salary expectation: {profile.salary_expectation}
              </p>
            )}
          </div>
          <div className="mt-10">
            <ProfilePhotoUpload
              user={profile}
              candidateId={profileCandidateId}
              onPhotoChange={onPhotoChange}
            />
          </div>
        </div>
      </div>

      {/* Resume content */}
      <section id={profileSectionId("summary")} className={highlightedSections.includes("profile-summary") ? "profile-section--highlighted" : ""}>
        <SectionLabel updated={highlightedSections.includes("profile-summary")}>Summary</SectionLabel>
        {(() => {
          // Bio is derived from the latest saved profile so chat and voice
          // updates cannot leave a stale, separately stored bio behind.
          const bioText = generateBio(profile);
          return bioText ? (
            <p className="text-[13.5px] text-[#1F1F1F] leading-[1.7] font-normal">{bioText}</p>
          ) : (
            <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
          );
        })()}
      </section>

      <section id={profileSectionId("work-experience")} className={highlightedSections.includes("profile-work-experience") && !quietSections.includes("profile-work-experience") ? "profile-section--highlighted" : ""}>
        <div className="flex items-start justify-between gap-4">
          <SectionLabel updated={highlightedSections.includes("profile-work-experience")}>Work Experience</SectionLabel>
          {experienceCount > DEFAULT_VISIBLE_EXPERIENCES && (
            <button
              type="button"
              onClick={() => setShowAllExperiences((current) => !current)}
              aria-expanded={showAllExperiences}
              data-testid="experience-toggle"
              className="text-[11.5px] text-[#4A4A48] hover:text-[#1F1F1F] underline underline-offset-2 font-normal"
            >
              {showAllExperiences ? "Show less" : "See all experiences"}
            </button>
          )}
        </div>
        {experienceCount > 0 ? (
          <div>
            {visibleExperiences.map((exp) => (
              <ResumeExperienceEntry key={exp.id} exp={exp} highlights={highlights} />
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
      </section>

      <section id={profileSectionId("education")} className={highlightedSections.includes("profile-education") ? "profile-section--highlighted" : ""}>
        <SectionLabel updated={highlightedSections.includes("profile-education")}>Education</SectionLabel>
        {profile.education?.length > 0 ? (
          <div>
            {profile.education.map((edu) => (
              <ResumeEducationEntry key={edu.id} edu={edu} />
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
      </section>

      <section id={profileSectionId("skills")} className={highlightedSections.includes("profile-skills") ? "profile-section--highlighted" : ""}>
        <SectionLabel updated={highlightedSections.includes("profile-skills")}>Skills</SectionLabel>
        {profile.keySkills?.length > 0 ? (
          <div className="flex flex-wrap gap-2">
            {profile.keySkills.map((sk) => (
              <span
                key={sk}
                className="border border-black/[0.07] bg-[#F6F6F4] text-[#343432] text-[12px] px-3 py-1.5 rounded-full font-medium"
              >
                {sk}
              </span>
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
        <MoreResumeSkills shown={profile.keySkills} all={profile.resume_skills} />
      </section>

      <section id={profileSectionId("certifications")} className={highlightedSections.includes("profile-certifications") ? "profile-section--highlighted" : ""}>
        <SectionLabel updated={highlightedSections.includes("profile-certifications")}>Certifications</SectionLabel>
        {profile.certifications?.length > 0 ? (
          <div className="flex flex-wrap gap-2">
            {profile.certifications.map((c) => (
              <span
                key={c}
                className="border border-[#DDD8EF] bg-[#F1EFF8] text-[#62578F] text-[12px] px-3 py-1.5 rounded-full font-medium"
              >
                {c}
              </span>
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
      </section>

      <section id={profileSectionId("preferred-roles")} className={highlightedSections.includes("profile-preferred-roles") ? "profile-section--highlighted" : ""}>
        <SectionLabel updated={highlightedSections.includes("profile-preferred-roles")}>Preferred Roles</SectionLabel>
        {profile.preferred_roles?.length > 0 ? (
          <div className="flex flex-wrap gap-1.5">
            {profile.preferred_roles.map((r) => (
              <span
                key={r}
                className="bg-[#E7E3F0] text-[#62578F] text-[12px] px-3 py-1.5 rounded-full font-medium"
              >
                {r}
              </span>
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
      </section>

      <section id={profileSectionId("employment-types")} className={highlightedSections.includes("profile-employment-types") ? "profile-section--highlighted" : ""}>
        <SectionLabel updated={highlightedSections.includes("profile-employment-types")}>Employment Types</SectionLabel>
        {profile.employment_types?.length > 0 ? (
          <div className="flex flex-wrap gap-1.5">
            {profile.employment_types.map((type) => (
              <span
                key={type}
                className="bg-[#E7E3F0] text-[#62578F] text-[12px] px-3 py-1.5 rounded-full font-medium"
              >
                {type}
              </span>
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
      </section>

      <section id={profileSectionId("relocation")} className={highlightedSections.includes("profile-relocation") ? "profile-section--highlighted" : ""}>
        <SectionLabel updated={highlightedSections.includes("profile-relocation")}>Relocation</SectionLabel>
        {profile.willing_to_relocate === true ? (
          <p className="text-[13px] text-[#4A4A48] font-normal">Ready to relocate</p>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
      </section>

      <section id={profileSectionId("additional-information")} className={highlightedSections.includes("profile-additional-information") ? "profile-section--highlighted" : ""}>
        <SectionLabel updated={highlightedSections.includes("profile-additional-information")}>Additional Information</SectionLabel>
        {profile.additional_information ? (
          <p className="text-[13px] text-[#4A4A48] leading-[1.75] font-normal">
            {profile.additional_information}
          </p>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
      </section>

      <section>
        <SectionLabel>Hobbies &amp; Interests</SectionLabel>
        {hobbies.length > 0 ? (
          <div className="flex flex-wrap gap-2">
            {hobbies.map((hobby) => (
              <span
                key={hobby}
                className="bg-black/[0.03] text-[#4A4A48] text-[12px] px-3 py-1.5 rounded-full"
              >
                {hobby}
              </span>
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">Not provided yet</p>
        )}
      </section>
      {editing && (
        <ProfileEditor
          profile={{ ...profile, hobbies }}
          candidateId={profileCandidateId}
          onClose={() => setEditing(false)}
          onSaved={onProfileUpdated}
        />
      )}
    </div>
  );
}

export function JobsTab({
  jobs,
  matchingJobsTotal,
  recommendationFreshness,
  onTrack,
  onDismiss,
  selectedJob,
  setSelectedJob,
  candidateId,
  onJobViewed,
  onLockedJobClick,
  onApplied,
  trackedView = false,
  linkedJobId = null,
}) {
  const [detailJob, setDetailJob] = React.useState(null);
  const [pendingDismissJob, setPendingDismissJob] = React.useState(null);
  const [applying, _setApplying] = React.useState(false);
  const [dismissing, setDismissing] = React.useState(false);
  const [improvementJob, setImprovementJob] = React.useState(null);
  const [improvementData, setImprovementData] = React.useState(null);
  const closeDetail = React.useCallback(() => setDetailJob(null), []);
  const { openApplication, applicationFollowUpModal } = useApplicationFollowUp(
    candidateId,
    onApplied,
    linkedJobId,
    closeDetail,
  );
  // Keep backend ranking intact within each access group, while presenting the
  // jobs a candidate can open before the subscription-locked placeholders.
  // Confirmed applications belong in Tracked Jobs. Regularly tracked jobs
  // remain visible here so the existing Track workflow is unchanged.
  const accessibleJobs = jobs.filter((job) => !job.locked);
  const lockedJobs = jobs.filter((job) => job.locked);
  const orderedJobs = [...accessibleJobs, ...lockedJobs];

  const openDetail = React.useCallback(
    async (job) => {
      setDetailJob(job);
      if (!job.viewed && candidateId) {
        try {
          await axios.post(`${API}/candidate/${candidateId}/jobs/${job.id}/view`);
          onJobViewed?.(job.id);
        } catch {
          // silent
        }
      }
    },
    [candidateId, onJobViewed],
  );

  const handleApply = React.useCallback(
    async (jobToApply = detailJob) => {
      if (!jobToApply?.job_url) return;
      setImprovementJob(jobToApply);
      setImprovementData(null);
      try {
        const response = await axios.get(
          `${API}/candidate/${candidateId}/jobs/${jobToApply.id}/match-improvement`,
        );
        setImprovementData(response.data);
      } catch {
        // Keep the modal open with the recommendation's current score.
      }
    },
    [candidateId, detailJob],
  );
  const openResumeEditor = React.useCallback(
    async (options = {}) => {
      if (!improvementJob) return;
      let credit;
      try {
        ({ data: credit } = await axios.post(
          `${API}/candidate/${candidateId}/jobs/${improvementJob.id}/resume-fix-credit-claim`,
        ));
      } catch (error) {
        const remainingCredits = error?.response?.data?.detail?.remaining_credits;
        if (remainingCredits != null) {
          window.dispatchEvent(
            new CustomEvent("eve:resume-fix-credits-updated", { detail: { remainingCredits } }),
          );
        }
        if (
          error?.response?.status === 403 &&
          error.response.data?.detail?.code === "resume_fix_credits_insufficient"
        ) {
          window.dispatchEvent(new CustomEvent("eve:resume-fix-credits-insufficient"));
        }
        return;
      }
      if (credit.remaining_credits != null) {
        window.dispatchEvent(
          new CustomEvent("eve:resume-fix-credits-updated", {
            detail: {
              remainingCredits: credit.remaining_credits,
              creditPhase: credit.credit_phase,
            },
          }),
        );
      }
      const params = new URLSearchParams({
        candidate_id: candidateId,
        recommendation_id: improvementJob.id,
        previous_match_score: String(
          improvementData?.match_score ?? improvementJob.match_score ?? "",
        ),
      });
      if (credit.claim_id) params.set("fix_credit_claim_id", credit.claim_id);
      if (credit.remaining_credits != null)
        params.set("remaining_credits", String(credit.remaining_credits));
      if (credit.credit_phase) params.set("credit_phase", credit.credit_phase);
      if (improvementJob.job_id) params.set("job_id", improvementJob.job_id);
      if (options.selectedSkills?.length)
        params.set("selected_skills", JSON.stringify(options.selectedSkills));
      if (options.sections) params.set("selected_sections", JSON.stringify(options.sections));
      window.location.assign(`/resume-editor?${params.toString()}`);
      setImprovementJob(null);
    },
    [candidateId, improvementData?.match_score, improvementJob],
  );

  const handleNotInterested = React.useCallback(async () => {
    if (!detailJob) return;
    setDetailJob(null);
    setPendingDismissJob(detailJob);
  }, [detailJob]);

  const handleConfirmDismiss = React.useCallback(
    async (reason) => {
      if (!pendingDismissJob || dismissing) return;
      const id = pendingDismissJob.id;
      setDismissing(true);
      try {
        await onDismiss(id, reason);
        setPendingDismissJob(null);
      } catch {
        // parent handles refresh / fallback
      } finally {
        setDismissing(false);
      }
    },
    [pendingDismissJob, dismissing, onDismiss],
  );

  return (
    <div className="relative">
      <NotInterestedReasonModal
        open={Boolean(pendingDismissJob)}
        job={pendingDismissJob}
        busy={dismissing}
        onClose={() => setPendingDismissJob(null)}
        onConfirm={handleConfirmDismiss}
      />
      {applicationFollowUpModal}
      <ImproveMatchModal
        job={improvementJob}
        data={improvementData}
        onClose={() => setImprovementJob(null)}
        onApplyCurrent={() => {
          openApplication(improvementJob);
          setImprovementJob(null);
        }}
        onFixResume={openResumeEditor}
      />
      {detailJob && (
        <div
          role="dialog"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/30"
          data-testid="jobs-detail-backdrop"
        >
          <button
            type="button"
            aria-label="Close job details"
            className="absolute inset-0"
            onClick={() => setDetailJob(null)}
          />
          <div className="relative w-full max-w-lg h-[80vh] bg-[#FBFBF9] rounded-2xl overflow-hidden shadow-2xl">
            <JobDetailModal
              job={detailJob}
              onClose={() => setDetailJob(null)}
              onApply={handleApply}
              onNotInterested={handleNotInterested}
              applying={applying}
            />
          </div>
        </div>
      )}
      <div className="space-y-2.5" data-testid="jobs-tab-content">
        <p className="text-[12px] text-[#9A9A98] font-normal">
          {matchingJobsTotal} matches ranked by fit
        </p>

        {orderedJobs.length === 0 && recommendationFreshness === "stale_refresh_pending" && (
          <div className="py-10 text-center" data-testid="jobs-stale-refresh-pending">
            <p className="text-[13px] text-[#5D5D5A] font-normal">
              Your profile changed. We&apos;re preparing updated job recommendations.
            </p>
          </div>
        )}

        {orderedJobs.length === 0 && recommendationFreshness === "stale_refresh_in_progress" && (
          <div className="py-10 text-center" data-testid="jobs-stale-refresh-in-progress">
            <p className="text-[13px] text-[#5D5D5A] font-normal">
              We&apos;re refreshing your job recommendations now.
            </p>
          </div>
        )}

        {orderedJobs.length === 0 && recommendationFreshness === "refresh_failed" && (
          <div className="py-10 text-center" data-testid="jobs-refresh-failed">
            <p className="text-[13px] text-[#5D5D5A] font-normal">
              We couldn&apos;t refresh your job recommendations. Please check back soon.
            </p>
          </div>
        )}

        {orderedJobs.length === 0 && recommendationFreshness === "legacy_unverified" && (
          <div className="py-10 text-center" data-testid="jobs-legacy-unverified">
            <p className="text-[13px] text-[#5D5D5A] font-normal">
              Older recommendations need to be verified against your current profile.
            </p>
          </div>
        )}

        {orderedJobs.length === 0 && recommendationFreshness === "unavailable" && (
          <div className="py-10 text-center" data-testid="jobs-freshness-unavailable">
            <p className="text-[13px] text-[#5D5D5A] font-normal">
              Recommendation freshness is unavailable. We can&apos;t verify these results yet.
            </p>
          </div>
        )}

        {orderedJobs.length === 0 && ![
          "stale_refresh_pending",
          "stale_refresh_in_progress",
          "refresh_failed",
          "legacy_unverified",
          "unavailable",
        ].includes(recommendationFreshness) && (
          <div className="py-10 text-center">
            <p className="text-[13px] text-[#9A9A98] font-normal">
              No job recommendations yet. Check back soon.
            </p>
          </div>
        )}

        <div className="flex flex-col gap-2.5" data-testid="jobs-vertical-list">
          {orderedJobs.map((job) => {
            if (job.locked) {
              const lockedMatchValue =
                job.match_score != null
                  ? Math.round(job.match_score * (job.match_score <= 1 ? 100 : 1))
                  : null;
              const lockedRingValue = Math.min(Math.max(lockedMatchValue ?? 0, 0), 100);
              const lockedDetails = [
                { icon: MapPin, label: "Location" },
                { icon: Monitor, label: "Work mode" },
                { icon: Clock3, label: "Experience" },
              ];
              return (
                <button
                  key={job.id}
                  type="button"
                  data-testid={`locked-job-card-${job.id}`}
                  aria-label="Locked job details. View plans to unlock."
                  onClick={onLockedJobClick}
                  className="w-full overflow-hidden rounded-2xl border border-black/[0.06] bg-white p-2.5 text-left shadow-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#62578F] sm:p-3"
                >
                  <span className="flex flex-col gap-2 sm:flex-row sm:items-stretch">
                    <span className="min-w-0 flex-1">
                      <span className="flex items-start gap-2.5">
                        <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-[#E7E3F0] text-[14px] font-semibold text-[#7B6FB8]" aria-hidden="true">?</span>
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-[15px] font-semibold leading-tight text-[#1F1F1F]">{job.title || "Role"}</span>
                          <span className="mt-0.5 block truncate text-[11.5px] text-[#9A9A98]" aria-hidden="true"><span className="inline-block select-none blur-[7px]">Company · Location</span></span>
                        </span>
                      </span>
                      <span className="mt-3 flex flex-wrap gap-x-5 gap-y-2 text-[11.5px] text-[#4A4A48]" aria-hidden="true">
                        {lockedDetails.map(({ icon: Icon, label }) => (
                          <span key={label} className="flex min-w-0 items-center gap-1.5">
                            <Icon className="h-3.5 w-3.5 shrink-0 text-[#8D8B88]" />
                            <span className="inline-block select-none blur-[7px]">{label}</span>
                          </span>
                        ))}
                      </span>
                    </span>
                    <span className="flex shrink-0 items-center justify-center rounded-xl bg-[#1F2621] px-2.5 py-2 sm:w-[104px]">
                      {lockedMatchValue != null && (
                        <span className="relative flex h-14 w-14 shrink-0 items-center justify-center rounded-full bg-[#1F2621]">
                        <svg
                          className="absolute inset-1.5 h-[calc(100%-0.75rem)] w-[calc(100%-0.75rem)] -rotate-90"
                          viewBox="0 0 36 36"
                          aria-hidden="true"
                        >
                          <circle
                            className="text-white/20"
                            cx="18"
                            cy="18"
                            r="15.5"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="3"
                          />
                          <circle
                            className="text-[#67C77B]"
                            cx="18"
                            cy="18"
                            r="15.5"
                            fill="none"
                            pathLength="100"
                            stroke="currentColor"
                            strokeWidth="3"
                            strokeDasharray={`${lockedRingValue} 100`}
                            strokeLinecap="round"
                          />
                        </svg>
                        <span className="relative text-[13px] font-semibold text-white">
                          {lockedMatchValue}%
                        </span>
                        </span>
                      )}
                    </span>
                  </span>
                  <span className="mt-2 flex items-center border-t border-black/[0.06] pt-2">
                    <span className="flex items-center gap-1.5 rounded-full bg-[#F2F0F8] px-2.5 py-1 text-[11.5px] font-semibold text-[#62578F]"><LockKeyhole className="h-3.5 w-3.5" />Unlock</span>
                  </span>
                </button>
              );
            }
            const isSelected = selectedJob?.id === job.id;
            const matchValue =
              job.match_score != null
                ? Math.round(job.match_score * (job.match_score <= 1 ? 100 : 1))
                : null;
            const companyName = job.company || job.company_name || job.employer || "";
            const location =
              job.location || [job.city, job.state, job.country].filter(Boolean).join(", ");
            const jobType = formatEmploymentType(
              job.employment_type || job.job_type || job.employmentType || job.type,
            );
            const rawWorkMode =
              job.work_mode ||
              job.workplace_type ||
              job.workplace ||
              job.remote_type ||
              job.remote_policy ||
              job.workplaceType;
            const workMode =
              rawWorkMode ||
              (job.remote === true ? "Remote" : job.remote === false ? "On-site" : "");
            const experience =
              job.experience_required ||
              job.experience_level ||
              job.seniority ||
              job.experience_required_text ||
              job.experience;
            const salary =
              job.salary ||
              job.salary_range ||
              job.compensation ||
              job.minimum_salary ||
              job.salary_min;
            const postedAgo = job.posted_ago || job.postedAgo || job.posted;
            return (
              <div
                role="button"
                tabIndex={0}
                key={job.id}
                onClick={() => {
                  setSelectedJob(job);
                  openDetail(job);
                }}
                onKeyDown={(event) => {
                  if (event.target !== event.currentTarget) return;
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    setSelectedJob(job);
                    openDetail(job);
                  }
                }}
                data-testid={`job-card-${job.id}`}
                className={`w-full overflow-hidden rounded-2xl border border-black/[0.06] bg-white p-2.5 text-left shadow-sm transition-colors eve-hover-row sm:p-3 ${
                  isSelected ? "bg-black/[0.04]" : ""
                }`}
              >
                <div className="flex flex-col gap-2 sm:flex-row sm:items-stretch">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-start gap-2.5">
                      {job.logo ? (
                        <img
                          src={job.logo}
                          alt={companyName}
                          className="h-10 w-10 shrink-0 rounded-lg border border-black/[0.06] object-cover"
                        />
                      ) : (
                        <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-[#E7E3F0]">
                          <span className="text-[14px] font-semibold text-[#7B6FB8]">
                            {(companyName || "?")[0].toUpperCase()}
                          </span>
                        </div>
                      )}
                      <div className="flex-1 min-w-0">
                        <h4 className="truncate text-[15px] font-semibold leading-tight text-[#1F1F1F]">
                          {job.title || job.job_title}
                        </h4>
                        <p className="text-[11.5px] text-[#9A9A98] mt-0.5 truncate font-normal">
                          {job.company}
                          {job.company && job.location ? " " : ""}
                          {job.location}
                        </p>
                        {job.opportunity_type === "intern" && (
                          <span
                            data-testid={`internship-label-${job.id}`}
                            className="mt-1 inline-block text-[10px] font-semibold uppercase tracking-[0.12em] text-[#7B6FB8]"
                          >
                            Internship
                          </span>
                        )}
                      </div>
                    </div>
                    <div
                      data-testid={`job-metadata-${job.id}`}
                      className="mt-3 flex flex-wrap gap-x-5 gap-y-2 text-[11.5px] text-[#4A4A48]"
                    >
                      {location && (
                        <span className="flex min-w-0 items-center gap-1.5">
                          <MapPin className="h-3.5 w-3.5 shrink-0 text-[#8D8B88]" />{" "}
                          <span className="truncate">{location}</span>
                        </span>
                      )}
                      {workMode && (
                        <span className="flex min-w-0 items-center gap-1.5">
                          <Monitor className="h-3.5 w-3.5 shrink-0 text-[#8D8B88]" />{" "}
                          <span className="truncate">{workMode}</span>
                        </span>
                      )}
                      {jobType && (
                        <span className="flex min-w-0 items-center gap-1.5">
                          <BriefcaseBusiness className="h-3.5 w-3.5 shrink-0 text-[#8D8B88]" />{" "}
                          <span className="truncate">{jobType}</span>
                        </span>
                      )}
                      {experience && (
                        <span className="flex min-w-0 items-center gap-1.5">
                          <Clock3 className="h-3.5 w-3.5 shrink-0 text-[#8D8B88]" />{" "}
                          <span className="truncate">{experience}</span>
                        </span>
                      )}
                      {salary != null && salary !== "" && (
                        <span className="flex min-w-0 items-center gap-1.5 font-medium text-[#1F1F1F]">
                          <CircleDollarSign className="h-3.5 w-3.5 shrink-0 text-[#8D8B88]" />{" "}
                          <span className="truncate">{salary}</span>
                        </span>
                      )}
                      {postedAgo && (
                        <span className="flex min-w-0 items-center gap-1.5">
                          <Clock3 className="h-3.5 w-3.5 shrink-0 text-[#8D8B88]" />{" "}
                          <span className="truncate">{postedAgo}</span>
                        </span>
                      )}
                    </div>
                  </div>
                  {matchValue != null && (
                    <div className="flex shrink-0 items-center gap-2 rounded-xl bg-[#1F2621] px-2.5 py-2 text-white sm:w-[104px] sm:flex-col sm:justify-center sm:gap-0.5">
                      <div className="flex h-9 w-9 items-center justify-center rounded-full border-2 border-[#67C77B] text-[13px] font-semibold">
                        {matchValue}%
                      </div>
                      <span
                        className="text-[10px] font-semibold uppercase tracking-wide text-[#BBDCC0]"
                        aria-hidden="true"
                      >
                        &nbsp;
                      </span>
                    </div>
                  )}
                </div>
                <div className="mt-2 flex flex-wrap items-center gap-1.5 border-t border-black/[0.06] pt-2">
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      setDetailJob(null);
                      setPendingDismissJob(job);
                    }}
                    data-testid={`job-dismiss-${job.id}`}
                    className="rounded-full bg-black/[0.03] px-2.5 py-1 text-[11.5px] font-medium text-[#4A4A48] transition-colors hover:bg-black/[0.06]"
                  >
                    Not for me
                  </button>
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      if (
                        trackedView &&
                        job.tracked &&
                        job.applied &&
                        !window.confirm(
                          "This job is marked as an application. Are you sure you want to untrack this application?",
                        )
                      ) {
                        return;
                      }
                      onTrack(job.id);
                    }}
                    data-testid={`job-track-${job.id}`}
                    className={`flex items-center justify-center gap-1 rounded-full px-2.5 py-1 text-[11.5px] font-medium transition-colors ${
                      job.tracked
                        ? "bg-[#2E7538] text-white"
                        : "bg-[#1F1F1F] text-white hover:bg-black"
                    }`}
                  >
                    {job.tracked ? (
                      <>
                        <BookmarkCheck className="w-3.5 h-3.5" strokeWidth={2} />
                        {trackedView ? "Untrack" : "Tracked"}
                      </>
                    ) : (
                      <>
                        <Bookmark className="w-3.5 h-3.5" strokeWidth={2} />
                        Track
                      </>
                    )}
                  </button>
                  {job.job_url && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        handleApply(job);
                      }}
                      data-testid={`job-apply-${job.id}`}
                      className="ml-auto inline-flex items-center justify-center gap-1 rounded-full bg-[#62C878] px-3 py-1 text-[11.5px] font-semibold text-[#14351C] transition-colors hover:bg-[#55B96A]"
                    >
                      <Sparkles className="h-3.5 w-3.5" />
                      {job.easy_apply ? "Easy Apply" : "Apply"}
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}

function TrackedTab({ jobs, onTrack, onDismissJob, candidateId, onApplied }) {
  const tracked = jobs.filter((j) => j.tracked);
  const [detailJob, setDetailJob] = React.useState(null);
  const [pendingDismissJob, setPendingDismissJob] = React.useState(null);
  const [dismissing, setDismissing] = React.useState(false);
  const [improvementJob, setImprovementJob] = React.useState(null);
  const [improvementData, setImprovementData] = React.useState(null);
  const closeDetail = React.useCallback(() => setDetailJob(null), []);
  const { openApplication, applicationFollowUpModal } = useApplicationFollowUp(
    candidateId,
    onApplied,
    null,
    closeDetail,
  );

  const handleApply = React.useCallback(async () => {
    if (!detailJob?.job_url) return;
    setImprovementJob(detailJob);
    setImprovementData(null);
    try {
      const response = await axios.get(
        `${API}/candidate/${candidateId}/jobs/${detailJob.id}/match-improvement`,
      );
      setImprovementData(response.data);
    } catch {
      // Keep the modal open with the recommendation's current score.
    }
  }, [candidateId, detailJob]);
  const openResumeEditor = React.useCallback(
    async (options = {}) => {
      if (!improvementJob) return;
      let credit;
      try {
        ({ data: credit } = await axios.post(
          `${API}/candidate/${candidateId}/jobs/${improvementJob.id}/resume-fix-credit-claim`,
        ));
      } catch (error) {
        const remainingCredits = error?.response?.data?.detail?.remaining_credits;
        if (remainingCredits != null) {
          window.dispatchEvent(
            new CustomEvent("eve:resume-fix-credits-updated", { detail: { remainingCredits } }),
          );
        }
        if (
          error?.response?.status === 403 &&
          error.response.data?.detail?.code === "resume_fix_credits_insufficient"
        ) {
          window.dispatchEvent(new CustomEvent("eve:resume-fix-credits-insufficient"));
        }
        return;
      }
      if (credit.remaining_credits != null) {
        window.dispatchEvent(
          new CustomEvent("eve:resume-fix-credits-updated", {
            detail: {
              remainingCredits: credit.remaining_credits,
              creditPhase: credit.credit_phase,
            },
          }),
        );
      }
      const params = new URLSearchParams({
        candidate_id: candidateId,
        recommendation_id: improvementJob.id,
        previous_match_score: String(
          improvementData?.match_score ?? improvementJob.match_score ?? "",
        ),
      });
      if (credit.claim_id) params.set("fix_credit_claim_id", credit.claim_id);
      if (credit.remaining_credits != null)
        params.set("remaining_credits", String(credit.remaining_credits));
      if (credit.credit_phase) params.set("credit_phase", credit.credit_phase);
      if (improvementJob.job_id) params.set("job_id", improvementJob.job_id);
      if (options.selectedSkills?.length)
        params.set("selected_skills", JSON.stringify(options.selectedSkills));
      if (options.sections) params.set("selected_sections", JSON.stringify(options.sections));
      window.location.assign(`/resume-editor?${params.toString()}`);
      setImprovementJob(null);
    },
    [candidateId, improvementData?.match_score, improvementJob],
  );

  const handleNotInterested = React.useCallback(() => {
    if (!detailJob) return;
    setDetailJob(null);
    setPendingDismissJob(detailJob);
  }, [detailJob]);

  const handleConfirmDismiss = React.useCallback(
    async (reason) => {
      if (!pendingDismissJob || dismissing) return;
      setDismissing(true);
      try {
        await onDismissJob?.(pendingDismissJob.id, reason);
        setPendingDismissJob(null);
      } catch {
        // parent handles refresh
      } finally {
        setDismissing(false);
      }
    },
    [pendingDismissJob, dismissing, onDismissJob],
  );

  return (
    <div className="space-y-2" data-testid="tracked-tab-content">
      <NotInterestedReasonModal
        open={Boolean(pendingDismissJob)}
        job={pendingDismissJob}
        busy={dismissing}
        onClose={() => setPendingDismissJob(null)}
        onConfirm={handleConfirmDismiss}
      />
      {applicationFollowUpModal}
      <ImproveMatchModal
        job={improvementJob}
        data={improvementData}
        onClose={() => setImprovementJob(null)}
        onApplyCurrent={() => {
          openApplication(improvementJob);
          setImprovementJob(null);
        }}
        onFixResume={openResumeEditor}
      />
      {detailJob && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/30"
          role="dialog"
          data-testid="tracked-detail-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setDetailJob(null);
          }}
        >
          <button
            type="button"
            aria-label="Close tracked job details"
            className="absolute inset-0"
            onClick={() => setDetailJob(null)}
          />
          <div className="relative w-full max-w-lg h-[80vh] bg-[#FBFBF9] rounded-2xl overflow-hidden shadow-2xl">
            <JobDetailModal
              job={detailJob}
              onClose={() => setDetailJob(null)}
              onApply={handleApply}
              onNotInterested={handleNotInterested}
              applying={false}
            />
          </div>
        </div>
      )}
      {tracked.length === 0 ? (
        <div className="py-10 text-center">
          <p className="text-[13px] text-[#9A9A98] font-normal">
            You're not tracking any roles yet. Tap "Track" on a job to save it here.
          </p>
        </div>
      ) : (
        tracked.map((job) => (
          <button
            type="button"
            key={job.id}
            data-testid={`tracked-job-card-${job.id}`}
            onClick={() => setDetailJob(job)}
            className="text-left w-full eve-hover-row flex items-center justify-between gap-3 px-3 py-3 -mx-3"
          >
            <div className="flex items-center gap-3 min-w-0">
              {job.logo ? (
                <img src={job.logo} alt={job.company} className="w-9 h-9 rounded-lg object-cover" />
              ) : (
                <div className="w-9 h-9 rounded-lg bg-[#E7E3F0] flex items-center justify-center shrink-0">
                  <span className="text-[12px] font-medium text-[#7B6FB8]">
                    {(job.company || "?")[0].toUpperCase()}
                  </span>
                </div>
              )}
              <div className="min-w-0">
                <p className="text-[13px] font-medium text-[#1F1F1F] truncate">{job.title}</p>
                <p className="text-[11.5px] text-[#9A9A98] truncate font-normal">
                  {job.company}
                  {job.company && job.location ? " " : ""}
                  {job.location}
                </p>
              </div>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              {job.applied && (
                <span className="text-[11px] font-medium text-[#2E7538] bg-[#E7F2E4] rounded-full px-2 py-1">
                  Applied
                </span>
              )}
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  if (job.applied && !window.confirm("This job is marked as an application. Are you sure you want to untrack this application?")) {
                    return;
                  }
                  onTrack(job.id);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.stopPropagation();
                    if (job.applied && !window.confirm("This job is marked as an application. Are you sure you want to untrack this application?")) {
                      return;
                    }
                    onTrack(job.id);
                  }
                }}
                className="text-[11.5px] font-normal text-[#4A4A48] hover:text-[#1F1F1F] underline underline-offset-2"
              >
                Untrack
              </button>
            </div>
          </button>
        ))
      )}
    </div>
  );
}

function DocumentsTab({
  documents,
  docsLoading,
  candidateId,
  candidateToken,
  onResumeReplaced,
  onCertUploaded,
  onCertReplaced,
  onResumeDeleted,
  onCertDeleted,
}) {
  const resumeInputRef = React.useRef(null);
  const certInputRef = React.useRef(null);
  const certReplaceRefs = React.useRef({});
  const [busy, setBusy] = React.useState(false);
  const [deleteError, setDeleteError] = React.useState(null);
  const [confirmDelete, setConfirmDelete] = React.useState(null); // { type: 'resume' } | { type: 'cert', id, filename }
  const getSessionToken = React.useCallback(
    () => candidateToken || loadOnboardingState().candidateToken || null,
    [candidateToken],
  );

  const authHeaders = candidateToken ? { Authorization: `Bearer ${candidateToken}` } : {};
  const postDocument = (path, formData) =>
    candidateToken
      ? axios.post(`${API}${path}`, formData, { headers: authHeaders })
      : axios.post(`${API}${path}`, formData);

  const openDocument = (event, path) => {
    event.preventDefault();
    setDeleteError(null);
    const sessionToken = getSessionToken();
    const viewWindowName = `eve-document-${Date.now()}`;
    const documentWindow = window.open("", viewWindowName);
    if (documentWindow) documentWindow.opener = null;
    if (!documentWindow) {
      documentWindow?.close();
      setDeleteError("Please allow pop-ups to view this document.");
      return;
    }
    // Submit to the real file endpoint so the browser renders its FileResponse
    // in a new tab. The session token is form data, never part of the URL.
    const form = document.createElement("form");
    form.method = "post";
    form.action = `${API}${path}`;
    form.target = viewWindowName;
    form.style.display = "none";
    if (sessionToken) {
      const tokenField = document.createElement("input");
      tokenField.type = "hidden";
      tokenField.name = "candidate_token";
      tokenField.value = sessionToken;
      form.appendChild(tokenField);
    }
    document.body.appendChild(form);
    form.submit();
    form.remove();
  };

  const openCertificate = async (event, certId) => {
    event.preventDefault();
    const certificateWindow = window.open("about:blank", "eve-certificate-viewer");
    if (!certificateWindow) {
      setDeleteError("Please allow pop-ups to view the certificate.");
      return;
    }
    try {
      const response = await axios.get(`${API}/candidate/${candidateId}/certificates/${certId}/view`, {
        responseType: "blob",
        headers: candidateToken ? { Authorization: `Bearer ${candidateToken}` } : {},
        validateStatus: (status) => status >= 200 && status < 300,
      });
      const contentType = response.headers?.["content-type"] || response.data?.type;
      if (!contentType?.toLowerCase().startsWith("application/pdf") && !contentType?.toLowerCase().startsWith("image/")) {
        throw new Error("Certificate response was not viewable.");
      }
      const objectUrl = URL.createObjectURL(new Blob([response.data], { type: contentType }));
      certificateWindow.location.href = objectUrl;
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
    } catch {
      certificateWindow.close();
      setDeleteError("We couldn't open the certificate. Please try again.");
    }
  };

  const handleResumeReplace = async (file) => {
    if (!file || !candidateId) return;
    if (!REPLACEMENT_MIMES.has(file.type)) {
      setDeleteError("Unsupported file format. Please upload a PDF, DOC, or DOCX file.");
      return;
    }
    setBusy(true);
    try {
      const arrayBuffer = await file.arrayBuffer();
      const hashBuffer = await crypto.subtle.digest("SHA-256", arrayBuffer);
      const fingerprint = Array.from(new Uint8Array(hashBuffer))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
      if (documents.resume?.fingerprint && documents.resume.fingerprint === fingerprint) {
        setDeleteError("Duplicate Upload");
        return;
      }
      const fd = new FormData();
      fd.append("file", file);
      const res = await postDocument(`/candidate/${candidateId}/resume/replace`, fd);
      onResumeReplaced(file.name, res.data?.profile ?? null);
    } catch {
      onResumeReplaced(file.name, null);
    } finally {
      setBusy(false);
    }
  };

  const handleCertUpload = async (files) => {
    const selectedFiles = Array.from(files || []).filter(Boolean);
    if (!selectedFiles.length || !candidateId) return;
    setBusy(true);
    try {
      await Promise.all(
        selectedFiles.map(async (file) => {
          const fd = new FormData();
          fd.append("file", file);
          const res = await postDocument(`/candidate/${candidateId}/certificates/upload`, fd);
          onCertUploaded(res.data);
        }),
      );
    } catch {
      // silent
    } finally {
      setBusy(false);
    }
  };

  const handleCertReplace = async (certId, file) => {
    if (!file || !candidateId) return;
    if (!REPLACEMENT_MIMES.has(file.type)) {
      setDeleteError("Unsupported file format. Please upload a PDF, DOC, or DOCX file.");
      return;
    }
    setBusy(true);
    try {
      const fd = new FormData();
      fd.append("file", file);
      await postDocument(`/candidate/${candidateId}/certificates/${certId}/replace`, fd);
      onCertReplaced(certId, file.name);
    } catch {
      // silent
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!confirmDelete || !candidateId) return;
    setBusy(true);
    setDeleteError(null);
    try {
      if (confirmDelete.type === "resume") {
        await axios.delete(`${API}/candidate/${candidateId}/resume`, { headers: authHeaders });
        setConfirmDelete(null);
        onResumeDeleted();
      } else {
        await axios.delete(`${API}/candidate/${candidateId}/certificates/${confirmDelete.id}`, {
          headers: authHeaders,
        });
        setConfirmDelete(null);
        onCertDeleted(confirmDelete.id);
      }
    } catch {
      setDeleteError("Deletion failed. Please try again.");
    } finally {
      setBusy(false);
    }
  };

  if (docsLoading) {
    return <p className="text-[13px] text-[#9A9A98] font-normal">Loading documents…</p>;
  }

  return (
    <div className="space-y-8" data-testid="documents-tab-content">
      {deleteError && !confirmDelete && (
        <p className="text-[12px] text-red-500" role="alert">{deleteError}</p>
      )}
      {/* Confirmation dialog */}
      {confirmDelete && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30">
          <div className="bg-white rounded-2xl shadow-xl px-6 py-5 max-w-sm w-full mx-4">
            <p className="text-[14px] font-medium text-[#1F1F1F] mb-1">Delete document?</p>
            <p className="text-[13px] text-[#4A4A48] mb-4">
              Are you sure you want to delete{" "}
              <span className="font-medium">
                {confirmDelete.type === "resume"
                  ? documents.resume?.filename
                  : confirmDelete.filename}
              </span>
              ?
            </p>
            {deleteError && <p className="text-[12px] text-red-500 mb-3">{deleteError}</p>}
            <div className="flex gap-3">
              <button
                type="button"
                onClick={() => {
                  setConfirmDelete(null);
                  setDeleteError(null);
                }}
                disabled={busy}
                className="flex-1 py-2 rounded-xl bg-black/[0.05] text-[#4A4A48] text-[13px] font-normal hover:bg-black/[0.09] transition-colors disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={handleConfirmDelete}
                disabled={busy}
                className="flex-1 py-2 rounded-xl bg-red-500 text-white text-[13px] font-medium hover:bg-red-600 transition-colors disabled:opacity-50"
              >
                {busy ? "Deleting…" : "Delete"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Resume */}
      <div>
        <h3 className="text-[13px] font-medium text-[#1F1F1F] mb-3">Resume</h3>
        {documents.resume ? (
          <div className="eve-hover-row flex items-center justify-between gap-3 px-3 py-3 -mx-3">
            <a
              href={`${API}/candidate/${candidateId}/resume/view`}
              onClick={(event) => openDocument(event, `/candidate/${candidateId}/resume/view`)}
              target="_blank"
              rel="noreferrer"
              className="text-[13px] font-medium text-[#1F1F1F] truncate hover:underline min-w-0"
            >
              {documents.resume.filename}
            </a>
            <div className="flex items-center gap-2 shrink-0">
              <button
                type="button"
                onClick={(event) => openDocument(event, `/candidate/${candidateId}/resume/view`)}
                className="text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.06] rounded-full px-3 py-1.5 transition-colors"
              >
                View
              </button>
              <input
                ref={resumeInputRef}
                type="file"
                accept={REPLACEMENT_ACCEPT}
                className="hidden"
                onChange={(e) => e.target.files?.[0] && handleResumeReplace(e.target.files[0])}
              />
              <button
                type="button"
                onClick={() => resumeInputRef.current?.click()}
                disabled={busy}
                className="text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.06] rounded-full px-3 py-1.5 transition-colors disabled:opacity-50"
              >
                Replace
              </button>
              <button
                type="button"
                onClick={() => setConfirmDelete({ type: "resume" })}
                disabled={busy}
                className="text-[12px] font-normal text-red-500 bg-red-50 hover:bg-red-100 rounded-full px-3 py-1.5 transition-colors disabled:opacity-50"
              >
                Delete
              </button>
            </div>
          </div>
        ) : (
          <div className="flex items-center gap-3">
            <p className="text-[13px] text-[#9A9A98] font-normal">No resume on file.</p>
            <input
              ref={resumeInputRef}
              type="file"
              accept={REPLACEMENT_ACCEPT}
              className="hidden"
              onChange={(e) => e.target.files?.[0] && handleResumeReplace(e.target.files[0])}
            />
            <button
              type="button"
              data-testid="add-resume-btn"
              onClick={() => resumeInputRef.current?.click()}
              disabled={busy || !candidateId}
              className="text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.06] rounded-full px-3 py-1.5 transition-colors disabled:opacity-50"
            >
              Add Resume
            </button>
          </div>
        )}
      </div>

      {/* Application-specific resumes are generated by Fix My Resume. */}
      <div>
        <h3 className="text-[13px] font-medium text-[#1F1F1F] mb-3">
          Application-specific resumes
        </h3>
        {documents.application_resumes?.length > 0 ? (
          <div className="space-y-1">
            {documents.application_resumes.map((resume) => (
              <div
                key={resume.id}
                className="eve-hover-row flex items-center justify-between gap-3 px-3 py-3 -mx-3"
              >
                <span className="text-[13px] font-medium text-[#1F1F1F] truncate min-w-0">
                  {resume.filename}
                </span>
                <div className="flex shrink-0 items-center gap-2">
                  <a
                  href={`${API}/candidate/${candidateId}/application-resumes/${resume.id}/view`}
                  onClick={(event) =>
                    openDocument(
                      event,
                      `/candidate/${candidateId}/application-resumes/${resume.id}/view`,
                    )
                  }
                  target="_blank"
                  rel="noreferrer"
                  className="shrink-0 text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.06] rounded-full px-3 py-1.5 transition-colors"
                >
                  View
                  </a>
                  <a
                  href={`${API}/candidate/${candidateId}/application-resumes/${resume.id}/view?download=true`}
                  onClick={(event) =>
                    openDocument(
                      event,
                      `/candidate/${candidateId}/application-resumes/${resume.id}/view?download=true`,
                    )
                  }
                  target="_blank"
                  rel="noreferrer"
                  className="shrink-0 text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.06] rounded-full px-3 py-1.5 transition-colors"
                >
                  Download
                  </a>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">
            No application-specific resumes yet.
          </p>
        )}
      </div>

      {/* Certificates */}
      <div>
        <h3 className="text-[13px] font-medium text-[#1F1F1F] mb-3">Certificates</h3>
        {documents.certificates.length > 0 ? (
          <div className="space-y-1">
            {documents.certificates.map((cert) => (
              <div
                key={cert.id}
                className="eve-hover-row flex items-center justify-between gap-3 px-3 py-3 -mx-3"
              >
                <a
                  href={`${API}/candidate/${candidateId}/certificates/${cert.id}/view`}
                  onClick={(event) => openCertificate(event, cert.id)}
                  target="_blank"
                  rel="noreferrer"
                  className="text-[13px] font-medium text-[#1F1F1F] truncate hover:underline min-w-0"
                >
                  {cert.filename}
                </a>
                <div className="flex items-center gap-2 shrink-0">
                  <a
                    href={`${API}/candidate/${candidateId}/certificates/${cert.id}/view`}
                    onClick={(event) => openCertificate(event, cert.id)}
                    target="_blank"
                    rel="noreferrer"
                    className="text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.06] rounded-full px-3 py-1.5 transition-colors"
                  >
                    View
                  </a>
                  <input
                    ref={(el) => {
                      certReplaceRefs.current[cert.id] = el;
                    }}
                    type="file"
                    accept={REPLACEMENT_ACCEPT}
                    className="hidden"
                    onChange={(e) =>
                      e.target.files?.[0] && handleCertReplace(cert.id, e.target.files[0])
                    }
                  />
                  <button
                    type="button"
                    onClick={() => certReplaceRefs.current[cert.id]?.click()}
                    disabled={busy}
                    className="text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.06] rounded-full px-3 py-1.5 transition-colors disabled:opacity-50"
                  >
                    Replace
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      setConfirmDelete({ type: "cert", id: cert.id, filename: cert.filename })
                    }
                    disabled={busy}
                    className="text-[12px] font-normal text-red-500 bg-red-50 hover:bg-red-100 rounded-full px-3 py-1.5 transition-colors disabled:opacity-50"
                  >
                    Delete
                  </button>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-[#9A9A98] font-normal">No certificates uploaded yet.</p>
        )}
        <input
          ref={certInputRef}
          type="file"
          accept=".pdf,.png,.jpg,.jpeg"
          multiple
          data-testid="certificate-file-input"
          className="hidden"
          onChange={(e) => handleCertUpload(e.target.files)}
        />
        <button
          type="button"
          data-testid="add-certificate-btn"
          onClick={() => certInputRef.current?.click()}
          disabled={busy || !candidateId}
          className="mt-3 text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.06] rounded-full px-3 py-1.5 transition-colors disabled:opacity-50"
        >
          + Add certificate
        </button>
      </div>
    </div>
  );
}

function ActivityNotificationCard({ notif, onRead }) {
  const meta = notif.metadata || {};
  const isSlotBooking = notif.activity_type === "interview_slot_booking";
  const isSecondRound = notif.activity_type === "second_round_invite";

  return (
    <div
      data-testid={`activity-notif-${notif.id}`}
      className={`rounded-xl px-4 py-4 eve-hover-row transition-colors ${
        notif.is_read ? "opacity-60" : ""
      }`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex-1 min-w-0">
          <p className="text-[13.5px] font-medium text-[#1F1F1F] truncate">{notif.title}</p>
          {isSlotBooking && (
            <span className="text-[11px] font-medium text-[#7B6FB8] bg-[#F0EEF9] rounded-full px-2 py-0.5 mt-1 inline-block">
              Interview Slot
            </span>
          )}
          {isSecondRound && (
            <span className="text-[11px] font-medium text-[#2E7538] bg-[#E7F2E4] rounded-full px-2 py-0.5 mt-1 inline-block">
              Second Round
            </span>
          )}
        </div>
        {!notif.is_read && (
          <span className="shrink-0 text-[11px] font-medium text-[#C58B3E] bg-[#FDF3E3] rounded-full px-2 py-1">
            New
          </span>
        )}
      </div>
      {notif.description && (
        <p className="text-[12px] text-[#4A4A48] mt-2 leading-relaxed">{notif.description}</p>
      )}
      {isSlotBooking && meta.booking_url && (
        <div className="mt-3">
          <a
            href={meta.booking_url}
            target="_blank"
            rel="noreferrer"
            data-testid={`slot-booking-link-${notif.id}`}
            className="inline-block text-[12.5px] font-medium text-white bg-[#1F1F1F] hover:bg-black rounded-xl px-4 py-2 transition-colors"
          >
            Book your interview slot
          </a>
          {meta.expires_at && (
            <p className="text-[11px] text-[#9A9A98] mt-1.5">
              Expires: {new Date(meta.expires_at).toLocaleString()}
            </p>
          )}
        </div>
      )}
      {isSecondRound && (
        <div className="mt-3 space-y-1">
          {meta.round_name && (
            <p className="text-[12px] text-[#4A4A48]">
              <span className="font-medium">Round:</span> {meta.round_name}
            </p>
          )}
          {meta.scheduled_at && (
            <p className="text-[12px] text-[#4A4A48]">
              <span className="font-medium">Scheduled:</span>{" "}
              {new Date(meta.scheduled_at).toLocaleString()}
            </p>
          )}
          {meta.location && (
            <p className="text-[12px] text-[#4A4A48]">
              <span className="font-medium">Location:</span> {meta.location}
            </p>
          )}
          {meta.meeting_url && (
            <a
              href={meta.meeting_url}
              target="_blank"
              rel="noreferrer"
              data-testid={`second-round-meeting-link-${notif.id}`}
              className="inline-block text-[12px] font-medium text-[#7B6FB8] underline underline-offset-2"
            >
              Join meeting
            </a>
          )}
          {meta.instructions && (
            <p className="text-[12px] text-[#4A4A48] italic">{meta.instructions}</p>
          )}
        </div>
      )}
      {!notif.is_read && (
        <button
          type="button"
          onClick={() => onRead(notif.id)}
          className="mt-3 text-[11.5px] text-[#9A9A98] hover:text-[#4A4A48] underline underline-offset-2"
        >
          Mark as read
        </button>
      )}
    </div>
  );
}

function OpportunitiesTab({ candidateId, onInterested }) {
  const [opps, setOpps] = React.useState(null);
  const [notifications, setNotifications] = React.useState([]);
  const [selected, setSelected] = React.useState(null);
  const [responding, setResponding] = React.useState(false);
  const [error, setError] = React.useState(null);

  const load = React.useCallback(() => {
    if (!candidateId) return;
    axios
      .get(`${API}/candidate/${candidateId}/opportunities`)
      .then((res) => setOpps(res.data))
      .catch(() => setError("Could not load opportunities. Please try again."));
    axios
      .get(`${API}/candidate/${candidateId}/notifications`)
      .then((res) => setNotifications(res.data || []))
      .catch(() => {});
  }, [candidateId]);

  React.useEffect(() => {
    load();
  }, [load]);

  const respond = async (recId, response) => {
    setResponding(true);
    try {
      const res = await axios.post(
        `${API}/candidate/${candidateId}/opportunities/${recId}/respond`,
        { response },
      );
      const updated = res.data.candidate_response ?? response;
      setOpps((prev) =>
        prev.map((o) => (o.id === recId ? { ...o, candidate_response: updated } : o)),
      );
      if (selected?.id === recId) setSelected((s) => ({ ...s, candidate_response: updated }));
      if (response === "interested" && onInterested) onInterested();
    } catch {
      setError("Failed to save your response. Please try again.");
    } finally {
      setResponding(false);
    }
  };

  const handleMarkRead = async (notifId) => {
    try {
      await axios.post(`${API}/candidate/${candidateId}/notifications/${notifId}/read`);
      setNotifications((prev) => prev.map((n) => (n.id === notifId ? { ...n, is_read: true } : n)));
    } catch {
      // silent
    }
  };

  if (error) return <p className="text-[13px] text-red-500">{error}</p>;
  if (opps === null) return <p className="text-[13px] text-[#9A9A98]">Loading…</p>;

  const pending = opps.filter((o) => !o.candidate_response);
  const responded = opps.filter((o) => o.candidate_response);
  const hasActivity = notifications.length > 0;

  if (opps.length === 0 && !hasActivity) {
    return (
      <div className="py-10 text-center">
        <p className="text-[13px] text-[#9A9A98]">No new opportunities yet.</p>
      </div>
    );
  }

  if (selected) {
    const job = selected.job || {};
    const skills = Array.isArray(job.skills)
      ? job.skills.map((s) => (typeof s === "string" ? s : (s?.name ?? ""))).filter(Boolean)
      : [];
    const responded_val = selected.candidate_response;
    return (
      <div className="space-y-5" data-testid="opportunity-detail">
        <button
          type="button"
          onClick={() => setSelected(null)}
          className="text-[12px] text-[#4A4A48] hover:text-[#1F1F1F] underline underline-offset-2"
        >
              ← Back
        </button>
        <div className="space-y-1">
          <h2 className="text-[16px] font-semibold text-[#1F1F1F]">{job.title || "Role"}</h2>
          <p className="text-[13px] text-[#4A4A48]">
            {job.company && <span className="font-medium">{job.company}</span>}
            {job.company && job.location && " "}
            {job.location && <span>{job.location}</span>}
          </p>
        </div>
        {selected.recruiter_message && (
          <div className="bg-[#F4F4F2] rounded-xl px-4 py-3">
            <p className="text-[12px] text-[#4A4A48] font-normal italic">
              "{selected.recruiter_message}"
            </p>
          </div>
        )}
        {job.description && (
          <div>
            <p className="text-[12px] font-medium text-[#1F1F1F] mb-1">About the role</p>
            <div className="text-[12.5px] text-[#4A4A48] leading-relaxed">
              <JobDescriptionContent source={job.description} />
            </div>
          </div>
        )}
        {job.requirements && (
          <div>
            <p className="text-[12px] font-medium text-[#1F1F1F] mb-1">Requirements</p>
            <div className="text-[12.5px] text-[#4A4A48] leading-relaxed">
              <JobDescriptionContent source={job.requirements} />
            </div>
          </div>
        )}
        {skills.length > 0 && (
          <div>
            <p className="text-[12px] font-medium text-[#1F1F1F] mb-2">Skills</p>
            <div className="flex flex-wrap gap-1.5">
              {skills.map((sk) => (
                <span
                  key={sk}
                  className="bg-black/[0.03] text-[#1F1F1F] text-[12px] px-2.5 py-1 rounded-full"
                >
                  {sk}
                </span>
              ))}
            </div>
          </div>
        )}
        <div className="pt-2">
          {responded_val === "interested" && (
            <p className="text-[13px] font-medium text-[#2E7538]">
              ✓ You expressed interest in this role.
            </p>
          )}
          {responded_val === "not_interested" && (
            <p className="text-[13px] text-[#9A9A98]">You passed on this opportunity.</p>
          )}
          {!responded_val && (
            <div className="flex gap-3">
              <button
                type="button"
                onClick={() => respond(selected.id, "interested")}
                disabled={responding}
                data-testid="opp-interested-btn"
                className="flex-1 py-2.5 rounded-xl bg-[#1F1F1F] text-white text-[13px] font-medium hover:bg-black transition-colors disabled:opacity-50"
              >
                Interested
              </button>
              <button
                type="button"
                onClick={() => respond(selected.id, "not_interested")}
                disabled={responding}
                data-testid="opp-not-interested-btn"
                className="flex-1 py-2.5 rounded-xl bg-black/[0.05] text-[#4A4A48] text-[13px] font-normal hover:bg-black/[0.09] transition-colors disabled:opacity-50"
              >
                Not Interested
              </button>
            </div>
          )}
        </div>
      </div>
    );
  }

  const renderCard = (opp) => {
    const job = opp.job || {};
    const resp = opp.candidate_response;
    return (
      <button
        type="button"
        key={opp.id}
        onClick={() => setSelected(opp)}
        data-testid={`opp-card-${opp.id}`}
        className="text-left w-full rounded-xl px-4 py-4 eve-hover-row transition-colors"
      >
        <div className="flex items-start justify-between gap-2">
          <div className="flex-1 min-w-0">
            <p className="text-[13.5px] font-medium text-[#1F1F1F] truncate">
              {job.title || "Role"}
            </p>
            <p className="text-[12px] text-[#9A9A98] mt-0.5 truncate">
              {job.company}
              {job.company && job.location ? " " : ""}
              {job.location || ""}
            </p>
          </div>
          {!resp && (
            <span className="shrink-0 text-[11px] font-medium text-[#C58B3E] bg-[#FDF3E3] rounded-full px-2 py-1">
              New
            </span>
          )}
          {resp === "interested" && (
            <span className="shrink-0 text-[11px] font-medium text-[#2E7538] bg-[#E7F2E4] rounded-full px-2 py-1">
              Interested
            </span>
          )}
          {resp === "not_interested" && (
            <span className="shrink-0 text-[11px] font-medium text-[#9A9A98] bg-black/[0.04] rounded-full px-2 py-1">
              Passed
            </span>
          )}
        </div>
        <p className="text-[12px] text-[#4A4A48] mt-2 line-clamp-2 leading-relaxed">
          {job.company
            ? `${job.company} is interested in your profile for ${job.title}.`
            : "A recruiter is interested in your profile."}
        </p>
      </button>
    );
  };

  return (
    <div className="space-y-4" data-testid="opportunities-tab-content">
      {pending.length > 0 && (
        <div>
          <p className="text-[11px] font-normal text-[#9A9A98] mb-2">Awaiting your response</p>
          <div className="space-y-1">{pending.map(renderCard)}</div>
        </div>
      )}
      {responded.length > 0 && (
        <div>
          <p className="text-[11px] font-normal text-[#9A9A98] mb-2 mt-4">Responded</p>
          <div className="space-y-1">{responded.map(renderCard)}</div>
        </div>
      )}
      {hasActivity && (
        <div>
          <p className="text-[11px] font-normal text-[#9A9A98] mb-2 mt-4">Updates</p>
          <div className="space-y-1" data-testid="activity-notifications-list">
            {notifications.map((n) => (
              <ActivityNotificationCard key={n.id} notif={n} onRead={handleMarkRead} />
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

const TAB_TITLES = {
  jobs: "New jobs",
  resume: "Latest resume",
  tracked: "Tracked jobs",
  profile: "Profile",
  documents: "Documents",
  opportunities: "Notifications",
};

function _profileDownloadFilename(candidateName) {
  const safeName = (candidateName || "")
    .trim()
    .replace(/\s+/g, "_")
    .replace(/[^A-Za-z0-9._-]/g, "");
  return `${safeName || "candidate_profile"}_profile.pdf`;
}

function _extractFilenameFromContentDisposition(value) {
  if (!value || typeof value !== "string") return null;
  const utf8Match = value.match(/filename\*=UTF-8''([^;]+)/i);
  if (utf8Match?.[1]) return decodeURIComponent(utf8Match[1]);
  const plainMatch = value.match(/filename="?([^"]+)"?/i);
  return plainMatch?.[1] || null;
}

async function downloadProfilePdf(candidateId, candidateName) {
  const response = await axios.get(`${API}/candidate/${candidateId}/profile/download`, {
    responseType: "blob",
  });
  const blob = new Blob([response.data], { type: "application/pdf" });
  const downloadUrl = window.URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = downloadUrl;
  link.download =
    _extractFilenameFromContentDisposition(response.headers?.["content-disposition"]) ||
    _profileDownloadFilename(candidateName);
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.URL.revokeObjectURL(downloadUrl);
}

export default function LivingProfile({
  activeTab,
  userProfile,
  jobs,
  documents,
  docsLoading,
  candidateId,
  candidateToken,
  selectedJob,
  setSelectedJob,
  onTrackJob,
  onDismissJob,
  onToggleOpenToMatches,
  onResumeReplaced,
  onCertUploaded,
  onCertReplaced,
  onResumeDeleted,
  onCertDeleted,
  onInterested,
  onJobViewed,
  onLockedJobClick,
  onPhotoChange,
  onProfileUpdated,
  profileNavigationRequest,
  matchingJobsTotal = jobs.length,
  recommendationFreshness,
}) {
  const profileContentRef = React.useRef(null);
  const [highlightedSections, setHighlightedSections] = React.useState([]);
  const [highlights, setHighlights] = React.useState([]);
  const [quietSections, setQuietSections] = React.useState([]);
  const highlightTimeoutRef = React.useRef(null);
  const [pdfGenerating, setPdfGenerating] = React.useState(false);

  React.useEffect(() => {
    const sections = profileNavigationRequest?.sections || [];
    if (!sections.length || activeTab !== "profile") return undefined;
    const frame = window.requestAnimationFrame(() => {
      const container = profileContentRef.current;
      if (!container) return;
      const targets = sections
        .map((id) => document.getElementById(id))
        .filter((target) => target && container.contains(target))
        .filter(Boolean);
      if (!targets.length) return;
      setHighlightedSections(sections);
      setHighlights(profileNavigationRequest?.highlights || []);
      setQuietSections(profileNavigationRequest?.quietSections || []);
      const containerRect = container.getBoundingClientRect();
      const targetRect = targets[0].getBoundingClientRect();
      const visible = targetRect.top >= containerRect.top && targetRect.bottom <= containerRect.bottom;
      if (!visible) {
        const targetTop = container.scrollTop + targetRect.top - containerRect.top;
        const centeredTop = targetTop - (container.clientHeight - targets[0].offsetHeight) / 2;
        const nextScrollTop = Math.max(0, centeredTop);
        // Set scrollTop explicitly so the Profile panel, rather than the page,
        // is the owner of the navigation. scrollTo adds smooth motion when the
        // browser supports it; the assignment also makes the behavior testable
        // in JSDOM and resilient when scrollTo is unavailable.
        container.scrollTop = nextScrollTop;
        if (typeof container.scrollTo === "function") {
          container.scrollTo({ top: nextScrollTop, behavior: "smooth" });
        }
      }
      window.clearTimeout(highlightTimeoutRef.current);
      // Chat edits stay marked longer so the candidate can find what changed.
      const duration = Number(profileNavigationRequest?.durationMs) || 3000;
      highlightTimeoutRef.current = window.setTimeout(() => {
        setHighlightedSections([]);
        setHighlights([]);
        setQuietSections([]);
      }, duration);
    });
    return () => window.cancelAnimationFrame(frame);
  }, [activeTab, profileNavigationRequest]);

  React.useEffect(() => () => window.clearTimeout(highlightTimeoutRef.current), []);

  const handleDownloadPdf = async () => {
    if (pdfGenerating) return;
    setPdfGenerating(true);
    try {
      await downloadProfilePdf(
        candidateId || userProfile.candidate_id || userProfile.candidateId || userProfile.id,
        userProfile.name,
      );
    } finally {
      setPdfGenerating(false);
    }
  };

  return (
    <aside
      data-testid="right-living-profile"
      className="h-full w-full flex flex-col bg-[#FDFDFC] overflow-hidden"
    >
      {/* Sticky header */}
      <div className="flex items-center justify-between px-8 pt-6 pb-4 shrink-0">
        <div className="flex items-center gap-2">
          <h1 className="text-[16px] font-medium text-[#1F1F1F] tracking-tight">
            {TAB_TITLES[activeTab] || "Profile"}
          </h1>
          <Info className="w-3.5 h-3.5 text-[#B5B5B3]" strokeWidth={1.5} />
        </div>
        <div className="flex items-center gap-3">
          {activeTab === "profile" && (
            <button
              type="button"
              onClick={handleDownloadPdf}
              disabled={pdfGenerating}
              data-testid="download-profile-pdf-btn"
              className="flex items-center gap-1.5 text-[12px] font-normal text-[#4A4A48] bg-black/[0.03] hover:bg-black/[0.07] rounded-full px-3 py-1.5 transition-colors disabled:opacity-50"
              title="Download profile as PDF"
            >
              <Download className="w-3.5 h-3.5" strokeWidth={1.75} />
              {pdfGenerating ? "Generating…" : "Download PDF"}
            </button>
          )}
          <ProfileStrengthBar percent={userProfile.strengthPercent} />
          {userProfile.recommendation_readiness &&
            !(userProfile.recommendation_readiness.level === "high" && userProfile.strengthPercent < 90) && (
            <span
              data-testid="recommendation-readiness-badge"
              className={`text-[10px] font-medium px-2 py-0.5 rounded-full ml-2 ${
                userProfile.recommendation_readiness.level === "high"
                  ? "bg-[#D4EDDA] text-[#2E7538]"
                  : userProfile.recommendation_readiness.level === "medium"
                    ? "bg-[#FFF3CD] text-[#856404]"
                    : "bg-[#F8D7DA] text-[#721C24]"
              }`}
            >
              {userProfile.recommendation_readiness.level === "high"
                ? "Ready for recommendations"
                : userProfile.recommendation_readiness.level === "medium"
                  ? "Partial match confidence"
                  : "Building match confidence"}
            </span>
          )}
        </div>
      </div>

      {/* Scrollable content */}
      <div ref={profileContentRef} className="flex-1 overflow-y-auto eve-scroll px-8 pb-10">
        <div className="w-full">
          {activeTab === "profile" && (
            <ProfileTab
              user={userProfile}
              candidateId={candidateId}
              onToggleOpenToMatches={onToggleOpenToMatches}
              onPhotoChange={onPhotoChange}
              onProfileUpdated={onProfileUpdated}
              highlightedSections={highlightedSections}
              highlights={highlights}
              quietSections={quietSections}
            />
          )}
          {activeTab === "jobs" && (
            <JobsTab
              jobs={jobs}
              matchingJobsTotal={matchingJobsTotal}
              recommendationFreshness={recommendationFreshness}
              onTrack={onTrackJob}
              onDismiss={onDismissJob}
              selectedJob={selectedJob}
              setSelectedJob={setSelectedJob}
              candidateId={candidateId}
              candidateToken={candidateToken}
              onJobViewed={onJobViewed}
              onLockedJobClick={onLockedJobClick}
              onApplied={onInterested}
            />
          )}
          {activeTab === "tracked" && (
            <TrackedTab
              jobs={jobs}
              onTrack={onTrackJob}
              onDismissJob={onDismissJob}
              candidateId={candidateId}
              onApplied={onInterested}
            />
          )}
          {activeTab === "documents" && (
            <DocumentsTab
              documents={documents}
              docsLoading={docsLoading}
              candidateId={candidateId}
              candidateToken={candidateToken}
              onResumeReplaced={onResumeReplaced}
              onCertUploaded={onCertUploaded}
              onCertReplaced={onCertReplaced}
              onResumeDeleted={onResumeDeleted}
              onCertDeleted={onCertDeleted}
            />
          )}
          {activeTab === "opportunities" && (
            <OpportunitiesTab candidateId={candidateId} onInterested={onInterested} />
          )}
        </div>
      </div>
    </aside>
  );
}

function _ResumeContextTab({ resume, docsLoading }) {
  if (docsLoading) {
    return (
      <p className="text-[13px] text-[#9A9A98]" data-testid="resume-context-loading">
        Loading resume…
      </p>
    );
  }

  if (!resume) {
    return (
      <div className="py-10 text-center" data-testid="resume-context-empty">
        <p className="text-[13px] text-[#9A9A98]">No resume uploaded yet.</p>
      </div>
    );
  }

  return (
    <section className="space-y-2" data-testid="resume-context">
      <p className="text-[13px] font-medium text-[#1F1F1F]">{resume.filename || "Saved resume"}</p>
      <p className="text-[12px] text-[#9A9A98] leading-relaxed">
        This is the latest resume saved to your profile.
      </p>
    </section>
  );
}
