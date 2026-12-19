import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";

import Onboarding from "../Onboarding";
import { loadOnboardingState, saveOnboardingState } from "../../lib/onboardingStorage";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const mockNavigate = vi.fn();

vi.mock("react-router-dom", () => ({
  useNavigate: () => mockNavigate,
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
}), { virtual: true });

vi.mock("../../components/onboarding/VoiceIntake", () => ({
  default: () => <div data-testid="voice-intake-mock" />,
}));

function renderOnboarding() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = ReactDOM.createRoot(container);
  act(() => root.render(<Onboarding />));
  return { container, unmount: () => act(() => { root.unmount(); container.remove(); }) };
}

async function waitForSelector(container, selector, attempts = 20) {
  for (let index = 0; index < attempts; index += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 25));
    });
    const element = container.querySelector(selector);
    if (element) return element;
  }
  return null;
}

describe("Want to pick this up later screen", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    document.body.innerHTML = "";
  });

  it("restores the pause screen with the authoritative persisted percentage", () => {
    saveOnboardingState({
      step: 4,
      authenticated: true,
      candidateId: "candidate-1",
      candidateToken: "candidate-token",
      voicePausePending: true,
      voiceResumeAllowed: true,
      voiceIntakeCompleted: false,
      parsedProfile: { name: "Ada Lovelace", profile_strength_percent: 58 },
    });
    localStorage.setItem("eve_onboarding_v1", JSON.stringify({ ...loadOnboardingState(), voiceResumeAllowed: true }));
    const view = renderOnboarding();

    expect(view.container.querySelector('[data-testid="onboarding-voice-pause"]')).toBeTruthy();
    expect(view.container.textContent).toContain("Your profile is at 58%.");
    expect(view.container.querySelector('[aria-label="Profile strength 58%"] [style*="width: 58%"]')).toBeTruthy();
    expect(view.container.querySelector('[data-testid="onboarding-continue-in-chat"]')).toBeTruthy();
    expect(view.container.querySelector('[data-testid="onboarding-resume-call"]')).toBeTruthy();
    view.unmount();
  });

  it("continues to the existing Summary page without opening Dashboard directly", async () => {
    saveOnboardingState({
      step: 4,
      authenticated: true,
      candidateId: "candidate-1",
      candidateToken: "candidate-token",
      voicePausePending: true,
      voiceIntakeCompleted: false,
      voiceIntakeProgress: 3,
      parsedProfile: {
        name: "Ada Lovelace",
        current_role: "Principal Engineer",
        voice_intake_summary_source: {
          current_role: "Principal Engineer",
          preferred_roles: ["A role building reliable products"],
        },
      },
    });
    const view = renderOnboarding();
    act(() => view.container.querySelector('[data-testid="onboarding-continue-in-chat"]').click());
    expect(await waitForSelector(view.container, '[data-testid="onboarding-summary-list"]')).toBeTruthy();
    expect(mockNavigate).not.toHaveBeenCalledWith("/dashboard");
    expect(view.container.querySelector('[data-testid="onboarding-summary-list"]').textContent).toContain("Principal Engineer");
    expect(view.container.querySelector('[data-testid="onboarding-summary-list"]').textContent).toContain("A role building reliable products");
    expect(view.container.querySelector('[data-testid="voice-intake-partial-banner"]')).toBeTruthy();
    expect(loadOnboardingState()).toMatchObject({
      candidateId: "candidate-1",
      candidateToken: "candidate-token",
      voiceIntakeProgress: 3,
      voicePausePending: false,
    });
    act(() => view.container.querySelector('[data-testid="onboarding-enter-dashboard"]').click());
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard");
    view.unmount();
  });

  it("returns to the existing Voice Intake step without resetting saved progress", async () => {
    saveOnboardingState({ step: 4, authenticated: true, candidateId: "candidate-1", candidateToken: "candidate-token", voicePausePending: true, voiceResumeAllowed: true, voiceIntakeProgress: 3 });
    localStorage.setItem("eve_onboarding_v1", JSON.stringify({ ...loadOnboardingState(), voiceResumeAllowed: true }));
    const view = renderOnboarding();
    await act(async () => {
      view.container.querySelector('[data-testid="onboarding-resume-call"]').click();
      await new Promise((resolve) => setTimeout(resolve, 500));
    });
    expect(view.container.querySelector('[data-testid="voice-intake-mock"]')).toBeTruthy();
    expect(loadOnboardingState()).toMatchObject({ voicePausePending: false, voiceIntakeProgress: 3 });
    view.unmount();
  });
});
