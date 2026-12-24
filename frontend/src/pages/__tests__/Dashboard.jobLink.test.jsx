import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import axios from "axios";
import { useApplicationFollowUp } from "../../components/ApplicationFollowUp";
import { loadOnboardingState, saveOnboardingState } from "../../lib/onboardingStorage";
import Dashboard from "../Dashboard";

const JOB = "3f0ca5c6-e7ae-4d92-8be5-d0c734f21830";
const JOB_URL = "https://jobs.example/1";
const linkedJob = {
  id: "rec-1",
  job_id: JOB,
  title: "Data Analyst",
  company: "Acme",
  job_url: JOB_URL,
};
const otherJob = { ...linkedJob, id: "rec-2", job_id: "other", title: "Engineer" };

vi.mock("react-router-dom", () => ({
  useNavigate: () => vi.fn(),
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
}));
vi.mock("../../components/Sidebar", () => ({
  default: ({ activeTab, trackedJobsCount }) => (
    <div>
      <div data-testid="active-tab">{activeTab}</div>
      <div data-testid="tracked-count">{trackedJobsCount}</div>
    </div>
  ),
}));
vi.mock("../../components/ChatHub", () => ({
  default: ({ chats, chatReady, eveStarting }) => (
    <div data-testid="chat" data-ready={String(chatReady)} data-typing={String(eveStarting)}>
      {chats.map((chat) => (
        <p key={chat.id}>{chat.content}</p>
      ))}
    </div>
  ),
}));
vi.mock("../../components/onboarding/VoiceIntake", () => ({ default: () => <div /> }));
vi.mock("../../components/EarlierMatches", () => ({ default: () => <div /> }));
vi.mock("react-resizable-panels", () => ({
  PanelGroup: ({ children }) => <div>{children}</div>,
  Panel: ({ children }) => <div>{children}</div>,
  PanelResizeHandle: () => <div />,
}));
vi.mock("sonner", () => ({
  Toaster: () => null,
  toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() }),
}));
// The real follow-up hook, without the match popup in front of it.
vi.mock("../../components/LivingProfile", () => ({
  __esModule: true,
  default: () => <div />,
  JobsTab: ({ jobs, candidateId, onApplied, onDismiss, linkedJobId }) => {
    const { openApplication, applicationFollowUpModal } = useApplicationFollowUp(
      candidateId,
      onApplied,
      linkedJobId,
    );
    return (
      <div>
        {applicationFollowUpModal}
        {jobs.map((job) => (
          <div key={job.id}>
            <button type="button" onClick={() => openApplication(job)}>
              Apply {job.title}
            </button>
            <button type="button" onClick={() => onDismiss(job.id)}>
              Dismiss {job.title}
            </button>
          </div>
        ))}
      </div>
    );
  },
}));

let jobLink;
let opening;
let chat;
let newJobs;

