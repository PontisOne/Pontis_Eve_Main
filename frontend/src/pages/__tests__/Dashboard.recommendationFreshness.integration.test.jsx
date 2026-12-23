import React from "react";
import { act } from "react";
import axios from "axios";
import { render } from "@testing-library/react";
import Dashboard from "../Dashboard";
import { saveOnboardingState } from "../../lib/onboardingStorage";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("react-router-dom", () => ({
  useNavigate: () => vi.fn(),
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
}), { virtual: true });
vi.mock("../../components/Sidebar", () => ({ default: () => <div /> }));
vi.mock("../../components/ChatHub", () => ({ default: () => <div data-testid="chat-hub" /> }));
vi.mock("../../components/onboarding/VoiceIntake", () => ({ default: () => <div /> }));
vi.mock("react-resizable-panels", () => ({
  PanelGroup: ({ children }) => <div>{children}</div>,
  Panel: ({ children }) => <div>{children}</div>,
  PanelResizeHandle: () => <div />,
}));
vi.mock("sonner", () => ({ Toaster: () => null, toast: vi.fn() }));
vi.mock("../../components/LivingProfile", () => ({
  __esModule: true,
  default: () => <div data-testid="right-living-profile" />,
  JobsTab: ({ jobs = [], recommendationFreshness }) => (
    <div data-testid="jobs-for-you-list">
      <span data-testid="dashboard-freshness">{recommendationFreshness || "missing"}</span>
      {jobs.map((job) => <div key={job.id} data-testid={`job-${job.id}`}>{job.title}</div>)}
      {!jobs.length && recommendationFreshness === "fresh" && <span data-testid="fresh-empty">No job recommendations yet.</span>}
      {!jobs.length && recommendationFreshness === "unavailable" && <span data-testid="unverified-empty">Freshness unavailable.</span>}
      {!jobs.length && recommendationFreshness === "stale_refresh_pending" && <span data-testid="pending">Pending.</span>}
      {!jobs.length && recommendationFreshness === "stale_refresh_in_progress" && <span data-testid="in-progress">Refreshing.</span>}
      {!jobs.length && recommendationFreshness === "refresh_failed" && <span data-testid="failed">Refresh failed.</span>}
      {!jobs.length && recommendationFreshness === "legacy_unverified" && <span data-testid="legacy">Legacy.</span>}
    </div>
  ),
}));

const profile = {
  candidate_id: "candidate-1",
  name: "Test Candidate",
  profile_strength_percent: 90,
  profile_strength_label: "Strong",
  voice_intake_resume: { status: "completed", has_open_question: false },
};

const waitFor = async (predicate) => {
  for (let i = 0; i < 40; i += 1) {
    await act(async () => { await Promise.resolve(); });
    if (predicate()) return;
  }
  throw new Error("Timed out waiting for dashboard state");
};

