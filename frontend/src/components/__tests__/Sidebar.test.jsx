import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";

import Sidebar from "../Sidebar";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

function renderSidebar(props = {}) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = ReactDOM.createRoot(container);

  act(() => {
    root.render(
      <Sidebar
        activeTab="profile"
        setActiveTab={jest.fn()}
        userProfile={{
          name: "Jane Doe",
          email: "jane@example.com",
          avatar: "https://cdn.example.com/photos/jane.webp",
        }}
        jobsCount={0}
        opportunitiesCount={0}
        recentActivity={[]}
        onLogout={jest.fn()}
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

describe("Sidebar user footer", () => {
  let renderResult;

  afterEach(() => {
    renderResult?.unmount?.();
    renderResult = null;
  });

  it("always renders the default identity icon instead of an uploaded profile photo", () => {
    renderResult = renderSidebar();

    const card = renderResult.container.querySelector('[data-testid="user-profile-card"]');
    expect(card).toBeTruthy();
    expect(card.querySelector('[data-testid="user-profile-icon"]')).toBeTruthy();
    expect(card.querySelector("img")).toBeNull();
    expect(card.textContent).toContain("Jane Doe");
    expect(card.textContent).toContain("jane@example.com");
  });

  it("footer identity stays static when footerIdentity prop is provided, even if userProfile changes", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);

    const originalIdentity = { name: "Alice Original", email: "alice@original.com" };

    act(() => {
      root.render(
        <Sidebar
          activeTab="documents"
          setActiveTab={jest.fn()}
          userProfile={originalIdentity}
          footerIdentity={originalIdentity}
          jobsCount={0}
          opportunitiesCount={0}
          recentActivity={[]}
          onLogout={jest.fn()}
        />
      );
    });

    // Simulate resume replacement: userProfile updates but footerIdentity stays locked
    act(() => {
      root.render(
        <Sidebar
          activeTab="documents"
          setActiveTab={jest.fn()}
          userProfile={{ name: "Alice Replaced", email: "alice@replaced.com" }}
          footerIdentity={originalIdentity}
          jobsCount={0}
          opportunitiesCount={0}
          recentActivity={[]}
          onLogout={jest.fn()}
        />
      );
    });

    const nameEl = container.querySelector('[data-testid="sidebar-footer-name"]');
    const emailEl = container.querySelector('[data-testid="sidebar-footer-email"]');

    expect(nameEl.textContent).toBe("Alice Original");
    expect(emailEl.textContent).toBe("alice@original.com");

    act(() => root.unmount());
    container.remove();
  });

  it("opens the settings menu from the footer", () => {
    const onSettings = jest.fn();
    renderResult = renderSidebar({ onSettings });

    const profileCard = renderResult.container.querySelector('[data-testid="user-profile-card"]');
    act(() => {
      profileCard.click();
    });

    const settingsBtn = renderResult.container.querySelector('[data-testid="settings-btn"]');
    const logoutBtn = renderResult.container.querySelector('[data-testid="logout-btn"]');

    expect(settingsBtn).toBeTruthy();
    expect(logoutBtn).toBeTruthy();

    act(() => {
      settingsBtn.click();
    });

    expect(onSettings).toHaveBeenCalledTimes(1);
  });
});

describe("Sidebar tracked jobs badge", () => {
  let renderResult;

  afterEach(() => {
    renderResult?.unmount?.();
    renderResult = null;
  });

  it("renders the tracked jobs count with the same navigation badge pattern", () => {
    renderResult = renderSidebar({ trackedJobsCount: 5 });

    expect(renderResult.container.querySelector('[data-testid="nav-badge-tracked"]')?.textContent).toBe("5");
  });

  it("does not render a tracked jobs badge when the count is zero", () => {
    renderResult = renderSidebar({ trackedJobsCount: 0 });

    expect(renderResult.container.querySelector('[data-testid="nav-badge-tracked"]')).toBeNull();
  });
});

describe("Sidebar profile guidance", () => {
  let renderResult;

  afterEach(() => {
    renderResult?.unmount?.();
    renderResult = null;
  });

  it("renders the 90% profile card directly after Billing with live guidance values", () => {
    const onGuidanceClick = jest.fn();
    renderResult = renderSidebar({
      onGuidanceClick,
      userProfile: {
        name: "Jane Doe",
        email: "jane@example.com",
        profile_strength_detail: {
          ninety_percent_guidance: {
            current_percent: 82,
            remaining_percent_to_90: 8,
            items: [{ section: "skills", action: "Add your key skills" }],
          },
        },
        missing_questions: [{
          topic_id: "skills",
          question: "What are your strongest professional and technical skills?",
          status: "NOT_ASKED",
        }],
      },
    });

    const billing = renderResult.container.querySelector('[data-testid="nav-tab-billing"]');
    const guidance = renderResult.container.querySelector('[data-testid="profile-90-guidance"]');
    expect(guidance.textContent).toContain("Reach 90% Profile");
    expect(guidance.textContent).toContain("82% complete · 8% to go");
    expect(billing.compareDocumentPosition(guidance) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(guidance.textContent).toContain(
      "Eve will ask for each missing detail one at a time as you chat."
    );
    expect(guidance.querySelector('[data-testid="profile-guidance-skills"]')).toBeNull();
    expect(onGuidanceClick).not.toHaveBeenCalled();
  });
});

describe("Sidebar collapse control", () => {
  let renderResult;

  afterEach(() => {
    renderResult?.unmount?.();
    renderResult = null;
  });

  it("is expanded by default and exposes icon navigation when collapsed", () => {
    const onToggleCollapsed = jest.fn();
    renderResult = renderSidebar({ onToggleCollapsed });

    const sidebar = renderResult.container.querySelector('[data-testid="left-sidebar"]');
    const toggle = renderResult.container.querySelector('[data-testid="sidebar-collapse-btn"]');
    expect(sidebar.dataset.collapsed).toBe("false");
    expect(toggle.getAttribute("aria-label")).toBe("Collapse sidebar");
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(renderResult.container.querySelector('[data-testid="nav-tab-jobs"]').textContent).toContain("New jobs");

    act(() => {
      renderResult.root.render(
        <Sidebar
          activeTab="profile"
          setActiveTab={jest.fn()}
          userProfile={{ name: "Jane Doe", email: "jane@example.com" }}
          jobsCount={0}
          opportunitiesCount={0}
          onLogout={jest.fn()}
          collapsed
          onToggleCollapsed={onToggleCollapsed}
        />
      );
    });

    expect(sidebar.dataset.collapsed).toBe("true");
    expect(toggle.getAttribute("aria-label")).toBe("Expand sidebar");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    const jobs = renderResult.container.querySelector('[data-testid="nav-tab-jobs"]');
    expect(jobs.textContent).not.toContain("New jobs");
    expect(jobs.getAttribute("aria-label")).toBe("New jobs");
    expect(jobs.getAttribute("title")).toBe("New jobs");

    act(() => toggle.click());
    expect(onToggleCollapsed).toHaveBeenCalledTimes(1);
  });
});
