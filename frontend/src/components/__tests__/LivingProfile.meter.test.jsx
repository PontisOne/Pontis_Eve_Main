import React from "react";
import ReactDOM from "react-dom/client";
import { act } from "react";

import LivingProfile from "../LivingProfile";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

function renderLivingProfile(props = {}) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = ReactDOM.createRoot(container);

  act(() => {
    root.render(
      <LivingProfile
        activeTab="profile"
        userProfile={{
          name: "Jane Doe",
          strength: "Strong",
          strengthPercent: 82,
          experience: [],
          education: [],
          keySkills: [],
          availability: "",
          preferred_roles: [],
          certifications: [],
          additional_information: "",
          isOpenToMatches: true,
          ...props.userProfile,
        }}
        jobs={[]}
        documents={{ resume: null, certificates: [] }}
        docsLoading={false}
        candidateId="cand-123"
        selectedJob={null}
        setSelectedJob={jest.fn()}
        onTrackJob={jest.fn()}
        onDismissJob={jest.fn()}
        onToggleOpenToMatches={jest.fn()}
        onResumeReplaced={jest.fn()}
        onCertUploaded={jest.fn()}
        onCertReplaced={jest.fn()}
        onResumeDeleted={jest.fn()}
        onCertDeleted={jest.fn()}
        onInterested={jest.fn()}
        onPhotoChange={jest.fn()}
        onJobViewed={jest.fn()}
        {...props}
      />
    );
  });

  return {
    container,
    root,
    unmount() {
      act(() => {
        root.unmount();
      });
      container.remove();
    },
  };
}

describe("LivingProfile meter label", () => {
  it.each([
    [25, "Weak"],
    [39, "Weak"],
    [40, "Good"],
    [55, "Good"],
    [69, "Good"],
    [70, "Strong"],
    [80, "Strong"],
    [89, "Strong"],
    [90, "Excellent"],
    [95, "Excellent"],
    [100, "Excellent"],
  ])("renders the qualitative label for score %i", (percent, label) => {
    const view = renderLivingProfile({
      userProfile: { strengthPercent: percent },
    });
    const meter = view.container.querySelector('[data-testid="profile-strength-bar"]');
    expect(meter).toBeTruthy();
    expect(meter.textContent).toContain("Profile Strength");
    expect(meter.textContent).not.toContain("Profile Meter");
    expect(meter.textContent).toContain(label);
    expect(meter.textContent).not.toContain(`${percent}%`);
    view.unmount();
  });

  it("renders Profile Strength without displaying the numerical score", () => {
    const view = renderLivingProfile();
    const meter = view.container.querySelector('[data-testid="profile-strength-bar"]');
    expect(meter).toBeTruthy();
    expect(meter.textContent).toContain("Profile Strength");
    expect(meter.textContent).toContain("Strong");
    expect(meter.textContent).not.toContain("82%");
    view.unmount();
  });

  it("provides the strength tooltip for the label and keyboard-focusable progress bar", () => {
    const view = renderLivingProfile();
    const meter = view.container.querySelector('[data-testid="profile-strength-bar"]');
    const progress = meter.querySelector('[role="progressbar"]');
    const tooltip = meter.querySelector('[role="tooltip"]');

    expect(tooltip.textContent).toBe("Improve your profile strength to get better opportunities.");
    expect(meter.querySelector(".group-hover\\:opacity-100")).toBe(tooltip);
    expect(tooltip.className).toContain("top-full");
    expect(tooltip.className).toContain("z-50");
    expect(tooltip.className).toContain("whitespace-normal");
    expect(progress.getAttribute("aria-describedby")).toBe("profile-strength-tooltip");
    expect(progress.tabIndex).toBe(0);
    view.unmount();
  });

  it("briefly highlights the meter when the score increases", () => {
    const view = renderLivingProfile();

    act(() => {
      view.root.render(
        <LivingProfile
          activeTab="profile"
          userProfile={{
            name: "Jane Doe", strength: "Strong", strengthPercent: 88,
            experience: [], education: [], keySkills: [], availability: "",
            preferred_roles: [], certifications: [], additional_information: "", isOpenToMatches: true,
          }}
          jobs={[]} documents={{ resume: null, certificates: [] }} docsLoading={false}
          candidateId="cand-123" selectedJob={null} setSelectedJob={jest.fn()} onTrackJob={jest.fn()}
          onDismissJob={jest.fn()} onToggleOpenToMatches={jest.fn()} onResumeReplaced={jest.fn()}
          onCertUploaded={jest.fn()} onCertReplaced={jest.fn()} onResumeDeleted={jest.fn()}
          onCertDeleted={jest.fn()} onInterested={jest.fn()} onPhotoChange={jest.fn()} onJobViewed={jest.fn()}
        />
      );
    });

    expect(view.container.querySelector('[data-testid="profile-strength-bar"]').classList.contains("profile-strength-meter--improving")).toBe(true);
    view.unmount();
  });

  it.each([
    [0, "bg-[#C94C4C]", false],
    [55, "bg-[#C94C4C]", false],
    [56, "bg-[#D9822B]", false],
    [80, "bg-[#D9822B]", false],
    [89, "bg-[#D9822B]", false],
    [90, "bg-[#2E7538]", true],
    [100, "bg-[#2E7538]", true],
  ])("uses the expected color and readiness at %i%%", (percent, colorClass, isReady) => {
    const view = renderLivingProfile({
      userProfile: {
        strengthPercent: percent,
        recommendation_readiness: { level: "high" },
      },
    });
    const fill = view.container.querySelector(".profile-strength-meter__fill");
    expect(fill.classList.contains(colorClass)).toBe(true);
    expect(fill.style.width).toBe(`${percent}%`);
    const readinessBadge = view.container.querySelector('[data-testid="recommendation-readiness-badge"]');
    expect(Boolean(readinessBadge)).toBe(isReady);
    if (isReady) expect(readinessBadge.textContent).toContain("Ready for recommendations");
    view.unmount();
  });

  it("does not render 90% guidance in the right-side profile panel", () => {
    const view = renderLivingProfile({
      userProfile: {
        profile_strength_detail: {
          ninety_percent_guidance: {
            current_percent: 82,
            remaining_percent_to_90: 8,
            items: [{
              title: "Key skills",
              action: "Add your key skills to your profile",
              section: "skills",
            }],
          },
        },
      },
    });

    expect(view.container.querySelector('[data-testid="profile-90-guidance"]')).toBeNull();
    expect(view.container.querySelector("#profile-skills")).toBeTruthy();
    view.unmount();
  });
});