describe("Dashboard recommendation freshness integration", () => {
  let dashboard;

  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    saveOnboardingState({ candidateId: "candidate-1", isOpenToMatches: true, activeTab: "jobs" });
  });

  afterEach(() => dashboard?.unmount());

  function mockDashboard({ freshness, jobs = [], rejectJobs = false, candidateId = "candidate-1" } = {}) {
    saveOnboardingState({ candidateId, isOpenToMatches: true, activeTab: "jobs" });
    axios.get.mockImplementation((url) => {
      if (url.includes("/profile")) return Promise.resolve({ data: { ...profile, candidate_id: candidateId } });
      if (url.includes("/jobs")) {
        if (rejectJobs) return Promise.reject(new Error("network"));
        return Promise.resolve({ data: jobs, headers: freshness === undefined ? {} : { "X-Recommendation-Freshness": freshness, "x-total-matching-jobs": String(jobs.length) } });
      }
      if (url.includes("/chat")) return Promise.resolve({ data: { messages: [] } });
      if (url.includes("/documents")) return Promise.resolve({ data: { resume: null, certificates: [] } });
      return Promise.resolve({ data: [] });
    });
  }

  it.each([
    ["fresh", "fresh-empty"],
    ["stale_refresh_pending", "pending"],
    ["stale_refresh_in_progress", "in-progress"],
    ["refresh_failed", "failed"],
    ["legacy_unverified", "legacy"],
  ])("propagates %s from the Axios header into Dashboard rendering", async (freshness, state) => {
    mockDashboard({ freshness });
    dashboard = render(<Dashboard />);
    await waitFor(() => dashboard.container.querySelector('[data-testid="dashboard-freshness"]'));
    expect(dashboard.container.querySelector('[data-testid="dashboard-freshness"]').textContent).toBe(freshness);
    expect(dashboard.container.querySelector(`[data-testid="${state}"]`)).toBeTruthy();
  });

  it("renders recommendations for a fresh non-empty response", async () => {
    mockDashboard({ freshness: "fresh", jobs: [{ id: "job-1", title: "Engineer" }] });
    dashboard = render(<Dashboard />);
    await waitFor(() => dashboard.container.querySelector('[data-testid="job-job-1"]'));
    expect(dashboard.container.querySelector('[data-testid="job-job-1"]').textContent).toBe("Engineer");
  });

  it("does not treat missing, unknown, or network-error responses as confirmed fresh empty", async () => {
    for (const options of [{}, { freshness: "future_state" }, { rejectJobs: true }]) {
      mockDashboard(options);
      dashboard = render(<Dashboard />);
      if (options.rejectJobs) {
        await waitFor(() => dashboard.container.textContent.includes("load recommendations"));
        expect(dashboard.container.querySelector('[data-testid="jobs-for-you-list"]')).toBeNull();
      } else {
        await waitFor(() => dashboard.container.querySelector('[data-testid="jobs-for-you-list"]'));
        expect(dashboard.container.querySelector('[data-testid="unverified-empty"]')).toBeTruthy();
        expect(dashboard.container.querySelector('[data-testid="fresh-empty"]')).toBeNull();
      }
      dashboard.unmount();
    }
  });

  it("fetches and renders a recruiter-selected job when profile roles are not open", async () => {
    const recruiterJobId = "3f0ca5c6-e7ae-4d92-8be5-d0c734f21830";
    saveOnboardingState({
      candidateId: "candidate-1",
      isOpenToMatches: true,
      activeTab: "jobs",
      applicationContext: { source: "recruiter_link", job_id: recruiterJobId },
    });
    const jobsRequest = vi.fn(() => Promise.resolve({
      data: [{ id: recruiterJobId, title: "Recruiter Role" }],
      headers: { "X-Recommendation-Freshness": "fresh" },
    }));
    axios.get.mockImplementation((url) => {
      if (url.includes("/profile")) {
        return Promise.resolve({ data: { ...profile, profile_strength_percent: 10, eve_ai: { roles_open: false } } });
      }
      if (url.includes("/jobs")) return jobsRequest(url);
      if (url.includes("/chat")) return Promise.resolve({ data: { messages: [] } });
      if (url.includes("/documents")) return Promise.resolve({ data: { resume: null, certificates: [] } });
      return Promise.resolve({ data: [] });
    });

    dashboard = render(<Dashboard />);
    await waitFor(() => dashboard.container.querySelector(`[data-testid="job-${recruiterJobId}"]`));

    expect(jobsRequest).toHaveBeenCalledTimes(1);
    expect(dashboard.container.querySelector(`[data-testid="job-${recruiterJobId}"]`).textContent).toBe("Recruiter Role");
    expect(JSON.parse(localStorage.getItem("eve_onboarding_v1")).applicationContext).toEqual({
      source: "recruiter_link",
      job_id: recruiterJobId,
    });
  });

  it("keeps normal dashboard loading gated when there is no application context", async () => {
    saveOnboardingState({ candidateId: "candidate-1", isOpenToMatches: true, activeTab: "jobs" });
    const jobsRequest = vi.fn(() => Promise.resolve({ data: [] }));
    axios.get.mockImplementation((url) => {
      if (url.includes("/profile")) return Promise.resolve({ data: { ...profile, profile_strength_percent: 10, eve_ai: { roles_open: false } } });
      if (url.includes("/jobs")) return jobsRequest(url);
      if (url.includes("/chat")) return Promise.resolve({ data: { messages: [] } });
      if (url.includes("/documents")) return Promise.resolve({ data: { resume: null, certificates: [] } });
      return Promise.resolve({ data: [] });
    });

    dashboard = render(<Dashboard />);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(jobsRequest).not.toHaveBeenCalled();
  });
});