function visibility(value) {
  Object.defineProperty(document, "visibilityState", { configurable: true, value });
  act(() => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
}

async function applyAndReturn(title) {
  // New jobs opens once the job-link state has loaded.
  await waitFor(() => expect(screen.getByTestId("active-tab").textContent).toBe("jobs"));
  fireEvent.click(await screen.findByText(`Apply ${title}`));
  visibility("hidden");
  visibility("visible");
}

const posts = (part) => axios.post.mock.calls.filter(([url]) => url.includes(part));

function start({ context = { source: "recruiter_link", job_id: JOB }, strength = 40 } = {}) {
  saveOnboardingState({
    candidateId: "c-1",
    authenticated: true,
    newlyOnboarded: true,
    applicationContext: context,
  });
  axios.get.mockImplementation((url) => {
    if (url.endsWith("/job-link")) return Promise.resolve({ data: jobLink });
    if (url.endsWith("/profile"))
      return Promise.resolve({
        data: {
          candidate_id: "c-1",
          name: "Priya",
          profile_strength_percent: strength,
          eve_ai: { roles_open: true },
        },
      });
    if (url.endsWith("/jobs")) return Promise.resolve({ data: newJobs, headers: {} });
    if (url.endsWith("/chat")) return Promise.resolve({ data: chat });
    if (url.endsWith("/documents"))
      return Promise.resolve({ data: { resume: null, certificates: [] } });
    return Promise.resolve({ data: [] });
  });
  axios.post.mockImplementation((url) => {
    if (url.endsWith("/chat/opening"))
      return Promise.resolve({ data: { reply: opening, created: true } });
    if (url.includes("/chat/")) return Promise.resolve({ data: { created: false } });
    return Promise.resolve({ data: {} });
  });
  render(<Dashboard />);
}

describe("Dashboard job-link flow", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    vi.clearAllMocks();
    vi.spyOn(window, "open").mockImplementation(() => null);
    chat = { messages: [] };
    newJobs = [linkedJob, otherJob];
    opening = "Hi Priya, I saw you came here for the Data Analyst role at Acme.";
    jobLink = { job_id: JOB, pending: true, choice: null, greeting_due: false };
  });

  it("opens New jobs and keeps Eve quiet until they answer", async () => {
    start();
    await screen.findByText("Apply Data Analyst");
    await waitFor(() => expect(screen.getByTestId("chat").dataset.ready).toBe("true"));
    expect(screen.getByTestId("active-tab").textContent).toBe("jobs");
    expect(posts("/chat/")).toHaveLength(0);
    expect(screen.queryByTestId("job-link-prompt")).toBeNull();
  });

  it("asks about other jobs on return, and a yes brings Eve's greeting once", async () => {
    start();
    await applyAndReturn("Data Analyst");
    expect(window.open).toHaveBeenCalledWith(JOB_URL, "_blank", "noopener,noreferrer");
    expect(screen.getByTestId("job-link-prompt")).toBeTruthy();
    expect(screen.queryByTestId("application-follow-up-modal")).toBeNull();

    fireEvent.click(screen.getByTestId("job-link-yes"));
    await screen.findByText(opening);
    expect(posts("/job-link/choice")[0][1]).toEqual({ job_id: JOB, choice: "yes" });
    expect(posts("/chat/opening")).toHaveLength(1);
    expect(screen.queryByTestId("job-link-prompt")).toBeNull();
  });

  it("moves the job to Tracked Jobs on a yes", async () => {
    start();
    await applyAndReturn("Data Analyst");
    newJobs = [otherJob];
    fireEvent.click(screen.getByTestId("job-link-yes"));
    await waitFor(() => expect(screen.getByTestId("tracked-count").textContent).toBe("1"));
    expect(posts("/jobs/rec-1/track")).toHaveLength(1);
    await screen.findByText("Apply Engineer");
    expect(screen.queryByText("Apply Data Analyst")).toBeNull();
  });

  it("only closes on cancel: no tracking and no message from Eve", async () => {
    start();
    await applyAndReturn("Data Analyst");
    fireEvent.click(screen.getByTestId("job-link-cancel"));
    await waitFor(() => expect(screen.queryByTestId("job-link-prompt")).toBeNull());
    await act(async () => {});
    expect(posts("/job-link/choice")[0][1]).toEqual({ job_id: JOB, choice: "cancel" });
    expect(posts("/chat/")).toHaveLength(0);
    expect(posts("/track")).toHaveLength(0);
    expect(screen.getByTestId("tracked-count").textContent).toBe("0");
    expect(screen.getByText("Apply Data Analyst")).toBeTruthy();
  });

  it("stays quiet when the page is reloaded after a cancel", async () => {
    chat = { messages: [], returning_after_break: true };
    jobLink = { ...jobLink, pending: false, choice: "cancel" };
    start();
    await screen.findByText("Apply Data Analyst");
    await waitFor(() => expect(screen.getByTestId("chat").dataset.ready).toBe("true"));
    await act(async () => {});
    expect(posts("/chat/")).toHaveLength(0);
  });

  it("closes at once on a yes and shows Eve typing until her greeting", async () => {
    start();
    await applyAndReturn("Data Analyst");
    const respond = axios.post.getMockImplementation();
    const waiting = {};
    axios.post.mockImplementation((url) => {
      const step = ["/track", "/choice", "/chat/opening"].find((part) => url.endsWith(part));
      if (!step) return respond(url);
      return new Promise((resolve) => {
        waiting[step] = () => resolve(respond(url));
      });
    });
    const typing = () => screen.getByTestId("chat").dataset.typing;
    expect(typing()).toBe("false");
    fireEvent.click(screen.getByTestId("job-link-yes"));
    expect(screen.queryByTestId("job-link-prompt")).toBeNull();
    for (const step of ["/track", "/choice", "/chat/opening"]) {
      await waitFor(() => expect(waiting[step]).toBeTruthy());
      expect(typing()).toBe("true");
      await act(async () => waiting[step]());
    }
    await screen.findByText(opening);
    expect(typing()).toBe("false");
  });

  it("tries Eve's greeting once more when the first request fails", async () => {
    start();
    await applyAndReturn("Data Analyst");
    const respond = axios.post.getMockImplementation();
    let failed = false;
    axios.post.mockImplementation((url) => {
      if (url.endsWith("/chat/opening") && !failed) {
        failed = true;
        return Promise.reject(new Error("network"));
      }
      return respond(url);
    });
    fireEvent.click(screen.getByTestId("job-link-yes"));
    await screen.findByText(opening);
    expect(posts("/chat/opening")).toHaveLength(2);
  });

  it("brings the modal back when the answer could not be saved", async () => {
    start();
    await applyAndReturn("Data Analyst");
    axios.post.mockRejectedValueOnce(new Error("network"));
    fireEvent.click(screen.getByTestId("job-link-yes"));
    await waitFor(() => expect(screen.getByTestId("job-link-yes").disabled).toBe(false));
    expect(screen.getByTestId("chat").dataset.typing).toBe("false");
    expect(posts("/chat/opening")).toHaveLength(0);
  });

  it("keeps the usual question for every other job", async () => {
    start();
    await applyAndReturn("Engineer");
    expect(screen.getByTestId("application-follow-up-modal")).toBeTruthy();
    expect(screen.queryByTestId("job-link-prompt")).toBeNull();
  });

  it("lets Eve start when they dismiss the job they came for", async () => {
    start();
    const dismiss = await screen.findByText("Dismiss Data Analyst");
    jobLink = { ...jobLink, pending: false };
    fireEvent.click(dismiss);
    await waitFor(() => expect(posts("/chat/opening")).toHaveLength(1));
  });

  it("delivers a greeting still due even when a chat exists", async () => {
    chat = { messages: [{ role: "assistant", content: "Earlier message" }] };
    jobLink = { ...jobLink, pending: false, choice: "yes", greeting_due: true };
    start();
    await screen.findByText(opening);
    expect(screen.getByText("Earlier message")).toBeTruthy();
  });

  it("holds the weak-profile popup until the visit after a yes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      start();
      await screen.findByText("Apply Data Analyst");
      await act(async () => vi.advanceTimersByTime(2000));
      expect(screen.queryByTestId("weak-profile-popup")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows the popup on a later visit once they said yes", async () => {
    jobLink = { ...jobLink, pending: false, choice: "yes" };
    start();
    await screen.findByTestId("weak-profile-popup", {}, { timeout: 2000 });
  });

  it("changes nothing for a direct sign-in", async () => {
    opening = "Hi Priya, thanks for sharing your resume.";
    start({ context: null });
    await screen.findByText(opening);
    expect(axios.get.mock.calls.some(([url]) => url.includes("/job-link"))).toBe(false);
    expect(screen.getByTestId("active-tab").textContent).toBe("profile");
    await screen.findByTestId("weak-profile-popup", {}, { timeout: 2000 });
    expect(loadOnboardingState().applicationContext).toBeNull();
  });
});
