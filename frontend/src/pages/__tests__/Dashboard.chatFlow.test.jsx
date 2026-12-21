import React from "react";
import { act } from "react";
import axios from "axios";
import { render } from "@testing-library/react";

import Dashboard from "../Dashboard";
import { saveOnboardingState } from "../../lib/onboardingStorage";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let mockVoiceIntakeOnComplete = null;
let mockVoiceIntakeProps = null;
let lastLivingProfileProps = null;

vi.mock("react-router-dom", () => ({
  useNavigate: () => jest.fn(),
  useSearchParams: () => [new URLSearchParams(), jest.fn()],
}), { virtual: true });

vi.mock("../../components/Sidebar", () => ({ default: () => <div data-testid="sidebar" /> }));
vi.mock("../../components/SwipeJobCard", () => ({ default: () => <div data-testid="jobs-deck" /> }));
vi.mock("../../components/onboarding/VoiceIntake", () => ({ default: (props) => {
  mockVoiceIntakeProps = props;
  mockVoiceIntakeOnComplete = props.onComplete;
  return <div data-testid="voice-intake" />;
}}));
let mockUndoResult = null;
vi.mock("../../components/ChatHub", () => ({ default: (props) => (
  <div
    data-testid="chat-hub"
    data-sending={props.sending ? "true" : "false"}
    data-progress={props.progressLabel || ""}
    data-pause-locked={props.pauseLocked ? "true" : "false"}
  >
    <div data-testid="chat-transcript">
      {(props.chats || []).map((chat) => (
        <div key={chat.id} data-sender={chat.sender} data-profile-edit={chat.profileEdit ? (chat.profileEdit.status === "undo_options" ? "undo" : "applied") : undefined}>{chat.content}</div>
      ))}
    </div>
    <input
      data-testid="chat-text-input"
      value={props.inputValue || ""}
      onChange={(e) => props.setInputValue?.(e.target.value)}
    />
    <button data-testid="chat-send-btn" onClick={(e) => props.onSend?.(e)}>
      send
    </button>
    <button type="button" data-testid="mock-undo" onClick={() => { mockUndoResult = props.onUndoProfileEdits?.(["edit-1"]); }}>
      undo
    </button>
    {props.onMicClick && (
      <button data-testid="chat-mic-btn" onClick={props.onMicClick}>
        mic
      </button>
    )}
  </div>
)}));
vi.mock("../../components/LivingProfile", () => ({ __esModule: true, default: (props) => {
  lastLivingProfileProps = props;
  return <div data-testid="living-profile" />;
}, JobsTab: () => <div data-testid="jobs-deck" /> }));
vi.mock("react-resizable-panels", () => ({
  PanelGroup: ({ children }) => <div>{children}</div>,
  Panel: ({ children }) => <div>{children}</div>,
  PanelResizeHandle: () => <div />,
}));
vi.mock("sonner", () => ({ Toaster: () => null, toast: { error: jest.fn(), success: jest.fn() } }));

function makeProfile(overrides = {}) {
  return {
    photo_url: null,
    name: "Test User",
    email: "test@example.com",
    phone: "",
    headline: "Engineer",
    location: "NYC",
    bio: "",
    experience: [],
    education: [],
    keySkills: ["Product", "Strategy"],
    experience_years: 2,
    availability: "",
    preferred_roles: [],
    certifications: [],
    additional_information: "",
    profile_strength_percent: 55,
    profile_strength_label: "Developing",
    voice_intake_resume: {
      status: "completed",
      has_open_question: false,
      current_question: "",
      next_question: "",
    },
    ...overrides,
  };
}

function mockRequests(profileResponses) {
  let profileCallCount = 0;
  axios.get.mockImplementation((url) => {
    if (url.includes("/profile")) {
      const index = Math.min(profileCallCount, profileResponses.length - 1);
      profileCallCount += 1;
      return Promise.resolve({ data: profileResponses[index] });
    }
    if (url.includes("/chat")) return Promise.resolve({ data: { messages: [] } });
    if (url.includes("/opportunities") || url.includes("/notifications")) return Promise.resolve({ data: [] });
    if (url.includes("/jobs")) return Promise.resolve({ data: [{ id: "job-1", company: "Acme" }] });
    if (url.includes("/documents")) return Promise.resolve({ data: { resume: null, certificates: [] } });
    return Promise.resolve({ data: {} });
  });
}

// Routes chat replies in order; Eve's opening request gets its own answer so
// it never consumes a reply meant for a candidate message.
function mockChatReplies(replies, opening = { reply: "What roles interest you next?", created: true }) {
  const queue = [...replies];
  axios.post.mockImplementation((url) => {
    if (url.includes("/chat/opening")) return Promise.resolve({ data: opening });
    if (url.includes("/chat/jobs-ready")) return Promise.resolve({ data: { reply: null, created: false } });
    if (url.includes("/chat/check-in")) return Promise.resolve({ data: { reply: null, created: false } });
    return Promise.resolve(queue.shift());
  });
}

