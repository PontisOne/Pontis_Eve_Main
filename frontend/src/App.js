import React from "react";
import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom";
import { Toaster } from "sonner";
import RouteErrorBoundary from "./components/RouteErrorBoundary";
import { loadOnboardingState } from "./lib/onboardingStorage";
import { API } from "./lib/apiConfig";

function tooltipText(element) {
  const explicit = element.getAttribute("aria-label") || element.getAttribute("data-tooltip");
  if (explicit) return explicit.trim();

  const testId = element.getAttribute("data-testid") || "";
  if (testId.startsWith("nav-tab-")) {
    return testId.slice("nav-tab-".length).replace(/-/g, " ");
  }
  if (testId === "sidebar-eve-btn") return "Eve";
  if (testId === "chat-voice-btn") return "Talk Eve";
  if (testId === "chat-send-btn") return "Send";
  if (testId === "chat-pause-btn") return "Pause";

  const text = (element.textContent || "").replace(/\s+/g, " ").trim();
  return text || "Button";
}

function useInteractiveTooltips() {
  React.useEffect(() => {
    const applyTooltips = () => {
      document
        .querySelectorAll("button, a[href], [role='button'], [data-clickable='true']")
        .forEach((element) => {
          if (element.hasAttribute("title")) return;
          const label = tooltipText(element).split(" ").slice(0, 2).join(" ");
          if (label) element.setAttribute("title", label);
        });
    };

    applyTooltips();
    const observer = new MutationObserver(applyTooltips);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, []);
}

const GoogleAuth = React.lazy(() => import("./pages/GoogleAuth"));
const Onboarding = React.lazy(() => import("./pages/Onboarding"));
const Dashboard = React.lazy(() => import("./pages/Dashboard"));
const ResumeEditor = React.lazy(() => import("./pages/ResumeEditor"));
const Recruiter = React.lazy(() => import("./pages/Recruiter"));
const JobLink = React.lazy(() => import("./pages/JobLink"));

function HomeRoute() {
  const params = new URLSearchParams(window.location.search);
  const state = loadOnboardingState();
  const recruiterJobLink = params.has("job_id") && !params.has("source");
  // Recruiter links enter the same sign-in surface as LinkedIn Apply. Keep
  // rendering JobLink for an existing candidate so the authenticated flow is
  // unchanged.
  return recruiterJobLink && !(state.authenticated && state.candidateId) ? <GoogleAuth /> : (recruiterJobLink ? <JobLink /> : <GoogleAuth />);
}

function DashboardRoute() {
  const state = loadOnboardingState();
  const [decision, setDecision] = React.useState("checking");
  React.useEffect(() => {
    if (!state.authenticated || !state.candidateId) { setDecision("unauthorized"); return; }
    fetch(`${API}/candidate/${state.candidateId}/linkedin-apply-access`, {
      credentials: "include",
      headers: state.candidateToken ? { Authorization: `Bearer ${state.candidateToken}` } : {},
    }).then((response) => response.ok ? response.json() : { authorized: false })
      .then((access) => {
        const allowed = state.voiceIntakeCompleted || access.authorized === true;
        setDecision(allowed ? "allowed" : "onboarding");
      }).catch(() => setDecision(state.voiceIntakeCompleted ? "allowed" : "onboarding"));
  }, [state.authenticated, state.candidateId, state.candidateToken, state.voiceIntakeCompleted]);
  if (decision === "checking") return <RouteLoadingFallback />;
  if (decision === "unauthorized") return <Navigate to="/" replace />;
  if (decision === "onboarding") return <Navigate to="/onboarding" replace />;
  return <Dashboard />;
}

function RouteLoadingFallback() {
  return (
    <main
      aria-busy="true"
      aria-live="polite"
      className="flex min-h-screen items-center justify-center"
    >
      <p>Loading page…</p>
    </main>
  );
}

export default function App() {
  useInteractiveTooltips();

  return (
    <BrowserRouter>
      <Toaster position="top-right" richColors closeButton />
      <RouteErrorBoundary>
        <React.Suspense fallback={<RouteLoadingFallback />}>
          <Routes>
            <Route path="/" element={<HomeRoute />} />
            <Route path="/onboarding" element={<Onboarding />} />
            <Route path="/dashboard" element={<DashboardRoute />} />
            <Route path="/resume-editor" element={<ResumeEditor />} />
            <Route path="/recruiter" element={<Recruiter />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </React.Suspense>
      </RouteErrorBoundary>
    </BrowserRouter>
  );
}
