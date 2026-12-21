import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";
import axios from "axios";

import Onboarding, {
  RESUME_NETWORK_MESSAGE,
  RESUME_REUPLOAD_MESSAGE,
  RESUME_UNREADABLE_MESSAGE,
} from "../Onboarding";
import { saveOnboardingState, loadOnboardingState } from "../../lib/onboardingStorage";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const mockNavigate = vi.fn();

vi.mock("react-router-dom", () => ({
  useNavigate: () => mockNavigate,
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
}), { virtual: true });

vi.mock("../../components/onboarding/VoiceIntake", () => ({
  default: () => <div data-testid="voice-intake-mock" />,
}));

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

async function waitForSelector(container, selector, attempts = 20) {
  for (let index = 0; index < attempts; index += 1) {
    await flush();
    await new Promise((resolve) => setTimeout(resolve, 25));
    const element = container.querySelector(selector);
    if (element) return element;
  }
  return null;
}

function renderOnboarding() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = ReactDOM.createRoot(container);
  act(() => root.render(<Onboarding />));
  return {
    container,
    unmount: () => act(() => {
      root.unmount();
      container.remove();
    }),
  };
}

describe("Build Your Profile screen", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    document.body.innerHTML = "";
    axios.post.mockResolvedValue({
      data: { candidate_id: "candidate-1", candidate_token: "candidate-token", parsing_status: "pending" },
    });
    axios.get.mockResolvedValue({ data: { parsing_status: "pending" } });
    saveOnboardingState({
      step: 2,
      authenticated: true,
      candidateId: "candidate-1",
      candidateToken: "candidate-token",
      phoneDigits: "4155552671",
      countryCode: "US",
    });
  });

  it("appears immediately after upload acceptance and excludes the old loading UI", async () => {
    const view = renderOnboarding();
    const input = view.container.querySelector('[data-testid="onboarding-resume-input"]');
    const file = new File(["resume"], "resume.pdf", { type: "application/pdf" });
    Object.defineProperty(input, "files", { value: [file], configurable: true });
    await act(async () => input.dispatchEvent(new Event("change", { bubbles: true })));

    expect(view.container.querySelector('[data-testid="onboarding-build-profile"]')).toBeFalsy();
    await act(async () => view.container.querySelector('[data-testid="onboarding-continue-upload"]').click());
    expect(await waitForSelector(view.container, '[data-testid="onboarding-build-profile"]')).toBeTruthy();
    expect(view.container.querySelector('[data-testid="onboarding-parsing-typewriter"]')).toBeFalsy();
    expect(view.container.textContent).not.toContain("Your resume is just the baseline");
    expect(view.container.querySelector('[data-testid="onboarding-talk-to-eve"]').disabled).toBe(true);
    expect(view.container.querySelector('[data-testid="onboarding-type-instead"]')).toBeFalsy();
    view.unmount();
  });

  it("enables Talk to Eve only after completed status", async () => {
    axios.get.mockResolvedValue({ data: { parsing_status: "completed", name: "Ada Lovelace" } });
    const view = renderOnboarding();
    saveOnboardingState({ step: 3, authenticated: true, candidateId: "candidate-1", candidateToken: "candidate-token", resumeProcessingStatus: "pending" });
    view.unmount();
    const refreshed = renderOnboarding();
    expect(await waitForSelector(refreshed.container, '[data-testid="onboarding-build-profile"]')).toBeTruthy();
    expect(refreshed.container.querySelector('[data-testid="onboarding-talk-to-eve"]').disabled).toBe(false);
    expect(refreshed.container.querySelector('[data-testid="onboarding-type-instead"]')).toBeFalsy();
    expect(refreshed.container.querySelector('[data-testid="onboarding-parsing-typewriter"]')).toBeFalsy();
    refreshed.unmount();
  });

  it("keeps actions disabled and shows retry UI when processing fails", async () => {
    axios.get.mockResolvedValue({ data: { parsing_status: "failed", last_error: "parse failed" } });
    const view = renderOnboarding();
    saveOnboardingState({ step: 3, authenticated: true, candidateId: "candidate-1", candidateToken: "candidate-token", resumeProcessingStatus: "failed" });
    view.unmount();
    const refreshed = renderOnboarding();
    expect(await waitForSelector(refreshed.container, '[data-testid="resume-processing-error"]')).toBeTruthy();
    expect(refreshed.container.textContent).toContain("Eve is currently unavailable");
    expect(refreshed.container.querySelector('[data-testid="onboarding-talk-to-eve"]').disabled).toBe(true);
    expect(refreshed.container.querySelector('[data-testid="onboarding-type-instead"]')).toBeFalsy();
    expect(refreshed.container.querySelector('[data-testid="onboarding-parsing-typewriter"]')).toBeFalsy();
    refreshed.unmount();
  });

  it("tells the candidate when the resume has no readable text", async () => {
    axios.get.mockResolvedValue({
      data: {
        parsing_status: "failed",
        last_error: "We couldn't read any text in this resume. Please upload a text-based PDF or Word file, not a scanned image.",
      },
    });
    saveOnboardingState({ step: 3, authenticated: true, candidateId: "candidate-1", candidateToken: "candidate-token", resumeProcessingStatus: "failed" });
    const view = renderOnboarding();
    expect(await waitForSelector(view.container, '[data-testid="resume-processing-error"]')).toBeTruthy();
    expect(view.container.textContent).toContain(RESUME_UNREADABLE_MESSAGE);
    expect(view.container.textContent).not.toContain("Eve is currently unavailable");
    view.unmount();
  });

  it("sends the candidate back to choose the file when Retry has no stored copy", async () => {
    axios.get.mockResolvedValue({ data: { parsing_status: "failed", last_error: "parse failed" } });
    axios.post.mockRejectedValue({ response: { status: 404, data: { detail: "No stored resume is available to retry." } } });
    saveOnboardingState({ step: 3, authenticated: true, candidateId: "candidate-1", candidateToken: "candidate-token", resumeProcessingStatus: "failed" });
    const view = renderOnboarding();
    const retry = await waitForSelector(view.container, '[data-testid="resume-processing-retry"]');
    expect(retry).toBeTruthy();
    await act(async () => retry.click());
    expect(await waitForSelector(view.container, '[data-testid="onboarding-resume-input"]')).toBeTruthy();
    expect(axios.post).toHaveBeenCalledWith(
      expect.stringContaining("/candidate/candidate-1/resume-processing/retry"),
      {},
      expect.objectContaining({ __eveSilentError: true }),
    );
    expect(view.container.querySelector('[data-testid="resume-file-error"]').textContent).toBe(RESUME_REUPLOAD_MESSAGE);
    expect(loadOnboardingState()).toMatchObject({ step: 2, resumeProcessingStatus: null });
    view.unmount();
  });

  it("shows a connection message on the upload step when the upload gets no response", async () => {
    axios.post.mockRejectedValue(new Error("Network Error"));
    const view = renderOnboarding();
    const input = view.container.querySelector('[data-testid="onboarding-resume-input"]');
    const file = new File(["resume"], "resume.pdf", { type: "application/pdf" });
    Object.defineProperty(input, "files", { value: [file], configurable: true });
    await act(async () => input.dispatchEvent(new Event("change", { bubbles: true })));
    await act(async () => view.container.querySelector('[data-testid="onboarding-continue-upload"]').click());
    const error = await waitForSelector(view.container, '[data-testid="resume-file-error"]');
    expect(error).toBeTruthy();
    expect(error.textContent).toBe(RESUME_NETWORK_MESSAGE);
    view.unmount();
  });

  it("restores Build Your Profile after refresh without another parse request", () => {
    saveOnboardingState({
      step: 3,
      authenticated: true,
      candidateId: "candidate-1",
      candidateToken: "candidate-token",
      parsedProfile: { name: "Ada Lovelace", candidate_id: "candidate-1" },
    });
    const view = renderOnboarding();
    expect(view.container.querySelector('[data-testid="onboarding-build-profile"]')).toBeTruthy();
    expect(axios.post).not.toHaveBeenCalled();
    view.unmount();
  });

  it("opens existing Voice Intake and preserves the candidate handoff", async () => {
    saveOnboardingState({
      step: 3,
      authenticated: true,
      candidateId: "candidate-1",
      candidateToken: "candidate-token",
      parsedProfile: { name: "Ada Lovelace", candidate_id: "candidate-1" },
    });
    const view = renderOnboarding();
    act(() => view.container.querySelector('[data-testid="onboarding-talk-to-eve"]').click());
    await flush();
    expect(await waitForSelector(view.container, '[data-testid="voice-intake-mock"]')).toBeTruthy();
    expect(loadOnboardingState()).toMatchObject({ candidateId: "candidate-1", candidateToken: "candidate-token" });
    view.unmount();
  });

});