function chatTurnCalls() {
  return axios.post.mock.calls.filter(([url]) => !url.includes("/chat/opening") && !url.includes("/chat/jobs-ready") && !url.includes("/chat/check-in"));
}

function renderDashboard() {
  return render(<Dashboard />);
}

async function waitForSelector(container, selector) {
  for (let i = 0; i < 20; i += 1) {
    await act(async () => { await Promise.resolve(); });
    const node = container.querySelector(selector);
    if (node) return node;
  }
  throw new Error(`Timed out waiting for ${selector}`);
}

async function waitForCondition(predicate) {
  for (let i = 0; i < 20; i += 1) {
    await act(async () => { await Promise.resolve(); });
    if (predicate()) return true;
  }
  throw new Error("Timed out waiting for condition");
}

function setInputValue(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("Dashboard chat flow regressions", () => {
  let renderResult;

  beforeEach(() => {
    localStorage.clear();
    jest.clearAllMocks();
    mockVoiceIntakeOnComplete = null;
    mockVoiceIntakeProps = null;
    lastLivingProfileProps = null;
    jest.useFakeTimers();
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true });
  });

  afterEach(() => {
    renderResult?.unmount?.();
    renderResult = null;
    jest.clearAllTimers();
    jest.useRealTimers();
  });

  it("reuses the candidate chat session after a page refresh", async () => {
    mockRequests([makeProfile()]);
    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');

    const firstChatRequest = axios.get.mock.calls.find(([url]) => url.includes("/chat"));
    expect(firstChatRequest?.[1]?.params?.session_id).toBeTruthy();
    renderResult.unmount();
    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');

    const chatRequests = axios.get.mock.calls.filter(([url]) => url.includes("/chat"));
    expect(chatRequests.at(-1)?.[1]?.params?.session_id).toBe(
      firstChatRequest[1].params.session_id,
    );
  });

  it("passes the refreshed incomplete resume to VoiceIntake and auto-starts once", async () => {
    const resume = {
      status: "in_progress",
      has_open_question: true,
      current_question: "What kind of role are you targeting next?",
      next_question: "What kind of role are you targeting next?",
      completed_turns: [{ question: "What skills do you use?", answer: "React" }],
    };
    mockRequests([makeProfile(), makeProfile({ voice_intake_resume: resume })]);
    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');

    await act(async () => {
      renderResult.container.querySelector('[data-testid="chat-mic-btn"]').click();
      await Promise.resolve();
    });
    await waitForSelector(renderResult.container, '[data-testid="voice-intake"]');

    expect(mockVoiceIntakeProps.autoStart).toBe(true);
    expect(mockVoiceIntakeProps.unrestrictedEndCall).toBe(true);
    expect(mockVoiceIntakeProps.candidateProfile.voice_intake_resume).toEqual(resume);
  });

  it("does not auto-start completed VoiceIntake and ignores repeated clicks while refreshing", async () => {
    let resolveProfile;
    axios.get.mockImplementation((url) => {
      if (url.includes("/profile")) {
        return new Promise((resolve) => { resolveProfile = resolve; });
      }
      if (url.includes("/chat")) return Promise.resolve({ data: { messages: [] } });
      if (url.includes("/documents")) return Promise.resolve({ data: { resume: null, certificates: [] } });
      return Promise.resolve({ data: {} });
    });
    renderResult = renderDashboard();
    await act(async () => { await Promise.resolve(); });
    const mic = renderResult.container.querySelector('[data-testid="chat-mic-btn"]');
    expect(mic).toBeTruthy();
    mic.click();
    mic.click();
    await act(async () => {
      resolveProfile({ data: makeProfile({ voice_intake_resume: { status: "completed", has_open_question: false } }) });
      await Promise.resolve();
    });
    await waitForSelector(renderResult.container, '[data-testid="voice-intake"]');
    expect(mockVoiceIntakeProps.autoStart).toBe(false);
    expect(axios.get.mock.calls.filter(([url]) => url.includes("/profile")).length).toBe(2);
    axios.get.mockReset();
  });

  it("does not launch VoiceIntake from stale profile data when refresh fails", async () => {
    const previousGetImplementation = axios.get.getMockImplementation();
    let profileCallCount = 0;
    const staleResume = {
      status: "in_progress",
      has_open_question: true,
      current_question: "Stale question",
      completed_turns: [{ question: "Old question", answer: "Old answer" }],
    };
    axios.get.mockImplementation((url) => {
      if (url.includes("/profile")) {
        profileCallCount += 1;
        return profileCallCount === 1
          ? Promise.resolve({ data: makeProfile({ voice_intake_resume: staleResume }) })
          : Promise.reject(new Error("profile unavailable"));
      }
      if (url.includes("/chat")) return Promise.resolve({ data: { messages: [] } });
      if (url.includes("/documents")) return Promise.resolve({ data: { resume: null, certificates: [] } });
      return Promise.resolve({ data: {} });
    });

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="chat-mic-btn"]');

    await act(async () => {
      renderResult.container.querySelector('[data-testid="chat-mic-btn"]').click();
      await Promise.resolve();
    });

    expect(renderResult.container.querySelector('[data-testid="voice-intake"]')).toBeNull();
    expect(mockVoiceIntakeProps).toBeNull();
    if (previousGetImplementation) {
      axios.get.mockImplementation(previousGetImplementation);
    } else {
      axios.get.mockReset();
    }
  });

  it("Maybe Later -> Jobs for You -> Chat with Eve shows ChatHub and mic, not VoiceIntake", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    mockRequests([
      makeProfile({
        profile_strength_percent: 55,
        profile_strength_label: "Developing",
        voice_intake_resume: {
          status: "in_progress",
          has_open_question: true,
          current_question: "What is your current role?",
          next_question: "",
        },
      }),
    ]);
    renderResult = renderDashboard();

    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    act(() => {
      jest.advanceTimersByTime(900);
    });

    const dismissBtn = await waitForSelector(renderResult.container, '[data-testid="weak-profile-dismiss-btn"]');
    act(() => {
      dismissBtn.click();
    });

    expect(renderResult.container.querySelector('[data-testid="jobs-deck"]')).toBeNull();
    expect(renderResult.container.querySelector('[data-testid="voice-intake"]')).toBeNull();

    act(() => {
      Array.from(renderResult.container.querySelectorAll("button")).find((b) =>
        b.textContent?.includes("Chat with Eve")
      )?.click();
    });

    expect(await waitForSelector(renderResult.container, '[data-testid="chat-hub"]')).toBeTruthy();
    expect(renderResult.container.querySelector('[data-testid="chat-mic-btn"]')).toBeTruthy();
    expect(renderResult.container.querySelector('[data-testid="resume-voice-intake"]')).toBeNull();
    expect(renderResult.container.querySelector('[data-testid="voice-intake"]')).toBeNull();
  });

  it("Chat and Voice intake updates both land in the right panel without duplicating existing skills", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    mockRequests([
      makeProfile({
        profile_strength_percent: 90,
        keySkills: ["Product", "Strategy"],
        additional_information: "Enjoys building products",
      }),
      makeProfile({
        profile_strength_percent: 90,
        profile_strength_label: "Strong",
        keySkills: ["Product", "Strategy", "React"],
        additional_information: "Enjoys building products",
      }),
      makeProfile({
        profile_strength_percent: 90,
        profile_strength_label: "Strong",
        keySkills: ["Product", "Strategy", "React", "Leadership"],
        additional_information: "Enjoys building products",
        voice_intake_resume: {
          status: "completed",
          has_open_question: false,
          current_question: "",
          next_question: "",
        },
      }),
    ]);

    axios.post.mockImplementation((url) => {
      if (url.includes("/chat")) {
        return Promise.resolve({
          data: {
            reply: "Absolutely, I added React.",
            profile_updates: {
              keySkills: ["Product", "React"],
              additional_information: "Enjoys building products",
            },
          },
        });
      }

      return Promise.resolve({ data: {} });
    });

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="jobs-deck"]');

    act(() => {
      Array.from(renderResult.container.querySelectorAll("button")).find((b) =>
        b.textContent?.includes("Chat with Eve")
      )?.click();
    });

    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    expect(renderResult.container.querySelector('[data-testid="chat-mic-btn"]')).toBeTruthy();

    act(() => {
      setInputValue(renderResult.container.querySelector('[data-testid="chat-text-input"]'), "Please add React to my profile");
    });
    act(() => {
      renderResult.container.querySelector('[data-testid="chat-send-btn"]').click();
    });

    await waitForCondition(
      () =>
        Array.isArray(lastLivingProfileProps?.userProfile?.keySkills) &&
        lastLivingProfileProps.userProfile.keySkills.includes("React")
    );
    expect(lastLivingProfileProps.userProfile.keySkills).toEqual(["Product", "Strategy", "React"]);
    expect(lastLivingProfileProps.userProfile.additional_information).toBe("Enjoys building products");

    act(() => {
      renderResult.container.querySelector('[data-testid="chat-mic-btn"]').click();
    });
    await waitForSelector(renderResult.container, '[data-testid="voice-intake"]');

    await act(async () => {
      mockVoiceIntakeOnComplete?.({
        status: "completed",
        profile_updates: {
          keySkills: ["Product", "Strategy", "React", "Leadership"],
          additional_information: "Enjoys building products",
        },
      });
      await Promise.resolve();
    });

    await waitForCondition(
      () =>
        Array.isArray(lastLivingProfileProps?.userProfile?.keySkills) &&
        lastLivingProfileProps.userProfile.keySkills.includes("Leadership")
    );
    expect(lastLivingProfileProps.userProfile.keySkills).toEqual([
      "Product",
      "Strategy",
      "React",
      "Leadership",
    ]);
  });

  it("shows an applied chat edit immediately, before the background writer finishes, and marks it", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    const pendingWriter = { status: { requested_seq: 5, completed_seq: 4, failed_seq: 0 } };
    mockRequests([
      makeProfile({ profile_strength_percent: 90, headline: "Engineer at Viral Bug", eve_ai: pendingWriter }),
      makeProfile({ profile_strength_percent: 90, headline: "Engineer at Pontis", eve_ai: pendingWriter }),
    ]);
    const edit = {
      status: "applied",
      sections: ["profile-summary", "profile-work-experience"],
      problems: [],
      changes: [{
        section: null,
        label: "Everywhere on your profile",
        before: "Viral Bug",
        after: "Pontis",
        highlight: "Pontis",
        match: "substring",
      }],
    };
    mockChatReplies([{ data: { reply: "Done, Viral Bug is now Pontis everywhere.", profile_refresh_seq: 5, profile_edits: edit } }]);

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="jobs-deck"]');
    act(() => {
      Array.from(renderResult.container.querySelectorAll("button")).find((b) =>
        b.textContent?.includes("Chat with Eve")
      )?.click();
    });
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    act(() => {
      setInputValue(renderResult.container.querySelector('[data-testid="chat-text-input"]'), "Change my company from Viral Bug to Pontis");
      renderResult.container.querySelector('[data-testid="chat-send-btn"]').click();
    });

    // No timers advanced: the writer (completed_seq 4 < 5) is still running.
    await waitForCondition(() => lastLivingProfileProps?.userProfile?.headline === "Engineer at Pontis");
    await waitForCondition(() => Boolean(lastLivingProfileProps?.profileNavigationRequest?.highlights));
    expect(lastLivingProfileProps.profileNavigationRequest).toMatchObject({
      sections: ["profile-summary", "profile-work-experience"],
      highlights: [{ text: "Pontis", match: "substring" }],
      durationMs: 8000,
    });
    const eveReply = Array.from(renderResult.container.querySelectorAll('[data-sender="eve"]')).find((node) =>
      node.textContent.includes("Pontis everywhere")
    );
    expect(eveReply.getAttribute("data-profile-edit")).toBe("applied");
  });

  it("lists past edits for an undo request and restores only the picked ones", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    let undone = false;
    axios.get.mockImplementation((url) => {
      if (url.includes("/progress")) return Promise.resolve({ data: { status: "processing" } });
      if (url.includes("/profile")) {
        return Promise.resolve({
          data: makeProfile({
            profile_strength_percent: 90,
            headline: undone ? "AI Automation Engineer" : "Workflow Developer",
          }),
        });
      }
      if (url.includes("/chat")) return Promise.resolve({ data: { messages: [] } });
      if (url.includes("/jobs")) return Promise.resolve({ data: [{ id: "job-1", company: "Acme" }] });
      if (url.includes("/documents")) return Promise.resolve({ data: { resume: null, certificates: [] } });
      return Promise.resolve({ data: [] });
    });
    const undoChoices = {
      status: "undo_options",
      changes: [],
      sections: [],
      problems: [],
      undo_options: [{
        id: "edit-1",
        label: "Workflow Developer at Viral Bug · title",
        before: "AI Automation Engineer",
        after: "Workflow Developer",
        selected: true,
        exact: true,
        section: "profile-work-experience",
      }],
    };
    let undoBody = null;
    axios.post.mockImplementation((url, body) => {
      if (url.includes("/chat/opening")) return Promise.resolve({ data: { reply: "Hi", created: true } });
      if (url.includes("/profile-edits/undo")) {
        undoBody = body;
        undone = true;
        return Promise.resolve({
          data: {
            reply: "Done, I've undone: Workflow Developer at Viral Bug · title.",
            profile_refresh_seq: null,
            profile_edits: {
              status: "applied",
              sections: ["profile-work-experience"],
              problems: [],
              changes: [{
                section: "profile-work-experience",
                label: "Undone: Workflow Developer at Viral Bug · title",
                before: "Workflow Developer",
                after: "AI Automation Engineer",
                highlight: "AI Automation Engineer",
                match: "substring",
              }],
            },
          },
        });
      }
      return Promise.resolve({ data: { reply: "Tick the changes to undo below.", profile_edits: undoChoices } });
    });

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="jobs-deck"]');
    act(() => {
      Array.from(renderResult.container.querySelectorAll("button")).find((b) =>
        b.textContent?.includes("Chat with Eve")
      )?.click();
    });
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    act(() => {
      setInputValue(renderResult.container.querySelector('[data-testid="chat-text-input"]'), "bring back my original experience");
      renderResult.container.querySelector('[data-testid="chat-send-btn"]').click();
    });
    await waitForSelector(renderResult.container, '[data-profile-edit="undo"]');
    // Asking to undo changes nothing on the profile by itself.
    expect(lastLivingProfileProps.userProfile.headline).toBe("Workflow Developer");

    await act(async () => {
      renderResult.container.querySelector('[data-testid="mock-undo"]').click();
      await mockUndoResult;
    });
    expect(undoBody).toEqual({ session_id: expect.any(String), edit_ids: ["edit-1"] });
    await waitForCondition(() => lastLivingProfileProps?.userProfile?.headline === "AI Automation Engineer");
    expect(lastLivingProfileProps.profileNavigationRequest).toMatchObject({
      sections: ["profile-work-experience"],
      highlights: [{ text: "AI Automation Engineer", match: "substring" }],
    });
    const confirmation = Array.from(renderResult.container.querySelectorAll('[data-sender="eve"]')).find((node) =>
      node.textContent.includes("Done, I've undone")
    );
    expect(confirmation.getAttribute("data-profile-edit")).toBe("applied");
    expect(renderResult.container.querySelector('[data-testid="chat-hub"]').getAttribute("data-sending")).toBe("false");
  });

  it("keeps the composer locked with live progress until the edited profile is on screen", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    let chatPosted = false;
    let resolveChat;
    let resolveEditedProfile;
    let progress = { status: "processing", stage: "reading", label: "Reading your message…" };
    const editedProfile = new Promise((resolve) => { resolveEditedProfile = resolve; });
    axios.get.mockImplementation((url) => {
      if (url.includes("/progress")) return Promise.resolve({ data: progress });
      if (url.includes("/profile")) {
        if (!chatPosted) return Promise.resolve({ data: makeProfile({ profile_strength_percent: 90, headline: "Engineer at Viral Bug" }) });
        return editedProfile;
      }
      if (url.includes("/chat")) return Promise.resolve({ data: { messages: [] } });
      if (url.includes("/jobs")) return Promise.resolve({ data: [{ id: "job-1", company: "Acme" }] });
      if (url.includes("/documents")) return Promise.resolve({ data: { resume: null, certificates: [] } });
      return Promise.resolve({ data: [] });
    });
    axios.post.mockImplementation((url) => {
      if (url.includes("/chat/opening")) return Promise.resolve({ data: { reply: "Hi", created: true } });
      chatPosted = true;
      return new Promise((resolve) => { resolveChat = resolve; });
    });

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="jobs-deck"]');
    act(() => {
      Array.from(renderResult.container.querySelectorAll("button")).find((b) =>
        b.textContent?.includes("Chat with Eve")
      )?.click();
    });
    const hub = () => renderResult.container.querySelector('[data-testid="chat-hub"]');
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    act(() => {
      setInputValue(renderResult.container.querySelector('[data-testid="chat-text-input"]'), "Change my company from Viral Bug to Pontis");
      renderResult.container.querySelector('[data-testid="chat-send-btn"]').click();
    });
    await waitForCondition(() => hub().dataset.sending === "true");

    // The backend reports its real stages while the request runs.
    await act(async () => { jest.advanceTimersByTime(600); });
    await waitForCondition(() => hub().dataset.progress === "Reading your message…");
    expect(hub().dataset.pauseLocked).toBe("false");
    progress = { status: "processing", stage: "saving", label: "Updating your profile…" };
    await act(async () => { jest.advanceTimersByTime(600); });
    await waitForCondition(() => hub().dataset.progress === "Updating your profile…");
    expect(hub().dataset.pauseLocked).toBe("true");

    // The reply arrives, but the edited profile has not loaded yet: still locked.
    await act(async () => {
      resolveChat({ data: {
        reply: "Done, Viral Bug is now Pontis everywhere.",
        profile_refresh_seq: 0,
        profile_edits: {
          status: "applied",
          sections: ["profile-work-experience"],
          problems: [],
          changes: [{ label: "Everywhere on your profile", before: "Viral Bug", after: "Pontis", highlight: "Pontis", match: "substring" }],
        },
      } });
    });
    await waitForCondition(() => hub().dataset.progress === "Showing the change on your profile…");
    expect(hub().dataset.sending).toBe("true");

    await act(async () => {
      resolveEditedProfile({ data: makeProfile({ profile_strength_percent: 90, headline: "Engineer at Pontis" }) });
    });
    await waitForCondition(() => hub().dataset.sending === "false");
    expect(lastLivingProfileProps.userProfile.headline).toBe("Engineer at Pontis");
    expect(hub().dataset.progress).toBe("");
  });

  it("persists a certification deletion and refreshes the right profile panel from backend data", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    mockRequests([
      makeProfile({ profile_strength_percent: 90, certifications: ["AWS Certificate", "PMP"] }),
      makeProfile({ profile_strength_percent: 90, certifications: ["PMP"] }),
    ]);
    axios.post.mockResolvedValue({
      data: {
        reply: "AWS Certificate has been removed.",
        profile_updates: { profile_deletions: { certifications: ["AWS Certificate"] } },
      },
    });

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="jobs-deck"]');
    act(() => {
      Array.from(renderResult.container.querySelectorAll("button")).find((b) =>
        b.textContent?.includes("Chat with Eve")
      )?.click();
    });
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');

    act(() => {
      setInputValue(renderResult.container.querySelector('[data-testid="chat-text-input"]'), "Remove AWS Certificate from Certifications");
      renderResult.container.querySelector('[data-testid="chat-send-btn"]').click();
    });

    await waitForCondition(() => lastLivingProfileProps?.userProfile?.certifications?.length === 1);
    expect(lastLivingProfileProps.userProfile.certifications).toEqual(["PMP"]);
    expect(axios.get.mock.calls.some(([url]) => url.includes("/candidate/cand-123/profile"))).toBe(true);
  });

  it("shows Eve's one-time jobs-ready note in the chat once matches load", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    mockRequests([makeProfile({ profile_strength_percent: 90 })]);
    const note = "I went through openings from 112 company career sites and picked the strongest matches for your profile. They're waiting for you in the New jobs tab. Want me to walk you through the top few?";
    axios.post.mockImplementation((url) => {
      if (url.includes("/chat/opening")) return Promise.resolve({ data: { reply: "What roles interest you next?", created: true } });
      if (url.includes("/chat/jobs-ready")) return Promise.resolve({ data: { reply: note, created: true, kind: "jobs_ready" } });
      return Promise.resolve({ data: {} });
    });

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="jobs-deck"]');
    act(() => {
      Array.from(renderResult.container.querySelectorAll("button")).find((b) => b.textContent?.includes("Chat with Eve"))?.click();
    });
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    await waitForCondition(() => renderResult.container.textContent.includes("112 company career sites"));

    const calls = axios.post.mock.calls.filter(([url]) => url.includes("/chat/jobs-ready"));
    expect(calls).toHaveLength(1);
    expect(calls[0][0]).toContain("/candidate/cand-123/chat/jobs-ready");
    expect(calls[0][2].params.session_id).toBeTruthy();
    expect(calls[0][2].__eveSilentError).toBe(true);
  });

  it("asks Eve to check in after 30 quiet minutes and shows her note", async () => {
    mockRequests([makeProfile()]);
    const note = "Your profile is at 55% now. What were you up to between Infosys and Wipro?";
    axios.post.mockImplementation((url) => {
      if (url.includes("/chat/opening")) return Promise.resolve({ data: { reply: "What roles interest you next?", created: true } });
      if (url.includes("/chat/check-in")) return Promise.resolve({ data: { reply: note, created: true, kind: "check_in" } });
      return Promise.resolve({ data: { reply: null, created: false } });
    });

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    await waitForCondition(() => renderResult.container.textContent.includes("What roles interest you next?"));
    const checkIns = () => axios.post.mock.calls.filter(([url]) => url.includes("/chat/check-in"));

    await act(async () => { jest.advanceTimersByTime(29 * 60 * 1000); });
    expect(checkIns()).toHaveLength(0);

    await act(async () => { jest.advanceTimersByTime(60 * 1000); });
    await waitForCondition(() => renderResult.container.textContent.includes("between Infosys and Wipro"));
    expect(checkIns()).toHaveLength(1);
    expect(checkIns()[0][0]).toContain("/candidate/cand-123/chat/check-in");
    expect(checkIns()[0][2].params.session_id).toBeTruthy();
    expect(checkIns()[0][2].__eveSilentError).toBe(true);
  });

  it("waits another 30 minutes when no check-in is due", async () => {
    mockRequests([makeProfile()]);
    axios.post.mockImplementation((url) => {
      if (url.includes("/chat/opening")) return Promise.resolve({ data: { reply: "What roles interest you next?", created: true } });
      return Promise.resolve({ data: { reply: null, created: false } });
    });

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    await waitForCondition(() => renderResult.container.textContent.includes("What roles interest you next?"));
    const checkIns = () => axios.post.mock.calls.filter(([url]) => url.includes("/chat/check-in"));

    await act(async () => { jest.advanceTimersByTime(30 * 60 * 1000); });
    await waitForCondition(() => checkIns().length === 1);
    await act(async () => { jest.advanceTimersByTime(29 * 60 * 1000); });
    expect(checkIns()).toHaveLength(1);
    await act(async () => { jest.advanceTimersByTime(60 * 1000); });
    await waitForCondition(() => checkIns().length === 2);
  });

  it("reloads New jobs when Eve finds fresh matches, now or after a slow search", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    mockRequests([makeProfile({ profile_strength_percent: 90 })]);
    mockChatReplies([
      {
        data: {
          reply: "I've found 4 new matches. Want me to walk you through them?",
          jobs_refresh: "done",
        },
      },
      { data: { reply: "I'm still searching. Anything else?", jobs_refresh: "pending" } },
    ]);
    const jobListCalls = () =>
      axios.get.mock.calls.filter(([url]) => url.endsWith("/candidate/cand-123/jobs")).length;

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="jobs-deck"]');
    act(() => {
      Array.from(renderResult.container.querySelectorAll("button"))
        .find((b) => b.textContent?.includes("Chat with Eve"))
        ?.click();
    });
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    const input = renderResult.container.querySelector('[data-testid="chat-text-input"]');
    const send = renderResult.container.querySelector('[data-testid="chat-send-btn"]');

    let before = jobListCalls();
    act(() => {
      setInputValue(input, "show me better jobs");
      send.click();
    });
    await waitForCondition(() => renderResult.container.textContent.includes("4 new matches"));
    await waitForCondition(() => jobListCalls() > before);

    act(() => {
      setInputValue(input, "show me different jobs");
      send.click();
    });
    await waitForCondition(() => renderResult.container.textContent.includes("still searching"));
    before = jobListCalls();
    await act(async () => {
      jest.advanceTimersByTime(45000);
    });
    await waitForCondition(() => jobListCalls() > before);
    before = jobListCalls();
    await act(async () => {
      jest.advanceTimersByTime(45000);
    });
    await waitForCondition(() => jobListCalls() > before);
  });

  it("renders a fresh Eve reply for a new salary message instead of replaying the prior reply", async () => {
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true, activeTab: "jobs" });
    mockRequests([
      makeProfile({ profile_strength_percent: 90 }),
      makeProfile({ profile_strength_percent: 90, salary_expectation: "7-10 LPA" }),
    ]);
    mockChatReplies([
      { data: { reply: "AWS Certificate has been removed.", profile_updates: null } },
      { data: { reply: "I've noted your expected salary of 7-10 LPA.", profile_updates: { salary_expectation: "7-10 LPA" } } },
    ]);

    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="jobs-deck"]');
    act(() => {
      Array.from(renderResult.container.querySelectorAll("button")).find((b) => b.textContent?.includes("Chat with Eve"))?.click();
    });
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    const input = renderResult.container.querySelector('[data-testid="chat-text-input"]');
    const send = renderResult.container.querySelector('[data-testid="chat-send-btn"]');

    act(() => { setInputValue(input, "Remove AWS Certificate from Certifications"); send.click(); });
    await waitForCondition(() => renderResult.container.textContent.includes("AWS Certificate has been removed."));
    act(() => { setInputValue(input, "I am expecting 7-10 LPA"); send.click(); });
    await waitForCondition(() => renderResult.container.textContent.includes("I've noted your expected salary of 7-10 LPA."));

    const secondRequest = chatTurnCalls()[1][1];
    expect(secondRequest.messages.at(-1)).toEqual({ role: "user", content: "I am expecting 7-10 LPA" });
    expect(renderResult.container.querySelector('[data-testid="chat-transcript"]').textContent).toContain("7-10 LPA");
  });

  it("does not render missing-question suggestions in Eve chat", async () => {
    mockRequests([makeProfile({
      missing_questions: [{
        topic_id: "expected_salary",
        question: "What salary range are you targeting?",
        status: "NOT_ASKED",
      }],
    })]);
    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');

    expect(renderResult.container.querySelector('[data-testid="chat-suggestion"]')).toBeNull();
    expect(chatTurnCalls()).toHaveLength(0);
  });

  it("shows Eve's generated opening instead of a fixed missing-question greeting", async () => {
    mockRequests([makeProfile({
      missing_questions: [{
        topic_id: "expected_salary",
        question: "What salary range are you targeting?",
        status: "NOT_ASKED",
      }],
    })]);
    mockChatReplies([], { reply: "Hi Asha, I read your resume. What drew you to payments work?", created: true });
    renderResult = renderDashboard();
    await waitForSelector(renderResult.container, '[data-testid="chat-hub"]');
    await waitForCondition(() => renderResult.container.textContent.includes("What drew you to payments work?"));

    expect(renderResult.container.textContent).not.toContain("What salary range are you targeting?");
    const [url, body, config] = axios.post.mock.calls.find(([called]) => called.includes("/chat/opening"));
    expect(url).toContain("/candidate/cand-123/chat/opening");
    expect(body).toBeNull();
    expect(config.__eveSilentError).toBe(true);
  });

  it("restores the persisted opening after a dashboard refresh", async () => {
    const opening = "What kind of role would feel new to you?";
    let saved = false;
    mockRequests([makeProfile()]);
    axios.get.mockImplementation((url) => {
      if (url.includes("/chat")) return Promise.resolve({ data: {
        messages: saved ? [{ role: "assistant", content: opening }] : [],
      } });
      if (url.includes("/profile")) return Promise.resolve({ data: makeProfile() });
      return Promise.resolve({ data: {} });
    });
    axios.post.mockImplementation((url) => {
      if (url.includes("/chat/opening")) {
        saved = true;
        return Promise.resolve({ data: { reply: opening, created: true } });
      }
      return Promise.resolve({ data: {} });
    });
    renderResult = renderDashboard();
    await waitForCondition(() => renderResult.container.textContent.includes(opening));
    renderResult.unmount();
    renderResult = renderDashboard();
    await waitForCondition(() => renderResult.container.textContent.includes(opening));
    expect(axios.post.mock.calls.filter(([url]) => url.includes("/chat/opening"))).toHaveLength(1);
  });
});

