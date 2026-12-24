import React from "react";
import { repairMojibake } from "@/lib/textEncoding";
import axios from "axios";
import { Panel, PanelGroup, PanelResizeHandle } from "react-resizable-panels";
import { toast } from "sonner";
import { Bell } from "lucide-react";

import Sidebar from "../components/Sidebar";
import ChatHub from "../components/ChatHub";
import AddExperienceForm from "../components/AddExperienceForm";
import LivingProfile, { JobsTab } from "../components/LivingProfile";
import EarlierMatches from "../components/EarlierMatches";
import { useJobLinkPrompt } from "../components/JobLinkPrompt";
import BillingPage from "../components/BillingPage";
import CandidateSettingsModal from "../components/CandidateSettingsModal";
import {
  isVoiceIntakeCompleteStatus,
  loadOnboardingState,
  saveOnboardingState,
  clearOnboardingState,
} from "../lib/onboardingStorage";
import { hydrateProfileStrength } from "../lib/profileStrength";
import { mergeProfilesForDisplay, normalizeProfileForDisplay } from "../lib/profileNormalization";
import { useNavigate, useSearchParams } from "react-router-dom";
import VoiceIntake from "../components/onboarding/VoiceIntake";
import { getVoiceIntakeCenterView } from "../lib/voiceIntakeRouting";
import { API, BACKEND_URL } from "../lib/apiConfig";
import { profileRolesOpen, waitForProfileRefresh } from "../lib/eveAi";

const JOBS_VISIBILITY_DEBUG =
  import.meta.env.DEV || import.meta.env.VITE_DEBUG_JOBS_VISIBILITY === "true";

export { getVoiceIntakeCenterView };

// Keep PDF.js out of Dashboard's initial dependency graph. The shared promise
// also prevents multiple previews mounting at once from loading the library
// and worker more than once.
let pdfJsPromise;
function loadPdfJs() {
  if (!pdfJsPromise) {
    pdfJsPromise = Promise.all([
      import("pdfjs-dist/build/pdf"),
      import("pdfjs-dist/build/pdf.worker.entry"),
    ]).then(([pdfModule, workerModule]) => {
      const pdfjsLib = pdfModule.default || pdfModule;
      const pdfWorker = workerModule.default || workerModule;
      pdfjsLib.GlobalWorkerOptions.workerSrc = pdfWorker;
      return pdfjsLib;
    });
  }
  return pdfJsPromise;
}

function buildFallbackProfile(isOpenToMatches = true) {
  return {
    candidate_id: null,
    candidateId: null,
    avatar: null,
    isOpenToMatches,
    strength: "Building",
    strengthPercent: 0,
    name: "",
    email: "",
    phone: "",
    headline: "",
    location: "",
    bio: "",
    experience: [],
    education: [],
    keySkills: [],
    experience_years: null,
    availability: "",
    salary_expectation: "",
    preferred_roles: [],
    certifications: [],
    additional_information: "",
    voice_intake_resume: null,
  };
}

function hydrateDisplayProfile(profile) {
  return hydrateProfileStrength(normalizeProfileForDisplay(profile));
}

function profilesAreEqual(left, right) {
  return JSON.stringify(left) === JSON.stringify(right);
}

function mergeProfileUpdatesForDisplay(currentProfile, updates) {
  if (!updates || typeof updates !== "object") return currentProfile;

  const merged = hydrateDisplayProfile(
    mergeProfilesForDisplay(currentProfile, updates)
  );

  return profilesAreEqual(currentProfile, merged) ? currentProfile : merged;
}

const PROFILE_UPDATE_SECTION_BY_FIELD = {
  name: "profile-summary", headline: "profile-summary", current_role: "profile-summary",
  location: "profile-summary", experience_years: "profile-summary", availability: "profile-summary",
  salary_expectation: "profile-summary", bio: "profile-summary", summary: "profile-summary",
  work_experience: "profile-work-experience", education: "profile-education", skills: "profile-skills",
  certifications: "profile-certifications", preferred_roles: "profile-preferred-roles",
  preferred_locations: "profile-preferred-roles", employment_types: "profile-employment-types",
  willing_to_relocate: "profile-relocation", additional_information: "profile-additional-information",
  hobbies: "profile-additional-information",
};

// How long a chat edit stays marked on the profile.
const PROFILE_EDIT_HIGHLIGHT_MS = 8000;
// Profile sections whose changes can alter job matching.
const MATCHING_PROFILE_SECTIONS = new Set([
  "profile-summary", "profile-work-experience", "profile-skills",
  "profile-preferred-roles", "profile-employment-types", "profile-relocation",
]);
// Freshness polling: backoff from 5s to 60s, give up after 5 minutes.
const JOBS_POLL_INITIAL_MS = 5000;
const JOBS_POLL_MAX_MS = 60000;
const JOBS_POLL_GIVE_UP_MS = 300000;
// How often the live progress of a chat turn is polled.
const CHAT_PROGRESS_POLL_MS = 500;
// When Eve's search for fresh matches outlasts the chat reply, reload New
// jobs after it should have finished.
const JOBS_RELOAD_AFTER_SEARCH_MS = [45000, 90000];
// After this long with no new chat message, Eve checks in on their progress.
const CHECK_IN_AFTER_MS = 30 * 60 * 1000;
// Stages during which a profile edit is being written: the turn can't be
// paused then, because the change would land without the candidate knowing.
const CHAT_EDIT_LOCKED_STAGES = new Set(["found", "saving", "verifying", "confirming", "showing"]);

function profileUpdateSections(updates) {
  if (!updates || typeof updates !== "object") return [];
  const sections = Object.keys(updates).map((field) => PROFILE_UPDATE_SECTION_BY_FIELD[field]).filter(Boolean);
  (updates.profile_record_replacements || []).forEach((replacement) => {
    const section = replacement?.section === "Education" ? "profile-education" : replacement?.section === "Work Experience" ? "profile-work-experience" : null;
    if (section) sections.push(section);
  });
  return [...new Set(sections)];
}

function profileContainsUpdates(profile, updates) {
  if (!profile || !updates || typeof updates !== "object") return false;
  const equal = (left, right) => JSON.stringify(left) === JSON.stringify(right);
  return Object.entries(updates).every(([field, expected]) => {
    if (field === "profile_deletions" || expected == null) return true;
    if (field === "profile_record_replacements") {
      return expected.every((replacement) => {
        const records = replacement?.section === "Education" ? profile.education : profile.experience;
        return (replacement?.record_indexes || []).every((index) => {
          const record = records?.[index];
          const savedText = JSON.stringify(record || {}).toLowerCase();
          return record && savedText.includes(String(replacement.new || "").toLowerCase());
        });
      });
    }
    const actual = profile[field]
      ?? (field === "skills" ? profile.keySkills : undefined)
      ?? (field === "work_experience" ? profile.experience : undefined);
    if (Array.isArray(expected)) return expected.every((item) => actual?.some((value) => equal(value, item)));
    return equal(actual, expected) || String(actual ?? "").toLowerCase() === String(expected).toLowerCase();
  });
}

function ResizeHandle({ testId, subtle = false }) {
  return (
    <PanelResizeHandle
      data-testid={testId}
      className="group relative w-[6px] shrink-0 bg-transparent"
    >
      <div
        className={`absolute inset-y-0 left-1/2 -translate-x-1/2 w-px transition-colors ${
          subtle
            ? "bg-transparent group-hover:bg-black/[0.06] group-data-[resize-handle-active]:bg-black/[0.14]"
            : "bg-black/[0.05] group-hover:bg-black/[0.15] group-data-[resize-handle-active]:bg-black/[0.28]"
        }`}
      />
    </PanelResizeHandle>
  );
}

function ResumePagePreview({ previewUrl, onError }) {
  const pagesRef = React.useRef(null);

  React.useEffect(() => {
    const lifecycle = { cancelled: false, loadingTask: null };
    const abortController = new AbortController();
    const renderPages = async () => {
      try {
        const pdfjsLib = await loadPdfJs();
        if (lifecycle.cancelled) return;
        const response = await fetch(previewUrl, { signal: abortController.signal });
        const data = await response.arrayBuffer();
        if (lifecycle.cancelled) return;
        lifecycle.loadingTask = pdfjsLib.getDocument({ data });
        if (lifecycle.cancelled) {
          lifecycle.loadingTask.destroy();
          return;
        }
        const pdf = await lifecycle.loadingTask.promise;

        for (let pageNumber = 1; pageNumber <= pdf.numPages; pageNumber += 1) {
          if (lifecycle.cancelled) return;
          const page = await pdf.getPage(pageNumber);
          if (lifecycle.cancelled) return;
          const viewport = page.getViewport({ scale: 1.5 });
          const canvas = document.createElement("canvas");
          canvas.width = Math.ceil(viewport.width);
          canvas.height = Math.ceil(viewport.height);
          canvas.className = "block h-auto w-full";
          canvas.setAttribute("data-testid", "resume-preview-page");
          canvas.setAttribute("aria-label", `Resume page ${pageNumber}`);
          pagesRef.current?.appendChild(canvas);
          const context = canvas.getContext("2d");
          await page.render({ canvasContext: context, viewport }).promise;
          if (lifecycle.cancelled) canvas.remove();
        }
      } catch (error) {
        if (!lifecycle.cancelled && error?.name !== "AbortError") onError();
      }
    };
    renderPages();

    return () => {
      lifecycle.cancelled = true;
      abortController.abort();
      lifecycle.loadingTask?.destroy();
    };
  }, [onError, previewUrl]);

  return <div data-testid="resume-inline-preview" className="h-full w-full overflow-y-auto eve-scroll"><div ref={pagesRef} className="flex w-full flex-col" /></div>;
}

