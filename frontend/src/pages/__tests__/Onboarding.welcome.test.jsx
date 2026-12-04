import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";

import Onboarding, { getOnboardingDisplayName } from "../Onboarding";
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
  return {
    container,
    unmount: () => act(() => {
      root.unmount();
      container.remove();
    }),
  };
}

describe("Welcome screen first-time gating", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    document.body.innerHTML = "";
  });

  it("uses the authenticated name first and falls back to the parsed profile", () => {
    expect(getOnboardingDisplayName({ profile: { name: "Sai Vignesh" } })).toBe("Sai");
    expect(getOnboardingDisplayName({ parsedProfile: { name: "Ada Lovelace" } })).toBe("Ada");
    expect(getOnboardingDisplayName({ profile: { name: "  " } })).toBe("there");
  });

  it("appears for a first-time user, preserves auth state, and continues to phone", async () => {
    saveOnboardingState({
      authenticated: true,
      isFirstTime: true,
      profile: { name: "Ada Lovelace" },
      candidateId: "candidate-1",
      candidateToken: "candidate-token",
    });
    const view = renderOnboarding();

    expect(view.container.querySelector('[data-testid="onboarding-welcome"]')).toBeTruthy();
    expect(view.container.textContent).toContain("Hey Ada, I'm Eve.");
    expect(view.container.textContent).toContain("Let's go");
    expect(view.container.querySelector('[data-testid="onboarding-step-1"]')).toBeTruthy();

    await act(async () => {
      view.container.querySelector('[data-testid="onboarding-welcome-continue"]').click();
      await Promise.resolve();
    });

    expect(view.container.querySelector('[data-testid="onboarding-continue-phone"]')).toBeTruthy();
    expect(loadOnboardingState()).toMatchObject({
      welcomeSeen: true,
      candidateId: "candidate-1",
      candidateToken: "candidate-token",
    });
    view.unmount();
  });

  it("does not appear for a returning user and resumes the persisted step", () => {
    saveOnboardingState({ authenticated: true, isFirstTime: false, step: 2, candidateId: "candidate-2" });
    const view = renderOnboarding();

    expect(view.container.querySelector('[data-testid="onboarding-welcome"]')).toBeFalsy();
    expect(view.container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();
    view.unmount();
  });

  it("shows again after refresh until the first-time user clicks Let's go", () => {
    saveOnboardingState({ authenticated: true, isFirstTime: true, profile: { name: "Grace Hopper" } });
    const first = renderOnboarding();
    expect(first.container.querySelector('[data-testid="onboarding-welcome"]')).toBeTruthy();
    first.unmount();

    const refreshed = renderOnboarding();
    expect(refreshed.container.querySelector('[data-testid="onboarding-welcome"]')).toBeTruthy();
    act(() => refreshed.container.querySelector('[data-testid="onboarding-welcome-continue"]').click());
    refreshed.unmount();

    const afterContinue = renderOnboarding();
    expect(afterContinue.container.querySelector('[data-testid="onboarding-welcome"]')).toBeFalsy();
    expect(afterContinue.container.querySelector('[data-testid="onboarding-continue-phone"]')).toBeTruthy();
    afterContinue.unmount();
  });

  it("keeps completed onboarding on the summary path and preserves dashboard navigation", () => {
    saveOnboardingState({
      authenticated: true,
      isFirstTime: false,
      step: 5,
      candidateId: "candidate-3",
      candidateToken: "candidate-token-3",
      voiceIntakeCompleted: true,
      parsedProfile: { name: "Linus Torvalds", current_role: "Engineer" },
    });
    const view = renderOnboarding();

    expect(view.container.querySelector('[data-testid="onboarding-welcome"]')).toBeFalsy();
    const dashboardButton = view.container.querySelector('[data-testid="onboarding-enter-dashboard"]');
    expect(dashboardButton).toBeTruthy();
    act(() => dashboardButton.click());
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard");
    expect(loadOnboardingState()).toMatchObject({ candidateId: "candidate-3", candidateToken: "candidate-token-3" });
    view.unmount();
  });
});