describe("Dashboard welcome back", () => {
  let renderResult;
  const history = [
    { role: "assistant", content: "What roles are you aiming for?" },
    { role: "user", content: "Backend roles in Pune." },
  ];

  beforeEach(() => {
    localStorage.clear();
    jest.clearAllMocks();
    jest.useFakeTimers();
    saveOnboardingState({ candidateId: "cand-123", isOpenToMatches: true });
  });

  afterEach(() => {
    renderResult?.unmount?.();
    renderResult = null;
    jest.clearAllTimers();
    jest.useRealTimers();
  });

  function mockHistory(returningAfterBreak) {
    mockRequests([makeProfile()]);
    const baseGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) => {
      if (url.endsWith("/chat")) {
        return Promise.resolve({ data: { messages: history, returning_after_break: returningAfterBreak } });
      }
      return baseGet(url, config);
    });
    axios.post.mockImplementation((url) => {
      if (url.includes("/chat/opening")) {
        return Promise.resolve({ data: { reply: "Welcome back! Has anything changed in what you want?", created: true } });
      }
      return Promise.resolve({ data: {} });
    });
  }

  it("adds Eve's welcome back after the restored conversation when returning after a break", async () => {
    mockHistory(true);
    renderResult = render(<Dashboard />);
    await waitForCondition(() => renderResult.container.textContent.includes("Welcome back!"));
    const messages = [...renderResult.container.querySelectorAll('[data-testid="chat-transcript"] > div')]
      .map((node) => node.textContent);
    expect(messages).toEqual([
      "What roles are you aiming for?",
      "Backend roles in Pune.",
      "Welcome back! Has anything changed in what you want?",
    ]);
    const [, body, config] = axios.post.mock.calls.find(([url]) => url.includes("/chat/opening"));
    expect(body).toBeNull();
    expect(config.__eveSilentError).toBe(true);
  });

  it("asks for Eve's after-call message when a call was made since the chat started", async () => {
    mockHistory(false);
    const baseGet = axios.get.getMockImplementation();
    axios.get.mockImplementation((url, config) => {
      if (url.endsWith("/chat")) {
        return Promise.resolve({
          data: { messages: history, returning_after_break: false, after_call: true },
        });
      }
      return baseGet(url, config);
    });
    axios.post.mockImplementation((url) => {
      if (url.includes("/chat/opening")) {
        return Promise.resolve({
          data: { reply: "Thanks for the call! What salary are you hoping for?", created: true },
        });
      }
      return Promise.resolve({ data: {} });
    });
    renderResult = render(<Dashboard />);
    await waitForCondition(() =>
      renderResult.container.textContent.includes("Thanks for the call!"),
    );
    const messages = [...renderResult.container.querySelectorAll('[data-testid="chat-transcript"] > div')].map(
      (node) => node.textContent,
    );
    expect(messages.at(-1)).toBe("Thanks for the call! What salary are you hoping for?");
  });

  it("adds Eve's after-call message as soon as a call from the dashboard ends", async () => {
    mockHistory(false);
    axios.post.mockImplementation((url) => {
      if (url.includes("/chat/opening")) {
        return Promise.resolve({
          data: { reply: "Thanks for the call! What salary are you hoping for?", created: true },
        });
      }
      return Promise.resolve({ data: {} });
    });
    renderResult = render(<Dashboard />);
    await waitForCondition(() => renderResult.container.textContent.includes("Backend roles in Pune."));
    expect(axios.post.mock.calls.filter(([url]) => url.includes("/chat/opening"))).toHaveLength(0);

    act(() => {
      renderResult.container.querySelector('[data-testid="chat-mic-btn"]').click();
    });
    await waitForSelector(renderResult.container, '[data-testid="voice-intake"]');
    await act(async () => {
      await mockVoiceIntakeOnComplete?.({ status: "completed" });
    });
    await waitForCondition(() =>
      renderResult.container.textContent.includes("Thanks for the call!"),
    );
    const calls = axios.post.mock.calls.filter(([url]) => url.includes("/chat/opening"));
    expect(calls).toHaveLength(1);
    expect(calls[0][0]).toContain("/candidate/cand-123/chat/opening");
    expect(calls[0][2].__eveSilentError).toBe(true);
  });

  it("does not ask for a welcome back during an ongoing conversation", async () => {
    mockHistory(false);
    renderResult = render(<Dashboard />);
    await waitForCondition(() => renderResult.container.textContent.includes("Backend roles in Pune."));
    for (let i = 0; i < 5; i += 1) {
      await act(async () => { await Promise.resolve(); });
    }
    expect(axios.post.mock.calls.filter(([url]) => url.includes("/chat/opening"))).toHaveLength(0);
    expect(renderResult.container.textContent).not.toContain("Welcome back!");
  });
});