function ResumeContextPanel({ candidateId, candidateToken, documents, docsLoading }) {
  const resume = documents?.resume;
  const [previewUrl, setPreviewUrl] = React.useState(null);
  const [previewError, setPreviewError] = React.useState(false);
  const handlePreviewError = React.useCallback(() => setPreviewError(true), []);

  React.useEffect(() => {
    let objectUrl = null;
    let active = true;
    setPreviewUrl(null);
    setPreviewError(false);
    if (!candidateId || !resume) return undefined;

    axios.get(`${API}/candidate/${candidateId}/resume/view`, {
      responseType: "blob",
      headers: candidateToken ? { Authorization: `Bearer ${candidateToken}` } : {},
    }).then(({ data }) => {
      if (!active || !data || data.type && data.type !== "application/pdf") {
        if (active) setPreviewError(true);
        return;
      }
      objectUrl = URL.createObjectURL(data);
      if (active) setPreviewUrl(objectUrl);
    }).catch(() => {
      if (active) setPreviewError(true);
    });

    return () => {
      active = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [candidateId, candidateToken, resume]);

  return (
    <aside data-testid="right-resume-context" className="h-full overflow-hidden bg-[#FDFDFC]">
      {docsLoading ? (
        <p data-testid="resume-preview-loading" className="p-6 text-[13px] text-[#777571]">Loading resume preview…</p>
      ) : resume ? (
        <div className="h-full w-full">
          {previewUrl ? <ResumePagePreview previewUrl={previewUrl} onError={handlePreviewError} /> : previewError ? (
            <div data-testid="resume-preview-fallback" className="p-6 text-[13px] leading-6 text-[#777571]">This resume can’t be previewed here.</div>
          ) : <p data-testid="resume-preview-loading" className="p-6 text-[13px] text-[#777571]">Loading resume preview…</p>}
        </div>
      ) : (
        <p data-testid="resume-context-empty" className="p-6 text-[13px] leading-6 text-[#777571]">
          No resume has been uploaded yet.
        </p>
      )}
    </aside>
  );
}

function SectionContextPanel({ tab, selectedJob, documents, opportunitiesCount, candidateId, candidateToken }) {
  const [resumeViewError, setResumeViewError] = React.useState(null);

  const openResume = async () => {
    setResumeViewError(null);
    const resumeWindow = window.open("about:blank", "eve-resume-viewer");
    if (!resumeWindow) {
      setResumeViewError("Please allow pop-ups to view your resume.");
      return;
    }
    try {
      const response = await axios.get(`${API}/candidate/${candidateId}/resume/view`, {
        responseType: "blob",
        headers: candidateToken ? { Authorization: `Bearer ${candidateToken}` } : {},
        validateStatus: (status) => status >= 200 && status < 300,
      });
      const contentType = response.headers?.["content-type"] || response.data?.type;
      if (!contentType?.toLowerCase().includes("application/pdf")) {
        throw new Error("Resume response was not a PDF.");
      }
      const pdfUrl = URL.createObjectURL(new Blob([response.data], { type: "application/pdf" }));
      resumeWindow.location.href = pdfUrl;
      window.setTimeout(() => URL.revokeObjectURL(pdfUrl), 60_000);
    } catch {
      resumeWindow.close();
      setResumeViewError("We couldn't open your resume. Please try again.");
    }
  };

  const content = tab === "tracked"
    ? { heading: "Tracked job details", body: selectedJob ? `${selectedJob.title || "Job"}${selectedJob.company ? ` at ${selectedJob.company}` : ""}` : "Select a tracked job to see its details." }
    : tab === "documents"
      ? { heading: "Document summary", body: documents?.resume ? `Current resume: ${documents.resume.filename}` : "No resume has been uploaded yet." }
      : { heading: "Notifications", body: opportunitiesCount ? `${opportunitiesCount} notification${opportunitiesCount === 1 ? "" : "s"} available.` : "You’re all caught up." };
  return <aside data-testid={`right-${tab}-context`} className="h-full overflow-y-auto eve-scroll bg-[#FDFDFC] px-8 py-6">
    <p className="text-[12px] font-semibold uppercase tracking-[.12em] text-[#7B6FB8]">Context</p>
    <h2 className="mt-1 text-[16px] font-medium text-[#1F1F1F]">{content.heading}</h2>
    {tab === "tracked" && (
      <p className="mt-2 max-w-sm text-[12.5px] leading-5 text-[#777571]">
        All the jobs you&apos;ve tracked or applied to will appear here. Select a job to view its details and keep track of your applications.
      </p>
    )}
    {tab === "documents" && documents?.resume ? (
      <div className="mt-5 flex items-center justify-between gap-3 rounded-xl border border-black/[0.07] bg-white p-4 text-[13px] leading-6 text-[#777571]">
        <span className="min-w-0 truncate">Current resume: {documents.resume.filename}</span>
        <button
          type="button"
          onClick={openResume}
          className="shrink-0 rounded-full bg-black/[0.03] px-3 py-1.5 text-[12px] font-normal text-[#4A4A48] transition-colors hover:bg-black/[0.06]"
        >
          View
        </button>
      </div>
    ) : (
      <p className="mt-5 rounded-xl border border-black/[0.07] bg-white p-4 text-[13px] leading-6 text-[#777571]">{content.body}</p>
    )}
    {resumeViewError && tab === "documents" && <p className="mt-3 text-[12px] text-red-500" role="alert">{resumeViewError}</p>}
  </aside>;
}

function Dashboard() {
  const navigate = useNavigate();
  const stored = React.useMemo(() => loadOnboardingState(), []);
  const [candidateId, setCandidateId] = React.useState(() => loadOnboardingState().candidateId ?? null);
  const [candidateToken] = React.useState(() => loadOnboardingState().candidateToken ?? null);
  const isOpenToMatches = stored.isOpenToMatches ?? true;
  const [settingsOpen, setSettingsOpen] = React.useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = React.useState(false);
  const leftPanelRef = React.useRef(null);
  const expandedSidebarSizeRef = React.useRef(12);

  const [showWeakProfilePopup, setShowWeakProfilePopup] = React.useState(false);
  const popupShownThisSessionRef = React.useRef(false);

  // Sidebar selection, middle content, and supporting right-panel context are
  // deliberately independent. Sidebar navigation must never select a middle view.
  const [activeSidebarTab, setActiveSidebarTab] = React.useState(() => {
    if (stored.newlyOnboarded) {
      saveOnboardingState({ ...stored, newlyOnboarded: false });
      // Someone who came through a job link lands on that job.
      return stored.applicationContext?.job_id ? "jobs" : "profile";
    }
    const VALID_TABS = ["jobs", "tracked", "profile", "documents", "opportunities", "billing"];
    const persisted = stored.activeTab;
    // Chat/Voice center views always show Profile in the right panel
    const rightPanelTab = (persisted && VALID_TABS.includes(persisted)) ? persisted : "profile";
    return rightPanelTab;
  });
  // The sidebar and the center-view toggle are independent controls. Keep the
  // panel selection explicit so changing one cannot leave content from the
  // other visible in the right panel.
  const [rightPanelTab, setRightPanelTab] = React.useState(() => {
    const VALID_TABS = ["jobs", "tracked", "profile", "documents", "opportunities", "billing"];
    return VALID_TABS.includes(stored.activeTab) ? stored.activeTab : "profile";
  });

  const setActiveTabPersisted = React.useCallback((tab) => {
    setActiveSidebarTab(tab);
    saveOnboardingState({ ...loadOnboardingState(), activeTab: tab });
  }, []);

  const [userProfile, setUserProfile] = React.useState(() =>
    hydrateDisplayProfile(buildFallbackProfile(isOpenToMatches))
  );
  // Locked on first non-empty profile load; never updated by resume replacement.
  const footerIdentityRef = React.useRef({ name: "", email: "" });
  const [footerIdentity, setFooterIdentity] = React.useState({ name: "", email: "" });
  const voiceIntakeResume = userProfile.voice_intake_resume;
  const voiceIntakeCurrentQuestion = voiceIntakeResume?.current_question || "";
  const voiceIntakeInProgress =
    voiceIntakeResume?.status === "in_progress" &&
    Boolean(voiceIntakeResume?.has_open_question) &&
    Boolean(voiceIntakeCurrentQuestion);
  const voiceIntakeCompleted = isVoiceIntakeCompleteStatus(voiceIntakeResume?.status);
  const voiceIntakeCenterView = getVoiceIntakeCenterView(voiceIntakeResume);

  // All state declarations up front so effects can reference them
  const [chats, setChats] = React.useState([]);
  const [showExperienceForm, setShowExperienceForm] = React.useState(false);
  const [chatRestored, setChatRestored] = React.useState(false);
  const [openingFailed, setOpeningFailed] = React.useState(false);
  const [inputValue, setInputValue] = React.useState("");
  const [composerFocusToken, setComposerFocusToken] = React.useState(0);
  const [availableJobs, setAvailableJobs] = React.useState([]);
  const [trackedJobs, setTrackedJobs] = React.useState([]);
  const [matchingJobsTotal, setMatchingJobsTotal] = React.useState(0);
  const [trackedJobsCount, setTrackedJobsCount] = React.useState(0);
  const [recommendationFreshness, setRecommendationFreshness] = React.useState(null);
  const [documents, setDocuments] = React.useState({ resume: null, certificates: [], application_resumes: [] });
  const [docsLoading, setDocsLoading] = React.useState(false);
  const [selectedJob, setSelectedJob] = React.useState(null);
  const [sending, setSending] = React.useState(false);
  const [chatError, setChatError] = React.useState(null);
  const [failedChatRequest, setFailedChatRequest] = React.useState(null);
  const [pausedChatRequest, setPausedChatRequest] = React.useState(null);
  const activeChatRequestRef = React.useRef(null);
  const [pendingConfirmation, setPendingConfirmation] = React.useState(null);
  const [confirmationState, setConfirmationState] = React.useState("idle");
  const [jobsLoading, setJobsLoading] = React.useState(true);
  const [jobsError, setJobsError] = React.useState(false);
  const [profileLoadError, setProfileLoadError] = React.useState(false);
  const [showSubscriptionPopup, setShowSubscriptionPopup] = React.useState(false);
  const [showSubscriptionPlanPopup, setShowSubscriptionPlanPopup] = React.useState(false);
  const [paymentStarting, setPaymentStarting] = React.useState(false);
  const [couponCode, setCouponCode] = React.useState("");
  const [couponOffer, setCouponOffer] = React.useState(null);
  const [couponApplying, setCouponApplying] = React.useState(false);
  const [resumeFixCreditBalance, setResumeFixCreditBalance] = React.useState(null);
  const jobsRequestSequenceRef = React.useRef(0);
  const trackingRequestsRef = React.useRef(new Set());
  const [jobsResponseTick, setJobsResponseTick] = React.useState(0);
  const userProfileRef = React.useRef(userProfile);
  userProfileRef.current = userProfile;
  const applicationContext = stored.applicationContext;
  const hasSelectedApplicationJob = Boolean(
    applicationContext &&
    (applicationContext.source === "linkedin" || applicationContext.source === "recruiter_link") &&
    typeof applicationContext.job_id === "string" &&
    applicationContext.job_id.length > 0,
  );

  const [centerView, setCenterView] = React.useState("swipe"); // "swipe" | "chat" | "voice"
  // Tracks whether the user has explicitly chosen a center view (popup, toggle, mic).
  // When true, the auto-routing effect must not override their choice.
  const userChoseCenterViewRef = React.useRef(false);
  // Snapshot of the profile used to start VoiceIntake — always fetched fresh before mounting.
  const [voiceIntakeProfile, setVoiceIntakeProfile] = React.useState(null);
  const [voiceAutoStart, setVoiceAutoStart] = React.useState(null);
  const voiceLaunchInFlightRef = React.useRef(false);
  const [opportunitiesCount, setOpportunitiesCount] = React.useState(0);
  const hasJobsAccess = profileRolesOpen(userProfile);
  // A validated external application context may show its selected job even
  // while ordinary recommendation eligibility is still closed. The backend
  // continues to enforce authentication and candidate-visible job predicates.
  const canShowSelectedJob = hasJobsAccess || hasSelectedApplicationJob;

  // Came through a job link: until they come back from applying and answer
  // whether they want other jobs, New jobs is open and Eve stays quiet. A yes
  // moves the job to Tracked Jobs and Eve greets them; after a cancel she only
  // answers what they write. For everyone else this is idle from the start.
  const jobLink = useJobLinkPrompt(candidateId, (job) => {
    moveJobToTracked(job.id);
    toast.success("Job moved to Tracked Jobs.");
    userChoseCenterViewRef.current = true;
    setCenterView("chat");
    setComposerFocusToken((token) => token + 1);
  }, { closeAtOnce: true });
  const jobLinkPending = jobLink.pending;
  const jobLinkCancelled = jobLink.choice === "cancel";
  const linkedJobId = jobLinkPending ? jobLink.jobId : null;
  const [eveQuiet, setEveQuiet] = React.useState(jobLink.loading);
  // Eve's greeting is being written: the chat shows that she is typing.
  const [eveGreeting, setEveGreeting] = React.useState(false);
  // The profile popup waits for their next visit, and only after a yes.
  const holdWeakProfilePopupRef = React.useRef(false);
  if (jobLinkPending || jobLink.greetingDue || jobLinkCancelled) holdWeakProfilePopupRef.current = true;

  React.useEffect(() => {
    if (!JOBS_VISIBILITY_DEBUG) return;
    console.debug("[jobs-visibility] Dashboard profile loaded", {
      profile_strength_percent: userProfile.profile_strength_percent ?? userProfile.strengthPercent ?? null,
      eve_ai_roles_open: typeof userProfile.eve_ai?.roles_open === "boolean" ? userProfile.eve_ai.roles_open : null,
      profile_strength_detail_roles_open: typeof userProfile.profile_strength_detail?.roles_open === "boolean"
        ? userProfile.profile_strength_detail.roles_open
        : null,
      profile_roles_open: hasJobsAccess,
      voice_intake_status: voiceIntakeResume?.status || null,
      voice_intake_center_view: voiceIntakeCenterView,
      available_jobs_length: availableJobs.length,
      rendered_panel: centerView === "voice"
        ? "VoiceIntake"
        : canShowSelectedJob && centerView === "swipe"
          ? "JobsTab"
          : "ChatHub",
    });
  }, [availableJobs.length, centerView, canShowSelectedJob, userProfile, voiceIntakeCenterView, voiceIntakeResume?.status]);
  const handleSidebarTabChange = React.useCallback((tab) => {
    setActiveTabPersisted(tab);
    setRightPanelTab(tab);
  }, [setActiveTabPersisted]);

  const handleProfileCompletionGuidanceClick = React.useCallback(() => {
    // strengthPercent is hydrated from the latest candidate profile response.
    // Treat an unavailable value as incomplete so it cannot route a candidate
    // away from the place where they can update their profile.
    const profileCompletion = Number(userProfile?.strengthPercent);
    if (!Number.isFinite(profileCompletion) || profileCompletion < 75) {
      handleSidebarTabChange("profile");
      return;
    }

    userChoseCenterViewRef.current = true;
    setActiveTabPersisted("jobs");
    setRightPanelTab("profile");
    setCenterView("chat");
  }, [handleSidebarTabChange, setActiveTabPersisted, userProfile?.strengthPercent]);

  const displayedRightPanelTab = rightPanelTab === "voice" ? "voice" : activeSidebarTab;
  const usesSingleContentPanel = false;

  const toggleSidebar = React.useCallback(() => {
    const leftPanel = leftPanelRef.current;
    if (sidebarCollapsed) {
      leftPanel?.resize(expandedSidebarSizeRef.current);
    } else {
      const currentSize = leftPanel?.getSize();
      if (currentSize && currentSize > 8) expandedSidebarSizeRef.current = currentSize;
      leftPanel?.resize(8);
    }
    setSidebarCollapsed((value) => !value);
  }, [sidebarCollapsed]);

  const refreshResumeFixCredits = React.useCallback(() => {
    if (!candidateId) {
      setResumeFixCreditBalance(null);
      return;
    }
    axios.get(`${API}/candidate/${candidateId}/resume-fix-credits`)
      .then(({ data }) => setResumeFixCreditBalance(data?.is_subscribed || data?.remaining_credits == null ? null : {
        remaining: data.remaining_credits,
        phase: data.credit_phase || "daily",
      }))
      .catch(() => setResumeFixCreditBalance(null));
  }, [candidateId]);

  // Load real profile from PostgreSQL on mount
  React.useEffect(() => {
    if (!candidateId) return;
    axios
      .get(`${API}/candidate/${candidateId}/profile`)
      .then((res) => {
        setProfileLoadError(false);
        const data = res.data;
        const profileCandidateId = data.candidate_id ?? data.candidateId ?? candidateId ?? null;
        if (profileCandidateId && profileCandidateId !== candidateId) {
          setCandidateId(profileCandidateId);
          saveOnboardingState({ ...loadOnboardingState(), candidateId: profileCandidateId });
        }
        const backendProfile = {
          candidate_id: profileCandidateId,
          candidateId: profileCandidateId,
          avatar: data.photo_url ?? null,
          name: data.name ?? "",
          email: data.email ?? "",
          phone: data.phone ?? "",
          headline: data.headline ?? "",
          current_role: data.current_role ?? data.headline ?? "",
          current_company: data.current_company ?? "",
          location: data.location ?? "",
          bio: data.bio ?? "",
          experience: data.experience ?? [],
          education: data.education ?? [],
          keySkills: data.keySkills ?? [],
          experience_years: data.experience_years ?? null,
          availability: data.availability ?? "",
          salary_expectation: data.salary_expectation ?? "",
          preferred_roles: data.preferred_roles ?? [],
          preferred_locations: data.preferred_locations ?? [],
          employment_types: data.employment_types ?? [],
          remote_preference: data.remote_preference ?? "",
          willing_to_relocate: data.willing_to_relocate ?? null,
          certifications: data.certifications ?? [],
          additional_information: data.additional_information ?? "",
          raw_data: data.raw_data ?? {},
          opportunity_type: data.opportunity_type ?? null,
          voice_intake_resume: data.voice_intake_resume ?? null,
          profile_strength_percent: data.profile_strength_percent ?? data.strengthPercent,
          profile_strength_label: data.profile_strength_label ?? data.strength,
          profile_strength_detail: data.profile_strength_detail ?? null,
          recommendation_readiness: data.recommendation_readiness ?? null,
          missing_questions: data.missing_questions ?? [],
          eve_ai: data.eve_ai ?? null,
        };
        setUserProfile((prev) => {
          // The persisted payload is authoritative.  In particular, do not
          // merge onboarding storage here: it can contain an older Bio and
          // profile-strength snapshot than the one Eve just saved.
          const next = hydrateDisplayProfile(normalizeProfileForDisplay({
            ...backendProfile,
            isOpenToMatches: prev.isOpenToMatches,
            voice_intake_resume: data.voice_intake_resume ?? null,
          }));
          return profilesAreEqual(prev, next) ? prev : next;
        });
        if (!footerIdentityRef.current.name && (backendProfile.name || backendProfile.email)) {
          const locked = { name: backendProfile.name || "", email: backendProfile.email || "" };
          footerIdentityRef.current = locked;
          setFooterIdentity(locked);
        }
      })
      .catch(() => {
        setProfileLoadError(true);
        setUserProfile((prev) => buildFallbackProfile(prev.isOpenToMatches));
      });
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [candidateId]); // isOpenToMatches intentionally excluded — toggle state is preserved via prev

  React.useEffect(() => {
    // Backend is the single source of truth for the initial view.
    // Skip if the user has already made an explicit navigation choice.
    if (
      canShowSelectedJob &&
      voiceIntakeCenterView !== null &&
      !userChoseCenterViewRef.current
    ) {
      setCenterView(voiceIntakeCenterView);
      // Jobs for You keeps matching jobs in the middle panel; Chat and Voice
      // both use the candidate Profile as their supporting context.
      setRightPanelTab("profile");
    }
  }, [canShowSelectedJob, voiceIntakeCenterView]);

  React.useEffect(() => {
    if (!canShowSelectedJob && centerView === "swipe") {
      setCenterView("chat");
      setRightPanelTab("profile");
    }
  }, [centerView, canShowSelectedJob]);

  const refreshProfile = React.useCallback(async () => {
    if (!candidateId) return null;
    try {
      const res = await axios.get(`${API}/candidate/${candidateId}/profile`);
      const data = res.data;
      const profileCandidateId = data.candidate_id ?? data.candidateId ?? candidateId ?? null;
      if (profileCandidateId && profileCandidateId !== candidateId) {
        setCandidateId(profileCandidateId);
        saveOnboardingState({ ...loadOnboardingState(), candidateId: profileCandidateId });
      }
      // Use backend data as the authoritative source for all profile fields.
      // List fields (skills, certifications, experience, education, preferred_roles)
      // must NOT be merged with stale prev state — deletions would otherwise be
      // re-added from the old in-memory snapshot.
      let freshProfile;
      setUserProfile((prev) => {
        const backendFirst = {
          ...data,
          candidate_id: profileCandidateId ?? prev.candidate_id ?? prev.candidateId ?? null,
          candidateId: profileCandidateId ?? prev.candidate_id ?? prev.candidateId ?? null,
          avatar: data.photo_url ?? null,
          isOpenToMatches: prev.isOpenToMatches,
          voice_intake_resume: data.voice_intake_resume ?? prev.voice_intake_resume ?? null,
        };
        freshProfile = hydrateDisplayProfile(normalizeProfileForDisplay(backendFirst));
        return profilesAreEqual(prev, freshProfile) ? prev : freshProfile;
      });
      const directFresh = hydrateDisplayProfile(normalizeProfileForDisplay({
        ...data,
        candidate_id: profileCandidateId,
        candidateId: profileCandidateId,
        avatar: data.photo_url ?? null,
        voice_intake_resume: data.voice_intake_resume ?? null,
      }));
      return directFresh;
    } catch (err) {
      console.error("refreshProfile failed");
      return null;
    }
  }, [candidateId]);

  const handlePhotoChange = React.useCallback((url) => {
    setUserProfile((prev) => ({ ...prev, avatar: url }));
    refreshProfile();
  }, [refreshProfile]);

  const handleLogout = React.useCallback(() => {
    clearOnboardingState();
    navigate("/");
  }, [navigate]);

  const handleDeleteSuccess = React.useCallback(() => {
    clearOnboardingState();
    navigate("/");
  }, [navigate]);

  const handleToggleOpenToMatches = React.useCallback(() => {
    setUserProfile((prev) => {
      const next = { ...prev, isOpenToMatches: !prev.isOpenToMatches };
      const s = loadOnboardingState();
      saveOnboardingState({ ...s, isOpenToMatches: next.isOpenToMatches });
      return next;
    });
  }, []);

  const sessionIdRef = React.useRef(null);
  const getChatSessionId = React.useCallback(() => {
    if (sessionIdRef.current) return sessionIdRef.current;
    const storageKey = candidateId ? `eve-chat-session:${candidateId}` : null;
    let storedSessionId = null;
    if (storageKey) {
      try {
        storedSessionId = window.localStorage.getItem(storageKey);
      } catch {
        storedSessionId = null;
      }
    }
    sessionIdRef.current = storedSessionId ||
      `sess-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    if (storageKey && !storedSessionId) {
      try {
        window.localStorage.setItem(storageKey, sessionIdRef.current);
      } catch {
        // The current page remains usable when browser storage is unavailable.
      }
    }
    return sessionIdRef.current;
  }, [candidateId]);

  React.useEffect(() => {
    sessionIdRef.current = null;
  }, [candidateId]);

  const applyRestoredChat = React.useCallback((msgs) => {
    if (!Array.isArray(msgs) || msgs.length === 0) return false;
    setChats(msgs.map((m, i) => ({
      id: `r-${i}`,
      sender: m.role === "user" ? "user" : "eve",
      content: repairMojibake(m.content),
    })));
    setChatRestored(true);
    return true;
  }, []);

  // Eve's messages written after her reply (a search that finished later):
  // the ones not shown yet are added at the end of the chat.
  const showLateEveMessages = React.useCallback(() => {
    if (!candidateId) return;
    axios
      .get(`${API}/candidate/${candidateId}/chat`, {
        params: { session_id: getChatSessionId() },
        __eveSilentError: true,
      })
      .then((res) => {
        const msgs = Array.isArray(res.data?.messages) ? res.data.messages : [];
        setChats((prev) => {
          const shown = new Set(prev.map((chat) => repairMojibake(chat.content)));
          const lastUser = msgs.map((m) => m.role).lastIndexOf("user");
          const late = msgs.slice(lastUser + 1)
            .filter((m) => m.role === "assistant" && !shown.has(repairMojibake(m.content)));
          if (!late.length) return prev;
          return [...prev, ...late.map((m, i) => ({ id: `late-${Date.now()}-${i}`, sender: "eve", content: repairMojibake(m.content), reveal: true }))];
        });
      })
      .catch(() => undefined);
  }, [candidateId, getChatSessionId]);

  // Restore persisted chat history from backend on mount
  React.useEffect(() => {
    if (!candidateId || jobLink.loading) return;
    const chatSessionId = getChatSessionId();
    // Eve reads a new resume or call before she writes, which can take a few
    // seconds: show that she is typing instead of an empty chat.
    let greeting = Boolean(jobLink.greetingDue);
    if (greeting) setEveGreeting(true);
    axios
      .get(`${API}/candidate/${candidateId}/chat`, {
        params: { session_id: chatSessionId },
      })
      .then((res) => {
        const msgs = res.data?.messages;
        if (jobLinkPending || jobLinkCancelled) {
          // Eve does not start the chat; they can still write to her.
          applyRestoredChat(msgs);
          setChatRestored(true);
          return undefined;
        }
        if (applyRestoredChat(msgs)) {
          if (!res.data?.returning_after_break && !res.data?.after_call && !res.data?.after_resume && !jobLink.greetingDue) return undefined;
          // Back after a break, or after a voice call made since the chat
          // started: Eve writes first. Best-effort; the restored conversation
          // stays usable if this fails.
          greeting = true;
          setEveGreeting(true);
          return axios
            .post(`${API}/candidate/${candidateId}/chat/opening`, null, {
              params: { session_id: chatSessionId },
              __eveSilentError: true,
            })
            .then((welcome) => {
              const reply = welcome.data?.reply;
              if (!welcome.data?.created || !reply) return;
              setChats((prev) => [
                ...prev,
                { id: `wb-${Date.now()}`, sender: "eve", content: repairMojibake(reply), reveal: true },
              ]);
            })
            .catch(() => undefined);
        }
        // No conversation yet: Eve writes her own first message from the
        // resume, voice call and profile instead of a fixed questionnaire.
        greeting = true;
        setEveGreeting(true);
        return axios
          .post(`${API}/candidate/${candidateId}/chat/opening`, null, {
            params: { session_id: chatSessionId },
            __eveSilentError: true,
          })
          .then((opening) => {
            const reply = opening.data?.reply;
            if (reply) {
              setChats((prev) => (prev.length === 0 ? [{ id: "msg-1", sender: "eve", content: repairMojibake(reply), reveal: true }] : prev));
              setChatRestored(true);
              return undefined;
            }
            // Another tab may have created the opening first; show it.
            return axios
              .get(`${API}/candidate/${candidateId}/chat`, { params: { session_id: chatSessionId } })
              .then((again) => {
                if (!applyRestoredChat(again.data?.messages)) setOpeningFailed(true);
              });
          })
          .catch(() => setOpeningFailed(true));
      })
      .catch(() => setOpeningFailed(true))
      .finally(() => {
        if (greeting) setEveGreeting(false);
      });
    axios
      .get(`${API}/candidate/${candidateId}/chat/confirmation`, {
        params: { session_id: chatSessionId },
      })
      .then((res) => setPendingConfirmation(res.data || null))
      .catch(() => setPendingConfirmation(null));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [candidateId, getChatSessionId, jobLink.loading]);

  // After a call from the Voice tab, Eve thanks them in the chat and asks one
  // detail still missing; after a replaced resume she says what is new and
  // asks about it. The backend writes each once; best-effort. Resolves to
  // false when the request failed.
  const askEveAboutCall = React.useCallback(() => {
    if (!candidateId) return Promise.resolve(true);
    return axios
      .post(`${API}/candidate/${candidateId}/chat/opening`, null, {
        params: { session_id: getChatSessionId() },
        __eveSilentError: true,
      })
      .then((res) => {
        const reply = res.data?.reply;
        if (!res.data?.created || !reply) return true;
        setChats((prev) => [
          ...prev,
          {
            id: `after-call-${Date.now()}`,
            sender: "eve",
            content: repairMojibake(reply),
            reveal: true,
          },
        ]);
        setChatRestored(true);
        return true;
      })
      .catch(() => false);
  }, [candidateId, getChatSessionId]);

  // The job-link question was answered with a yes (Eve greets them about that
  // job) or the job is gone (her usual message). After a cancel she stays quiet.
  const wasJobLinkPendingRef = React.useRef(false);
  React.useEffect(() => {
    if (jobLink.loading) return;
    if (jobLinkPending) {
      wasJobLinkPendingRef.current = true;
      setActiveTabPersisted("jobs");
      return;
    }
    if (jobLinkCancelled) return;
    if (!wasJobLinkPendingRef.current) {
      setEveQuiet(false);
      return;
    }
    wasJobLinkPendingRef.current = false;
    setEveGreeting(true);
    // One more try, so a failed request does not leave the chat silent until
    // a refresh. Eve writes the message only once either way.
    askEveAboutCall()
      .then((ok) => ok || askEveAboutCall())
      .finally(() => {
        setEveGreeting(false);
        setEveQuiet(false);
      });
  }, [jobLink.loading, jobLinkPending, jobLinkCancelled, askEveAboutCall, setActiveTabPersisted]);

  // The first time matches are in New jobs, Eve says so in the chat. The
  // backend decides whether it is due and never sends it twice; this only
  // asks once per visit, after the conversation has loaded.
  const jobsReadyAskedRef = React.useRef(false);
  // The job they came for is not a match Eve found.
  const matchesCount = availableJobs.filter((job) => !jobLink.jobId || job.job_id !== jobLink.jobId).length;
  React.useEffect(() => {
    if (!candidateId || !chatRestored || eveQuiet || !matchesCount || jobsReadyAskedRef.current) return;
    jobsReadyAskedRef.current = true;
    axios
      .post(`${API}/candidate/${candidateId}/chat/jobs-ready`, null, {
        params: { session_id: getChatSessionId() },
        __eveSilentError: true,
      })
      .then((res) => {
        const reply = res.data?.reply;
        if (!res.data?.created || !reply) return;
        setChats((prev) => [
          ...prev,
          { id: `jobs-ready-${Date.now()}`, sender: "eve", content: repairMojibake(reply), reveal: true },
        ]);
      })
      .catch(() => undefined);
  }, [candidateId, chatRestored, eveQuiet, matchesCount, getChatSessionId]);

  // After half an hour with no new message, Eve drops a note on their
  // progress and asks her next question. Every new message restarts the
  // wait; the backend decides whether a check-in is due and stops after a
  // few unanswered ones.
  const [checkInRound, setCheckInRound] = React.useState(0);
  React.useEffect(() => {
    if (!candidateId || !chatRestored || eveQuiet || sending || !chats.length) return undefined;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      axios
        .post(`${API}/candidate/${candidateId}/chat/check-in`, null, {
          params: { session_id: getChatSessionId() },
          __eveSilentError: true,
        })
        .then((res) => {
          if (cancelled) return;
          const reply = res.data?.reply;
          if (!res.data?.created || !reply) {
            setCheckInRound((round) => round + 1);
            return;
          }
          setChats((prev) => [
            ...prev,
            { id: `check-in-${Date.now()}`, sender: "eve", content: repairMojibake(reply), reveal: true },
          ]);
        })
        .catch(() => {
          if (!cancelled) setCheckInRound((round) => round + 1);
        });
    }, CHECK_IN_AFTER_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [candidateId, chatRestored, eveQuiet, sending, chats.length, checkInRound, getChatSessionId]);

  // Opportunities count
  React.useEffect(() => {
    if (!candidateId || !hasJobsAccess) {
      setOpportunitiesCount(0);
      return;
    }
    const fetchCount = () => {
      const oppPromise = axios
        .get(`${API}/candidate/${candidateId}/opportunities`)
        .then((res) => (res.data || []).filter((o) => !o.candidate_response).length)
        .catch(() => 0);
      const notifPromise = axios
        .get(`${API}/candidate/${candidateId}/notifications`)
        .then((res) => (res.data || []).filter((n) => !n.is_read).length)
        .catch(() => 0);
      Promise.all([oppPromise, notifPromise]).then(([oppCount, notifCount]) => {
        setOpportunitiesCount(oppCount + notifCount);
      });
    };
    fetchCount();
    const interval = setInterval(fetchCount, 30000);
    return () => clearInterval(interval);
  }, [candidateId, hasJobsAccess]);

  // Show weak-profile popup once per session if strength < 75 on first load
  React.useEffect(() => {
    if (popupShownThisSessionRef.current || jobLink.loading || holdWeakProfilePopupRef.current) return;
    if (userProfile.strengthPercent > 0 && userProfile.strengthPercent < 75) {
      popupShownThisSessionRef.current = true;
      const t = setTimeout(() => setShowWeakProfilePopup(true), 800);
      return () => clearTimeout(t);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userProfile.strengthPercent, jobLink.loading]);

  // Load real job recommendations from backend
  const fetchJobs = React.useCallback((requestMore = false, profileOverride = null) => {
    const requestSequence = ++jobsRequestSequenceRef.current;
    setJobsLoading(true);
    const profileForRequest = profileOverride || userProfileRef.current;
    const canAccessJobs = profileRolesOpen(profileForRequest);
    if (!candidateId || (!canAccessJobs && !hasSelectedApplicationJob)) {
      if (JOBS_VISIBILITY_DEBUG) {
        console.debug("[jobs-visibility] fetchJobs returned early", {
          fetch_jobs_returned_early: true,
          profile_roles_open: canAccessJobs,
        });
      }
      setJobsLoading(false);
      return;
    }
    setJobsError(false);
    if (JOBS_VISIBILITY_DEBUG) console.debug("[jobs-visibility] GET jobs request dispatched");
    axios
      .get(`${API}/candidate/${candidateId}/jobs`, { params: {
        ...(requestMore ? { request_more: true } : {}),
        type: profileForRequest?.opportunity_type === "intern" ? "intern" : "jobs",
      }})
      .then((res) => {
        if (requestSequence !== jobsRequestSequenceRef.current) return;
        const nextJobs = Array.isArray(res.data) ? res.data : [];
        const freshnessHeader = Object.entries(res.headers || {}).find(
          ([name]) => name.toLowerCase() === "x-recommendation-freshness",
        );
        const freshness = typeof freshnessHeader?.[1] === "string"
          ? freshnessHeader[1].trim().toLowerCase()
          : null;
        const supportedFreshness = [
          "fresh",
          "stale_refresh_pending",
          "stale_refresh_in_progress",
          "refresh_failed",
          "legacy_unverified",
        ];
        if (JOBS_VISIBILITY_DEBUG) {
          console.debug("[jobs-visibility] GET jobs response", {
            response_count: nextJobs.length,
            available_jobs_length: nextJobs.length,
          });
        }
        setAvailableJobs(nextJobs);
        setRecommendationFreshness(supportedFreshness.includes(freshness) ? freshness : "unavailable");
        const total = Number(res.headers?.["x-total-matching-jobs"]);
        setMatchingJobsTotal(Number.isFinite(total) ? total : nextJobs.length);
        setSelectedJob((prev) => {
          if (!nextJobs.length) return null;
          return nextJobs.find((job) => job.id === prev?.id) || nextJobs[0];
        });
        setJobsLoading(false);
        setJobsResponseTick((tick) => tick + 1);
      })
      .catch((error) => {
        if (requestSequence !== jobsRequestSequenceRef.current) return;
        if (error?.response?.status === 403 && error.response.data?.detail?.code === "daily_job_limit_reached") {
          setShowSubscriptionPopup(true);
          setJobsLoading(false);
          return;
        }
        setJobsError(true);
        setJobsLoading(false);
      });
  }, [candidateId, hasSelectedApplicationJob]);

  React.useEffect(() => {
    const onProfileUpdated = (event) => {
      if (event.origin !== window.location.origin) return;
      if (event.data?.type === "eve:resume-fix-credits-insufficient") {
        setShowSubscriptionPopup(true);
        return;
      }
      if (event.data?.type !== "eve:candidate-profile-updated" || event.data.candidateId !== candidateId) return;
      // Resume Editor persists and re-scores the selected recommendation.
      // Reload both resources so the card and Apply Now gauge use that final
      // backend score, rather than any prior score or calculated delta.
      refreshProfile();
      axios.get(`${API}/candidate/${candidateId}/documents`, {
        headers: candidateToken ? { Authorization: `Bearer ${candidateToken}` } : {},
      }).then((res) => setDocuments(res.data)).catch(() => {});
      fetchJobs();
    };
    window.addEventListener("message", onProfileUpdated);
    return () => window.removeEventListener("message", onProfileUpdated);
  }, [candidateId, candidateToken, fetchJobs, refreshProfile]);

  React.useEffect(() => {
    const showResumeFixSubscription = () => setShowSubscriptionPopup(true);
    window.addEventListener("eve:resume-fix-credits-insufficient", showResumeFixSubscription);
    return () => window.removeEventListener("eve:resume-fix-credits-insufficient", showResumeFixSubscription);
  }, []);

  React.useEffect(() => {
    refreshResumeFixCredits();
    const interval = setInterval(refreshResumeFixCredits, 60000);
    return () => clearInterval(interval);
  }, [refreshResumeFixCredits]);

  React.useEffect(() => {
    const updateResumeFixCredits = (event) => {
      if (event.detail?.remainingCredits != null) {
        setResumeFixCreditBalance((current) => ({
          remaining: event.detail.remainingCredits,
          phase: event.detail.creditPhase || current?.phase || "daily",
        }));
      } else {
        refreshResumeFixCredits();
      }
    };
    window.addEventListener("eve:resume-fix-credits-updated", updateResumeFixCredits);
    return () => window.removeEventListener("eve:resume-fix-credits-updated", updateResumeFixCredits);
  }, [refreshResumeFixCredits]);

  React.useEffect(() => {
    fetchJobs();
  }, [fetchJobs, hasJobsAccess]);

  React.useEffect(() => {
    if (!candidateId) {
      setTrackedJobsCount(0);
      return undefined;
    }

    let cancelled = false;
    axios
      .get(`${API}/candidate/${candidateId}/tracked-jobs`)
      .then((res) => {
        if (!cancelled) {
          const nextTrackedJobs = Array.isArray(res.data) ? res.data : [];
          setTrackedJobs(nextTrackedJobs);
          setTrackedJobsCount(nextTrackedJobs.length);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setTrackedJobs([]);
          setTrackedJobsCount(0);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [candidateId]);

  // Each response (jobsResponseTick) schedules at most one follow-up poll
  // while the backend reports a pending refresh, so a repeated header value
  // keeps polling instead of stalling.
  const jobsPollRef = React.useRef({ delay: JOBS_POLL_INITIAL_MS, startedAt: null });
  React.useEffect(() => {
    const pending = recommendationFreshness === "stale_refresh_pending"
      || recommendationFreshness === "stale_refresh_in_progress";
    const poll = jobsPollRef.current;
    if (!pending || !hasJobsAccess) {
      poll.delay = JOBS_POLL_INITIAL_MS;
      poll.startedAt = null;
      return undefined;
    }
    poll.startedAt ??= Date.now();
    if (Date.now() - poll.startedAt > JOBS_POLL_GIVE_UP_MS) return undefined;
    const delay = poll.delay;
    poll.delay = Math.min(delay * 2, JOBS_POLL_MAX_MS);
    const timer = setTimeout(() => fetchJobs(), delay);
    return () => clearTimeout(timer);
  }, [fetchJobs, hasJobsAccess, recommendationFreshness, jobsResponseTick]);

  const refreshDocuments = React.useCallback(() => {
    if (!candidateId) return Promise.resolve();
    setDocsLoading(true);
    return axios
      .get(`${API}/candidate/${candidateId}/documents`, {
        headers: candidateToken ? { Authorization: `Bearer ${candidateToken}` } : {},
      })
      .then((res) => setDocuments(res.data))
      .catch(() => {})
      .finally(() => setDocsLoading(false));
  }, [candidateId, candidateToken]);

  React.useEffect(() => {
    refreshDocuments();
  }, [refreshDocuments]);

  React.useEffect(() => {
    let ready = false;
    let refreshTimer;
    const processedNotificationIds = new Set();
    const MAX_NOTIFICATION_AGE_MS = 5 * 60 * 1000;
    const scheduleRefresh = () => {
      window.clearTimeout(refreshTimer);
      refreshTimer = window.setTimeout(() => refreshDocuments(), 0);
    };
    const acceptNotification = (payload) => {
      if (!payload || payload.type !== "eve:application-resume-persisted") return false;
      if (payload.candidateId !== candidateId || typeof payload.notificationId !== "string") return false;
      if (!Number.isFinite(payload.timestamp)) return false;
      const age = Date.now() - payload.timestamp;
      if (age < -30_000 || age > MAX_NOTIFICATION_AGE_MS) return false;
      if (processedNotificationIds.has(payload.notificationId)) return false;
      processedNotificationIds.add(payload.notificationId);
      if (processedNotificationIds.size > 32) {
        processedNotificationIds.delete(processedNotificationIds.values().next().value);
      }
      scheduleRefresh();
      return true;
    };
    const refreshOnReturn = () => {
      if (ready && document.visibilityState === "visible") scheduleRefresh();
      ready = true;
    };
    const onMessage = (event) => {
      if (event.origin !== window.location.origin) return;
      acceptNotification(event.data);
    };
    const onStorage = (event) => {
      if (event.key !== "eve:application-resume-persisted" || !event.newValue) return;
      try {
        const payload = JSON.parse(event.newValue);
        acceptNotification(payload);
      } catch {
        // Ignore malformed cross-document notifications.
      }
    };
    const onSameDocumentNotification = (event) => {
      acceptNotification(event.detail);
    };
    const channel = typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("eve-candidate-documents") : null;
    channel?.addEventListener("message", (event) => {
      acceptNotification(event.data);
    });
    window.addEventListener("eve:application-resume-persisted", onSameDocumentNotification);
    window.addEventListener("message", onMessage);
    window.addEventListener("storage", onStorage);
    window.addEventListener("pageshow", refreshOnReturn);
    return () => {
      window.clearTimeout(refreshTimer);
      channel?.close();
      window.removeEventListener("eve:application-resume-persisted", onSameDocumentNotification);
      window.removeEventListener("message", onMessage);
      window.removeEventListener("storage", onStorage);
      window.removeEventListener("pageshow", refreshOnReturn);
    };
  }, [candidateId, refreshDocuments]);

  // Ignore a late response from an older request if a newer chat turn was
  // submitted before it completed. This prevents an old Eve reply being shown
  // under the newest candidate message.
  const latestChatTurnRef = React.useRef(0);
  const chatMessageSequenceRef = React.useRef(0);
  const activeChatAbortControllerRef = React.useRef(null);
  const [profileNavigationRequest, setProfileNavigationRequest] = React.useState(null);
  const [chatProgress, setChatProgress] = React.useState(null);
  const chatEditLocked = sending && CHAT_EDIT_LOCKED_STAGES.has(chatProgress?.stage);

  const profileRefreshSeqRef = React.useRef(0);
  const mountedRef = React.useRef(true);
  React.useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Scroll the profile to an applied chat edit and mark exactly what changed.
  const showProfileEdit = React.useCallback((edit, key = "view") => {
    const sections = Array.isArray(edit?.sections) ? edit.sections : [];
    if (!sections.length) return;
    const changes = Array.isArray(edit.changes) ? edit.changes : [];
    // A change carries the text to mark and, for a role, which role and field
    // (a start date is shown formatted, so it is found by its target).
    const highlights = changes
      .filter((change) => change?.highlight || change?.target)
      .map((change) => ({
        text: change.highlight || "",
        match: change.match || "line",
        target: change.target || null,
      }));
    // Experience edits are marked on the exact line or date, so that section
    // keeps only its "Updated" badge instead of glowing as a whole.
    const experienceChanges = changes.filter((change) => change?.section === "profile-work-experience");
    const quietSections = experienceChanges.length > 0 &&
      experienceChanges.every((change) => change?.highlight || change?.target)
      ? ["profile-work-experience"]
      : [];
    setProfileNavigationRequest({
      sections,
      highlights,
      quietSections,
      durationMs: PROFILE_EDIT_HIGHLIGHT_MS,
      requestId: `${Date.now()}-${key}`,
    });
  }, []);

  // Poll the backend's live stage for this chat turn ("Reading your
  // message…", "Found it: …", "Updating your profile…"). Best-effort: a
  // failed poll only means the generic typing text stays on screen.
  const startChatProgressPolling = React.useCallback((requestId, turnId) => {
    if (!candidateId || !requestId) return () => {};
    let stopped = false;
    let timer = null;
    const poll = async () => {
      if (stopped) return;
      try {
        const { data } = await axios.get(
          `${API}/candidate/${candidateId}/chat/requests/${encodeURIComponent(requestId)}/progress`,
          { params: { session_id: getChatSessionId() }, __eveSilentError: true },
        );
        if (!stopped && turnId === latestChatTurnRef.current && data?.label) {
          setChatProgress({ stage: data.stage, label: data.label });
        }
      } catch {
        // Progress is cosmetic; the chat request itself reports failures.
      }
      if (!stopped) timer = window.setTimeout(poll, CHAT_PROGRESS_POLL_MS);
    };
    timer = window.setTimeout(poll, CHAT_PROGRESS_POLL_MS);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [candidateId, getChatSessionId]);

  const _sendToEve = React.useCallback(async (historyPayload, turnId, requestId) => {
    const abortController = new AbortController();
    activeChatAbortControllerRef.current = abortController;
    activeChatRequestRef.current = { historyPayload, turnId, requestId };
    setPausedChatRequest(null);
    setSending(true);
    setChatProgress(null);
    const stopProgress = startChatProgressPolling(requestId, turnId);
    try {
      const res = await axios.post(`${API}/chat`, {
        messages: historyPayload,
        session_id: getChatSessionId(),
        request_id: requestId,
        candidate_id: candidateId,
      }, { signal: abortController.signal });
      stopProgress();
      if (turnId !== latestChatTurnRef.current) return;
      setChatError(null);
      setFailedChatRequest(null);
      const reply = res?.data?.reply?.trim();
      const profileUpdates = res?.data?.profile_updates;
      // Explicit edits the backend already applied and saved this turn.
      const profileEdits = res?.data?.profile_edits;
      const appliedEdits = Array.isArray(profileEdits?.changes) && profileEdits.changes.length > 0
        ? profileEdits
        : null;
      // "Bring back the original": Eve lists the past edits to pick from.
      const undoChoices = profileEdits?.status === "undo_options" &&
        Array.isArray(profileEdits.undo_options) && profileEdits.undo_options.length > 0
        ? profileEdits
        : null;
      const cardEdit = appliedEdits || undoChoices;
      if (res?.data?.confirmation_status === "pending" && res?.data?.confirmation_id) {
        setPendingConfirmation(res.data.confirmation || {
          id: res.data.confirmation_id,
          status: "pending",
        });
        setConfirmationState("pending");
      }
      const affectedSections = profileUpdateSections(profileUpdates);
      if (profileUpdates && Object.keys(profileUpdates).length > 0) {
        setUserProfile((previous) => {
          const merged = mergeProfileUpdatesForDisplay(previous, profileUpdates);
          const updates = profileUpdates;
          if (!Array.isArray(updates.employment_types) || updates.employment_types.length === 0) {
            return merged;
          }
          return {
            ...merged,
            missing_questions: (merged.missing_questions || []).filter(
              (item) => item?.topic_id !== "employment_types" &&
                !String(item?.question || "").toLowerCase().includes("full-time, part-time, contract, or freelance"),
            ),
          };
        });
      }
      if (reply) {
        setChats((prev) => [
          ...prev,
          {
            id: `e-${Date.now()}-${++chatMessageSequenceRef.current}`,
            sender: "eve",
            content: repairMojibake(reply),
            reveal: true,
            ...(cardEdit ? { profileEdit: cardEdit } : {}),
          },
        ]);
      } else {
        toast.error("Eve didn't respond. Try again?");
      }
      // Eve found fresh matches ("done"), or is still searching ("pending"):
      // reload New jobs now, or when the search should have finished.
      const jobsRefresh = res?.data?.jobs_refresh;
      if (jobsRefresh === "done") {
        fetchJobs();
      } else if (jobsRefresh === "pending") {
        for (const delay of JOBS_RELOAD_AFTER_SEARCH_MS) {
          window.setTimeout(() => {
            if (!mountedRef.current) return;
            fetchJobs();
            // Eve says in the chat what the search found once it is done.
            showLateEveMessages();
          }, delay);
        }
      }
      // Eve's reply is not a profile snapshot. Always reload after a
      // successful turn so the meter, Jobs gate, and profile fields use the
      // profile that was actually persisted by the backend.
      // The profile writer runs in the background after the reply, so poll
      // until the run for this turn (profile_refresh_seq) has finished.
      // An explicit edit keeps the composer locked until the edited profile
      // is on screen; after that, writer polling never blocks the next message.
      if (candidateId) {
        const refreshSeq = Number(res?.data?.profile_refresh_seq) || 0;
        profileRefreshSeqRef.current = refreshSeq;
        if (appliedEdits) {
          // The edit is already committed: show it now rather than after the
          // background profile writer finishes, and point at what changed.
          setChatProgress({ stage: "showing", label: "Showing the change on your profile…" });
          const editedProfile = await refreshProfile();
          if (!mountedRef.current || profileRefreshSeqRef.current !== refreshSeq) return;
          if (editedProfile) {
            showProfileEdit(appliedEdits, turnId);
          } else {
            setChatError("Your change is saved, but the profile couldn't refresh. Reload the page to see it.");
          }
        }
        setChatProgress(null);
        setSending(false);
        const refreshedProfile = await waitForProfileRefresh({
          seq: refreshSeq,
          refresh: refreshProfile,
          isCancelled: () => !mountedRef.current || profileRefreshSeqRef.current !== refreshSeq,
        });
        if (!mountedRef.current || profileRefreshSeqRef.current !== refreshSeq) return;
        const matchingChanged = appliedEdits
          || affectedSections.some((section) => MATCHING_PROFILE_SECTIONS.has(section));
        if (matchingChanged) fetchJobs(false, refreshedProfile);
        if (refreshedProfile && affectedSections.length > 0 && !appliedEdits) {
          setProfileNavigationRequest({ sections: affectedSections, requestId: `${Date.now()}-${turnId}` });
        }
      }
    } catch (err) {
      if (abortController.signal.aborted || err?.code === "ERR_CANCELED") {
        return;
      }
      console.error("chat request failed", err);
      setChatError("Eve could not complete that message. You can retry safely.");
      setFailedChatRequest({ historyPayload, turnId, requestId });
    } finally {
      stopProgress();
      if (activeChatAbortControllerRef.current === abortController) {
        activeChatAbortControllerRef.current = null;
        activeChatRequestRef.current = null;
      }
      if (turnId === latestChatTurnRef.current) {
        setChatProgress(null);
        setSending(false);
      }
    }
  }, [candidateId, fetchJobs, getChatSessionId, refreshProfile, showLateEveMessages, showProfileEdit, startChatProgressPolling]);

  React.useEffect(() => {
    const discussApplicationFeedback = (event) => {
      const { job, reason, note } = event.detail || {};
      if (!job?.id || !reason) return;
      const message = `I did not apply to ${job.title || "this job"}${job.company ? ` at ${job.company}` : ""}. ${reason}.${note ? ` ${note}` : ""} Please use this feedback when suggesting jobs.`;
      userChoseCenterViewRef.current = true;
      setCenterView("chat");
      window.setTimeout(() => { if (mountedRef.current) fetchJobs(); }, 5000);
      if (!chatRestored || sending) {
        setInputValue(message);
        return;
      }
      setChats((previous) => [...previous, {
        id: `u-${Date.now()}-${++chatMessageSequenceRef.current}`,
        sender: "user", content: message,
      }]);
      const turnId = latestChatTurnRef.current + 1;
      latestChatTurnRef.current = turnId;
      void _sendToEve([{ role: "user", content: message }], turnId,
        globalThis.crypto?.randomUUID?.() || `feedback-${Date.now()}`);
    };
    window.addEventListener("eve:application-feedback", discussApplicationFeedback);
    return () => window.removeEventListener("eve:application-feedback", discussApplicationFeedback);
  }, [_sendToEve, chatRestored, fetchJobs, sending]);

  // Undo the chat edits the candidate ticked. The composer stays locked until
  // the restored profile is on screen, exactly like a new edit.
  const undoProfileEdits = React.useCallback(async (editIds) => {
    if (!candidateId || sending || !Array.isArray(editIds) || editIds.length === 0) return false;
    latestChatTurnRef.current += 1;
    setSending(true);
    setChatError(null);
    setChatProgress({ stage: "saving", label: "Undoing your changes…" });
    try {
      const { data } = await axios.post(
        `${API}/candidate/${candidateId}/chat/profile-edits/undo`,
        { session_id: getChatSessionId(), edit_ids: editIds },
      );
      if (!mountedRef.current) return false;
      const edits = data?.profile_edits;
      const undone = Array.isArray(edits?.changes) && edits.changes.length > 0
        ? { ...edits, undone: true }
        : null;
      const reply = String(data?.reply || "").trim();
      if (reply) {
        setChats((prev) => [
          ...prev,
          {
            id: `e-${Date.now()}-${++chatMessageSequenceRef.current}`,
            sender: "eve",
            content: repairMojibake(reply),
            ...(undone ? { profileEdit: undone } : {}),
          },
        ]);
      }
      if (!undone) return false;
      setChatProgress({ stage: "showing", label: "Showing the restored version on your profile…" });
      const refreshSeq = Number(data?.profile_refresh_seq) || 0;
      profileRefreshSeqRef.current = refreshSeq;
      const restoredProfile = await refreshProfile();
      if (!mountedRef.current) return true;
      if (restoredProfile) {
        showProfileEdit(undone, `undo-${Date.now()}`);
      } else {
        setChatError("Your changes were undone, but the profile couldn't refresh. Reload the page to see it.");
      }
      if (refreshSeq) {
        // Older edits are rebuilt from the resume in the background.
        waitForProfileRefresh({
          seq: refreshSeq,
          refresh: refreshProfile,
          isCancelled: () => !mountedRef.current || profileRefreshSeqRef.current !== refreshSeq,
        }).then((refreshed) => {
          if (mountedRef.current && profileRefreshSeqRef.current === refreshSeq) fetchJobs(false, refreshed);
        });
      }
      return true;
    } catch (err) {
      console.error("undo request failed", err);
      if (mountedRef.current) {
        setChatError("The undo couldn't be confirmed. Please try again; it's safe to repeat.");
      }
      return false;
    } finally {
      if (mountedRef.current) {
        setChatProgress(null);
        setSending(false);
      }
    }
  }, [candidateId, fetchJobs, getChatSessionId, refreshProfile, sending, showProfileEdit]);

  const pauseChat = React.useCallback(() => {
    if (!sending || chatEditLocked) return;
    const activeRequest = activeChatRequestRef.current;
    if (!activeRequest) return;
    latestChatTurnRef.current += 1;
    setPausedChatRequest({ ...activeRequest, turnId: latestChatTurnRef.current });
    activeChatAbortControllerRef.current?.abort();
    activeChatAbortControllerRef.current = null;
    setSending(false);
    setChatProgress(null);
    setFailedChatRequest(null);
    setChatError(null);
  }, [sending, chatEditLocked]);

  const resumeChat = React.useCallback(() => {
    if (!pausedChatRequest || sending) return;
    const { historyPayload, turnId, requestId } = pausedChatRequest;
    void _sendToEve(historyPayload, turnId, requestId);
  }, [_sendToEve, pausedChatRequest, sending]);

  React.useEffect(() => () => {
    activeChatAbortControllerRef.current?.abort();
    activeChatAbortControllerRef.current = null;
  }, []);

  const retryLastChat = React.useCallback(() => {
    if (!failedChatRequest || sending) return;
    _sendToEve(
      failedChatRequest.historyPayload,
      failedChatRequest.turnId,
      failedChatRequest.requestId,
    );
  }, [_sendToEve, failedChatRequest, sending]);

  const resolveConfirmation = React.useCallback(async (action) => {
    if (!candidateId || !pendingConfirmation?.id || confirmationState === "processing") return;
    setConfirmationState("processing");
    try {
      const endpoint = action === "confirm" ? "confirm" : "reject";
      const res = await axios.post(
        `${API}/candidate/${candidateId}/chat/confirmation/${pendingConfirmation.id}/${endpoint}`,
        null,
        { params: { session_id: getChatSessionId() } },
      );
      const status = res?.data?.status;
      if (status === "confirmed") {
        await refreshProfile();
        setConfirmationState("confirmed");
        toast.success("Profile update confirmed");
      } else if (status === "rejected") {
        setConfirmationState("rejected");
        toast.success("Profile update rejected");
      } else if (status === "expired") {
        setConfirmationState("expired");
      }
      setPendingConfirmation(null);
    } catch {
      setConfirmationState("failed");
      toast.error("We could not process that confirmation. Please try again.");
    }
  }, [candidateId, confirmationState, getChatSessionId, pendingConfirmation, refreshProfile]);

  const handleSendMessage = async (e, attachment = null) => {
    e.preventDefault();
    const text = inputValue.trim();
    if ((!text && !attachment) || sending || !chatRestored) return false;
    if (!attachment && /\b(add|include|put)\b.{0,45}\b(experience|job|role)\b/i.test(text)) {
      setShowExperienceForm(true);
      setInputValue("");
      return true;
    }

    const attachmentText = attachment
      ? `\n\n[Attached file: ${attachment.name}]\n${attachment.content}`
      : "";
    const messageText = `${text}${attachmentText}`.trim();

    const userMsg = { id: `u-${Date.now()}-${++chatMessageSequenceRef.current}`, sender: "user", content: messageText };
    const nextChats = [...chats, userMsg];
    setChats(nextChats);
    setInputValue("");
    setChatError(null);
    setFailedChatRequest(null);
    setPausedChatRequest(null);

    // The backend owns the durable transcript and supplies the complete
    // conversation to Sarvam. Send only this new turn so the request stays
    // bounded even after a long-running conversation.
    const historyPayload = [{ role: "user", content: messageText }];
    const turnId = latestChatTurnRef.current + 1;
    latestChatTurnRef.current = turnId;
    const requestId = globalThis.crypto?.randomUUID?.() ||
      `chat-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    await _sendToEve(historyPayload, turnId, requestId);
    return true;
  };

  const handleSuggestionClick = React.useCallback((suggestion) => {
    if (sending || !suggestion) return;
    const question = String(suggestion).trim().replace(/[?:\s]+$/, "");
    setInputValue(`${question}: `);
    setComposerFocusToken((token) => token + 1);
  }, [sending]);

  const handleProfileGuidanceClick = React.useCallback((item) => {
    const questions = {
      "Tell Eve what kind of role you are targeting": "What job titles or roles are you targeting?",
      "Upload your resume or add work experience": "Tell me about your most recent work experience, including your role, company, dates, and main responsibilities.",
      "Add projects or responsibilities that demonstrate your skills": "Describe a project or responsibility that demonstrates your strongest skills and the outcome you achieved.",
      "Add your key skills to your profile": "What are your strongest professional and technical skills?",
      "Add projects, responsibilities, or portfolio links": "Tell me about a relevant project, responsibility, or portfolio link you want employers to see.",
      "Share your availability / notice period": "What is your notice period, and when can you start a new role?",
      "Share your preferred work mode (remote/hybrid/on-site)": "Do you prefer remote, hybrid, or on-site work?",
      "Share your salary expectations": "What salary range are you targeting?",
    };
    const question = item?.question || questions[item?.action] || item?.action;
    if (!question) return;
    userChoseCenterViewRef.current = true;
    setActiveSidebarTab("profile");
    setRightPanelTab("profile");
    setCenterView("chat");
    handleSuggestionClick(question);
  }, [handleSuggestionClick]);

  const handleResumeReplaced = React.useCallback((filename, newProfile) => {
    setDocuments((prev) => ({ ...prev, resume: { filename } }));
    refreshDocuments();
    if (newProfile) {
      refreshProfile().then((freshProfile) => {
        if (freshProfile) fetchJobs(false, freshProfile);
      });
    }
    // Eve says what is new in the resume and asks about it, once.
    setEveGreeting(true);
    askEveAboutCall().finally(() => setEveGreeting(false));
  }, [refreshProfile, refreshDocuments, fetchJobs, askEveAboutCall]);

  const handleCertUploaded = React.useCallback((cert) => {
    setDocuments((prev) => ({ ...prev, certificates: [...prev.certificates, cert] }));
  }, []);

  const handleCertReplaced = React.useCallback((certId, filename) => {
    setDocuments((prev) => ({
      ...prev,
      certificates: prev.certificates.map((c) =>
        c.id === certId ? { ...c, filename } : c
      ),
    }));
  }, []);

  const handleResumeDeleted = React.useCallback(() => {
    setDocuments((prev) => ({ ...prev, resume: null }));
  }, []);

  const handleCertDeleted = React.useCallback((certId) => {
    setDocuments((prev) => ({
      ...prev,
      certificates: prev.certificates.filter((c) => c.id !== certId),
    }));
  }, []);

  const handleTrackJob = async (jobId) => {
    const job = availableJobs.find((j) => j.id === jobId) || trackedJobs.find((j) => j.id === jobId);
    if (!job || job.locked || !candidateId) return;
    if (trackingRequestsRef.current.has(jobId)) return;
    trackingRequestsRef.current.add(jobId);
    const willTrack = !job.tracked;
    try {
      if (willTrack) {
        await axios.post(`${API}/candidate/${candidateId}/jobs/${jobId}/track`);
        const trackedJob = { ...job, tracked: true };
        setAvailableJobs((prev) => prev.filter((j) => j.id !== jobId));
        setTrackedJobs((prev) => [trackedJob, ...prev.filter((j) => j.id !== jobId)]);
        setTrackedJobsCount((count) => count + 1);
        toast.success(`Tracking ${job.company}`);
      } else {
        await axios.delete(`${API}/candidate/${candidateId}/jobs/${jobId}/track`);
        setTrackedJobs((prev) => prev.filter((j) => j.id !== jobId));
        setTrackedJobsCount((count) => Math.max(0, count - 1));
        // The backend remains authoritative about whether an untracked job is
        // still eligible for New Jobs. Refreshing also prevents duplicates.
        fetchJobs();
        toast("Untracked");
      }
    } catch {
      toast.error("Could not update tracking.");
    } finally {
      trackingRequestsRef.current.delete(jobId);
    }
  };

  const moveJobToTracked = React.useCallback((jobId, changes = {}) => {
    const job = availableJobs.find((candidateJob) => candidateJob.id === jobId)
      || trackedJobs.find((candidateJob) => candidateJob.id === jobId);
    const trackedJob = job ? { ...job, ...changes, tracked: true } : null;
    setAvailableJobs((prev) => prev.filter((candidateJob) => candidateJob.id !== jobId));
    if (trackedJob) {
      setTrackedJobs((prev) => [trackedJob, ...prev.filter((candidateJob) => candidateJob.id !== jobId)]);
    }
    if (job && !job.tracked) setTrackedJobsCount((count) => count + 1);
    setSelectedJob((prev) => (
      prev?.id === jobId ? { ...prev, ...changes, tracked: true } : prev
    ));
    // Reconcile server metadata in the background without making the local UI
    // wait for a refresh before moving the job to Tracked Jobs.
    fetchJobs();
  }, [availableJobs, trackedJobs, fetchJobs]);

  const handleApplicationApplied = React.useCallback(
    (jobId) => moveJobToTracked(jobId, { applied: true }),
    [moveJobToTracked],
  );

  const handleDismissJob = async (jobId, reason = null) => {
    const job = availableJobs.find((j) => j.id === jobId);
    if (!job || job.locked || !candidateId) return;
    setAvailableJobs((prev) => prev.filter((j) => j.id !== jobId));
    if (selectedJob?.id === jobId) {
      setSelectedJob(availableJobs.find((j) => j.id !== jobId) || null);
    }
    toast("Removed from feed", { description: "You won't see this again." });
    try {
      await axios.post(`${API}/candidate/${candidateId}/jobs/${jobId}/dismiss`, reason ? { reason } : {});
      if (linkedJobId && job.job_id === linkedJobId) jobLink.refresh();
    } catch {
      fetchJobs();
    }
  };

  const startRazorpayPayment = async () => {
    if (!candidateId || paymentStarting) return;
    setPaymentStarting(true);
    try {
      const { data: order } = await axios.post(`${API}/candidate/${candidateId}/billing/orders`, { coupon_code: couponOffer ? couponCode : "", plan_id: "candidate_3_month" });
      if (!window.Razorpay) await new Promise((resolve, reject) => {
        const script = document.createElement("script"); script.src = "https://checkout.razorpay.com/v1/checkout.js";
        script.onload = resolve; script.onerror = reject; document.body.appendChild(script);
      });
      const checkout = new window.Razorpay({ key: order.key_id, amount: order.amount, currency: order.currency, name: order.name, description: order.description, order_id: order.order_id, prefill: order.prefill,
        handler: async (payment) => { try { await axios.post(`${API}/candidate/${candidateId}/billing/verify`, payment); setShowSubscriptionPlanPopup(false); toast.success("Subscription activated"); refreshProfile(); fetchJobs(); } catch { toast.error("We could not verify the payment. It will be updated shortly if captured."); } finally { setPaymentStarting(false); } },
        modal: { ondismiss: () => setPaymentStarting(false) },
      });
      checkout.on("payment.failed", () => { setPaymentStarting(false); toast.error("Payment was not completed. No subscription was activated."); });
      checkout.open();
    } catch (error) { setPaymentStarting(false); toast.error(error?.response?.data?.detail || "Unable to start payment."); }
  };

  return (
    <div
      className="h-screen w-full bg-[#FBFBF9] text-[#1F1F1F] overflow-hidden flex flex-col"
      data-testid="app-shell"
    >
      {showSubscriptionPopup && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 p-4" role="dialog" aria-modal="true" aria-labelledby="job-limit-modal-title">
          <div className="w-full max-w-md rounded-2xl border border-black/[0.06] bg-white p-7 shadow-2xl">
            <div className="mx-auto flex h-11 w-11 items-center justify-center rounded-full bg-[#EEEAF8] text-[#62578F]" aria-hidden="true">
              <span className="text-lg font-semibold">{matchingJobsTotal}</span>
            </div>
            <div className="mt-4 text-center">
              <p className="text-[12px] font-semibold uppercase tracking-[0.12em] text-[#7B6FB8]">Daily free limit of 3 jobs reached</p>
              <h2 id="job-limit-modal-title" className="mt-2 text-xl font-semibold tracking-tight text-[#1F1F1F]">You’ve reached your 3 free job-match views for today</h2>
              <p className="mt-3 text-sm leading-6 text-[#5D5D5A]">You have {matchingJobsTotal} jobs matching your profile. Employers are actively hiring for these roles. Upgrade now to unlock all {matchingJobsTotal} matches and apply before someone else does.</p>
            </div>
            <div className="mt-6 grid gap-2.5">
              <button type="button" onClick={() => { setShowSubscriptionPopup(false); setShowSubscriptionPlanPopup(true); }} className="w-full rounded-xl bg-[#62578F] px-5 py-3 text-sm font-semibold text-white transition-colors hover:bg-[#514875] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#62578F]">Upgrade Now</button>
              <button type="button" onClick={() => setShowSubscriptionPopup(false)} className="w-full rounded-xl px-5 py-3 text-sm font-medium text-[#4A4A48] transition-colors hover:bg-black/[0.04] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#62578F]">Remind Me Tomorrow</button>
            </div>
          </div>
        </div>
      )}
      {showSubscriptionPlanPopup && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 p-4" role="dialog" aria-modal="true" aria-labelledby="subscription-plan-modal-title">
          <div className="w-full max-w-md rounded-2xl border border-black/[0.06] bg-white p-5 shadow-2xl sm:p-7">
            <div className="mx-auto flex h-11 w-11 items-center justify-center rounded-full bg-[#EEEAF8] text-[#62578F]" aria-hidden="true">
              <span className="text-lg font-semibold">E</span>
            </div>
            <div className="mt-4 text-center">
              <p className="text-[12px] font-semibold uppercase tracking-[0.12em] text-[#7B6FB8]">Eve subscription</p>
              <h2 id="subscription-plan-modal-title" className="mt-2 text-xl font-semibold tracking-tight text-[#1F1F1F]">Unlock more opportunities</h2>
            </div>
            <div className="mt-5 rounded-xl border border-[#E7E3F0] bg-[#FAF9FD] p-4">
              <p className="text-center text-xl font-semibold tracking-tight text-[#3E394E]">₹3,000 <span className="text-sm font-medium text-[#62578F]">/ 3 months</span></p>
              <ul className="mt-4 list-disc space-y-2 pl-5 text-sm leading-5 text-[#4A4A48] marker:text-[#62578F]">
                <li>Get at least 50 newly posted jobs every day.</li>
                <li>Get a Priority Tag to make your profile more visible to employers.</li>
                <li>Get free mock interviews whenever a company shortlists you.</li>
              </ul>
            </div>
            <div className="mt-6 grid gap-2.5 sm:grid-cols-2">
              <div className="sm:col-span-2">
                <p className="mb-2 text-sm font-medium text-[#4A4A48]">Have a coupon code?</p>
                <div className="flex gap-2"><input aria-label="Coupon code" value={couponCode} onChange={(e) => setCouponCode(e.target.value)} placeholder="Enter coupon code" className="min-w-0 flex-1 rounded-xl border px-3 py-2 text-sm" /><button type="button" disabled={couponApplying || !couponCode.trim()} onClick={async () => { setCouponApplying(true); try { const { data } = await axios.post(`${API}/candidate/${candidateId}/billing/coupons/apply`, { coupon_code: couponCode, plan_id: "candidate_3_month" }); setCouponOffer(data); toast.success("NEWUSER applied successfully."); } catch (e) { setCouponOffer(null); toast.error(e?.response?.data?.detail || "Unable to apply coupon. Please try again."); } finally { setCouponApplying(false); } }} className="rounded-xl border px-4 py-2 text-sm font-semibold">{couponApplying ? "Applying…" : "Apply"}</button></div>
                {couponOffer && <p className="mt-2 text-sm text-green-700">✓ {couponOffer.coupon_code} applied — ₹{couponOffer.discounted_price} / {couponOffer.discounted_duration_months} months</p>}
              </div>
              <button type="button" data-testid="subscription-pay-now" disabled={paymentStarting} onClick={startRazorpayPayment} className="w-full rounded-xl bg-[#62578F] px-5 py-3 text-sm font-semibold text-white transition-colors hover:bg-[#514875] disabled:opacity-60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#62578F]">{paymentStarting ? "Opening secure checkout…" : couponOffer ? `Pay ₹${couponOffer.discounted_price}` : "Pay Now"}</button>
              <button type="button" onClick={() => setShowSubscriptionPlanPopup(false)} className="w-full rounded-xl px-5 py-3 text-sm font-medium text-[#4A4A48] transition-colors hover:bg-black/[0.04] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#62578F]">Cancel</button>
            </div>
          </div>
        </div>
      )}

      {/* Dashboard top header with Bell */}
      <div className="shrink-0 grid h-16 grid-cols-[1fr_auto_1fr] items-center px-3 py-1 sm:px-5 border-b border-black/[0.05]">
        <div className="flex min-h-6 items-center">
          <button
            type="button"
            data-testid="pontis-logo-btn"
            aria-label="Jobs"
            title="Jobs"
            onClick={() => handleSidebarTabChange("jobs")}
            className="h-9 w-[156px] overflow-hidden rounded-md bg-[#1F1F1F] bg-no-repeat text-left sm:h-10 sm:w-[174px]"
            style={{
              backgroundImage: "url('/pontis.one.jpeg')",
              backgroundSize: "220px auto",
              backgroundPosition: "center 50%",
            }}
          />
        </div>
        {/* Temporarily hidden per product request; profile-strength logic remains active. */}
        {/* {userProfile.strengthPercent < 90 && (
          <button
            type="button"
            data-testid="profile-90-navbar-guidance"
            onClick={handleProfileCompletionGuidanceClick}
            aria-label="Complete your profile to get personalized job matches"
            className="profile-completion-guidance col-start-2 min-w-0 max-w-full text-center text-xs font-semibold leading-5 text-[#B4232F] transition-colors hover:text-[#8F1D27] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#B4232F]"
          >
            <span className="profile-completion-guidance__viewport">
              <span className="profile-completion-guidance__track" aria-hidden="true">
                <span className="profile-completion-guidance__text">
                  Complete your profile to 90% to get personalized job matches.
                </span>
                <span className="profile-completion-guidance__text">
                  Complete your profile to 90% to get personalized job matches.
                </span>
              </span>
            </span>
          </button>
        )} */}
        {profileLoadError && (
          <p
            data-testid="profile-load-error"
            className="col-start-2 min-w-0 text-center text-xs font-semibold leading-5 text-rose-700"
          >
            Profile strength is unavailable. Try refreshing to load your latest profile.
          </p>
        )}
        <div className="col-start-3 flex items-center justify-self-end gap-2 sm:gap-3">
          {resumeFixCreditBalance != null && (
            <span data-testid="resume-fix-credit-nav-balance" className="whitespace-nowrap rounded-lg bg-[#EEEAF8] px-2.5 py-1 text-xs font-semibold text-[#62578F] sm:px-3">
              {resumeFixCreditBalance.remaining} {resumeFixCreditBalance.phase === "starter" ? "Starter" : "Daily"} Credits
            </span>
          )}
          <button
            data-testid="header-bell-btn"
            onClick={() => handleSidebarTabChange("opportunities")}
            className="relative p-1.5 rounded-lg text-[#4A4A48] hover:bg-black/[0.04] transition-colors"
            aria-label="Notifications"
          >
            <Bell className="w-[18px] h-[18px]" strokeWidth={1.5} />
            {opportunitiesCount > 0 && (
              <span
                data-testid="header-bell-badge"
                className="absolute -top-0.5 -right-0.5 min-w-[16px] h-[16px] px-1 rounded-full bg-[#1F1F1F] text-white text-[9px] font-medium flex items-center justify-center"
              >
                {opportunitiesCount}
              </span>
            )}
          </button>
        </div>
      </div>

      {/* Weak profile popup */}
      {showWeakProfilePopup && (
        <div
          data-testid="weak-profile-popup"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/30"
          onClick={() => setShowWeakProfilePopup(false)}
        >
          <div
            className="bg-white rounded-2xl shadow-xl px-8 py-7 max-w-sm w-full mx-4 flex flex-col gap-4"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center gap-3">
              <span className="w-2.5 h-2.5 rounded-full bg-[#E11D48] shrink-0" />
              <p className="text-[15px] font-medium text-[#1F1F1F]">
                Your profile isn't strong yet
              </p>
            </div>
            <p className="text-[13px] text-[#4A4A48] leading-relaxed">
              Your profile strength is {userProfile.strengthPercent}%. Complete a quick voice chat with Eve to unlock better job matches and reach a strong profile.
            </p>
            <div className="flex gap-2">
              <button
                data-testid="weak-profile-chat-btn"
                onClick={() => {
                  setShowWeakProfilePopup(false);
                  userChoseCenterViewRef.current = true;
                  setCenterView("chat");
                }}
                className="flex-1 bg-[#1F1F1F] text-white text-[13px] font-medium rounded-full py-2.5 hover:bg-black transition-colors"
              >
                Chat with Eve
              </button>
              <button
                data-testid="weak-profile-dismiss-btn"
                onClick={() => {
                  setShowWeakProfilePopup(false);
                  userChoseCenterViewRef.current = true;
                  setCenterView("swipe");
                }}
                className="flex-1 bg-black/[0.05] text-[#1F1F1F] text-[13px] font-medium rounded-full py-2.5 hover:bg-black/[0.09] transition-colors"
              >
                Maybe later
              </button>
            </div>
          </div>
        </div>
      )}

      <PanelGroup direction="horizontal" className="flex-1 min-h-0">
        <Panel ref={leftPanelRef} id="left-panel" order={1} defaultSize={12} minSize={8} maxSize={28} className="h-full min-w-[44px] transition-[flex] duration-200 ease-in-out" data-testid="left-panel" data-collapsed={sidebarCollapsed ? "true" : "false"}>
          <Sidebar
            activeTab={activeSidebarTab}
            setActiveTab={handleSidebarTabChange}
            userProfile={userProfile}
            footerIdentity={footerIdentity.name || footerIdentity.email ? footerIdentity : undefined}
            jobsCount={matchingJobsTotal}
            trackedJobsCount={trackedJobsCount}
            opportunitiesCount={opportunitiesCount}
            onLogout={handleLogout}
            onSettings={() => setSettingsOpen(true)}
            onGuidanceClick={handleProfileGuidanceClick}
            onEveClick={() => handleSidebarTabChange("jobs")}
            collapsed={sidebarCollapsed}
            onToggleCollapsed={toggleSidebar}
          />
        </Panel>

        <ResizeHandle testId="resize-handle-left" />

        <Panel
          id="center-panel"
          order={2}
          defaultSize={usesSingleContentPanel ? 88 : 38}
          minSize={30}
          className="h-full"
          data-testid="dashboard-content-panel"
          data-single-content-panel={usesSingleContentPanel ? "true" : "false"}
        >
          <div className="h-full flex flex-col bg-[#FBFBF9] min-h-0">
              <ChatHub
                chats={chats}
                inputValue={inputValue}
                setInputValue={setInputValue}
                onSend={handleSendMessage}
                onAddExperience={() => setShowExperienceForm(true)}
                sending={sending}
                eveStarting={jobLink.savingYes || eveGreeting}
                chatReady={chatRestored}
                onPause={pauseChat}
                onResume={resumeChat}
                paused={Boolean(pausedChatRequest)}
                composerFocusToken={composerFocusToken}
                pendingConfirmation={pendingConfirmation}
                confirmationState={confirmationState}
                onConfirm={() => resolveConfirmation("confirm")}
                onReject={() => resolveConfirmation("reject")}
                chatError={chatError || (openingFailed ? "Eve couldn't load the conversation. Refresh to try again." : null)}
                onRetryChat={retryLastChat}
                onViewProfileEdit={showProfileEdit}
                onUndoProfileEdits={undoProfileEdits}
                progressLabel={chatProgress?.label}
                pauseLocked={chatEditLocked}
                onMicClick={async () => {
                  if (voiceLaunchInFlightRef.current) return;
                  voiceLaunchInFlightRef.current = true;
                  userChoseCenterViewRef.current = true;
                  try {
                    const fresh = await refreshProfile();
                    if (!fresh) {
                      setVoiceIntakeProfile(null);
                      setVoiceAutoStart(false);
                      return;
                    }
                    setVoiceIntakeProfile(fresh);
                    setVoiceAutoStart(!isVoiceIntakeCompleteStatus(fresh?.voice_intake_resume?.status));
                    setRightPanelTab("voice");
                    setActiveTabPersisted("profile");
                  } finally {
                    voiceLaunchInFlightRef.current = false;
                  }
                }}
              />
            </div>
        </Panel>

        {!usesSingleContentPanel && <>
        <ResizeHandle testId="resize-handle-right" subtle />

        <Panel id="right-panel" order={3} defaultSize={50} minSize={40} className="h-full" data-testid="right-panel">
          {displayedRightPanelTab === "jobs" ? (
            <div className="h-full overflow-y-auto eve-scroll px-4 py-5">
              {jobsLoading ? (
                <div className="flex h-full items-center justify-center text-[#9A9A98]">Loading jobs…</div>
              ) : jobsError ? (
                <div className="flex h-full flex-col items-center justify-center gap-3 text-center">
                  <p className="text-[14px] text-[#1F1F1F]">Couldn&apos;t load recommendations</p>
                  <button type="button" onClick={fetchJobs} className="text-[12.5px] text-[#4A4A48] underline underline-offset-2">Try again</button>
                </div>
              ) : (
                <JobsTab
                  jobs={availableJobs}
                  matchingJobsTotal={matchingJobsTotal}
                  recommendationFreshness={recommendationFreshness}
                  onTrack={handleTrackJob}
                  onDismiss={handleDismissJob}
                  selectedJob={selectedJob}
                  setSelectedJob={setSelectedJob}
                  candidateId={candidateId}
                  onJobViewed={(jobId) => setAvailableJobs((prev) => prev.map((j) => (j.id === jobId ? { ...j, viewed: true } : j)))}
                  onLockedJobClick={() => setShowSubscriptionPopup(true)}
                  onApplied={handleApplicationApplied}
                  linkedJobId={linkedJobId}
                />
              )}
              <EarlierMatches candidateId={candidateId} refreshKey={jobsResponseTick} />
            </div>
          ) : displayedRightPanelTab === "voice" ? (
            <div className="h-full overflow-y-auto eve-scroll px-6 py-8">
              <VoiceIntake
                firstName={(voiceIntakeProfile || userProfile).name?.split(" ")[0] || "there"}
                candidateId={candidateId}
                candidateProfile={voiceIntakeProfile || userProfile}
                autoStart={voiceAutoStart ?? !voiceIntakeCompleted}
                unrestrictedEndCall
                onComplete={async (result) => {
                  if (result?.profile || result?.profile_updates) {
                    const updatePayload = result.profile || result.profile_updates || {};
                    setUserProfile((prev) => mergeProfileUpdatesForDisplay(prev, updatePayload));
                  }
                  setRightPanelTab("profile");
                  let latest = await refreshProfile();
                  const voiceSeq = latest?.eve_ai?.status?.requested_seq;
                  if (voiceSeq) latest = (await waitForProfileRefresh({ seq: voiceSeq, refresh: refreshProfile })) || latest;
                  const completed = isVoiceIntakeCompleteStatus(latest?.voice_intake_resume?.status);
                  saveOnboardingState({ ...loadOnboardingState(), voiceIntakeCompleted: completed });
                  setEveGreeting(true);
                  askEveAboutCall().finally(() => setEveGreeting(false));
                }}
              />
            </div>
          ) : displayedRightPanelTab === "resume" ? (
            <ResumeContextPanel candidateId={candidateId} candidateToken={candidateToken} documents={documents} docsLoading={docsLoading} />
          ) : displayedRightPanelTab === "billing" ? (
            <div className="h-full overflow-y-auto eve-scroll">
              <BillingPage candidateId={candidateId} onUpgrade={() => setShowSubscriptionPlanPopup(true)} />
            </div>
          ) : displayedRightPanelTab === "tracked" ? (
            <div className="h-full overflow-y-auto eve-scroll px-4 py-5">
              <JobsTab
                jobs={trackedJobs}
                matchingJobsTotal={trackedJobs.length}
                recommendationFreshness="fresh"
                onTrack={handleTrackJob}
                onDismiss={handleDismissJob}
                selectedJob={selectedJob}
                setSelectedJob={setSelectedJob}
                candidateId={candidateId}
                onJobViewed={() => {}}
                onLockedJobClick={() => {}}
                onApplied={handleApplicationApplied}
                linkedJobId={linkedJobId}
                trackedView
              />
            </div>
          ) : ["opportunities"].includes(displayedRightPanelTab) ? <SectionContextPanel tab={displayedRightPanelTab} selectedJob={selectedJob} documents={documents} opportunitiesCount={opportunitiesCount} candidateId={candidateId} candidateToken={candidateToken} /> : <LivingProfile
            activeTab={displayedRightPanelTab}
            userProfile={userProfile}
            jobs={availableJobs}
            matchingJobsTotal={matchingJobsTotal}
            recommendationFreshness={recommendationFreshness}
            documents={documents}
            docsLoading={docsLoading}
            candidateId={candidateId}
            candidateToken={candidateToken}
            selectedJob={selectedJob}
            setSelectedJob={setSelectedJob}
            onTrackJob={handleTrackJob}
            onDismissJob={handleDismissJob}
            onToggleOpenToMatches={handleToggleOpenToMatches}
            onResumeReplaced={handleResumeReplaced}
            onCertUploaded={handleCertUploaded}
            onCertReplaced={handleCertReplaced}
            onResumeDeleted={handleResumeDeleted}
            onCertDeleted={handleCertDeleted}
            onInterested={handleApplicationApplied}
            onPhotoChange={handlePhotoChange}
            onProfileUpdated={refreshProfile}
            profileNavigationRequest={profileNavigationRequest}
            onJobViewed={(jobId) =>
              setAvailableJobs((prev) =>
                prev.map((j) => (j.id === jobId ? { ...j, viewed: true } : j))
              )
            }
            onLockedJobClick={() => setShowSubscriptionPopup(true)}
          />
          }
        </Panel>
        </>}
      </PanelGroup>
      {jobLink.modal}
      {showExperienceForm && (
        <AddExperienceForm
          onClose={() => setShowExperienceForm(false)}
          onSave={async (entry) => {
            await axios.post(`${API}/candidate/${candidateId}/profile/experience`, entry);
            await refreshProfile();
            toast.success("Experience added to your profile");
          }}
        />
      )}
      <CandidateSettingsModal
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        candidateId={candidateId}
        candidateToken={candidateToken}
        candidateName={userProfile.name}
        candidateEmail={userProfile.email}
        onDeleteSuccess={handleDeleteSuccess}
      />
    </div>
  );
}

export default function DashboardGuard() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  const candidateId = React.useMemo(() => {
    const fromUrl = searchParams.get("candidate_id");
    const candidateToken = searchParams.get("candidate_token");
    if (fromUrl) {
      const s = loadOnboardingState();
      saveOnboardingState({ ...s, authenticated: true, candidateId: fromUrl, candidateToken: candidateToken || s.candidateToken || null });
      return fromUrl;
    }
    return loadOnboardingState().candidateId ?? null;
  }, [searchParams]);

  React.useEffect(() => {
    if (candidateId) {
      if (searchParams.get("candidate_id")) {
        navigate("/dashboard", { replace: true });
      }
      return;
    }
    navigate("/", { replace: true });
  }, [candidateId, navigate, searchParams]);

  if (!candidateId) return null;
  return <Dashboard />;
}
