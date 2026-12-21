import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";

import { JobsTab } from "../LivingProfile";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

jest.mock("../SwipeJobCard", () => ({
  ImproveMatchModal: () => null,
  JobDetailModal: () => null,
  NotInterestedReasonModal: () => null,
}));

function renderJobs(jobs, onLockedJobClick = jest.fn(), trackedView = false) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = ReactDOM.createRoot(container);
  act(() => root.render(
    <JobsTab
      jobs={jobs}
      matchingJobsTotal={jobs.length}
      onTrack={jest.fn()}
      onDismiss={jest.fn()}
      selectedJob={null}
      setSelectedJob={jest.fn()}
      candidateId="candidate-1"
      onJobViewed={jest.fn()}
      onLockedJobClick={onLockedJobClick}
      trackedView={trackedView}
    />
  ));
  return { container, onLockedJobClick, unmount: () => act(() => root.unmount()) };
}

describe("JobsTab locked recommendations", () => {
  it("uses the shared detailed card renderer for tracked jobs", () => {
    const onTrack = jest.fn();
    const view = renderJobs([
      {
        id: "tracked-1",
        title: "Backend Engineer",
        company: "Acme",
        location: "Remote",
        tracked: true,
        match_score: 0.91,
      },
    ], jest.fn(), true);

    const card = view.container.querySelector('[data-testid="job-card-tracked-1"]');
    expect(card).toBeTruthy();
    expect(card.textContent).toContain("Backend Engineer");
    expect(card.querySelector('[data-testid="job-track-tracked-1"]')?.textContent).toContain("Untrack");
    view.unmount();
  });

  it("stacks every ranked match vertically, keeping the first three accessible and later matches identity-redacted", () => {
    const view = renderJobs(Array.from({ length: 6 }, (_, index) => ({
      id: `job-${index + 1}`,
      title: index < 3 ? `Engineer ${index + 1}` : "Locked Engineer",
      company: "Acme",
      description: "Build products",
      location: "Remote",
      salary: "$120,000",
      skills: ["React"],
      match_score: index < 3 ? 0.9 : 0.86,
      locked: index >= 3,
    })));

    const list = view.container.querySelector('[data-testid="jobs-vertical-list"]');
    expect(list).toBeTruthy();
    expect(list.className).toContain("flex-col");
    expect(list.className).not.toContain("overflow-x-auto");
    expect([...list.children].map((card) => card.dataset.testid)).toEqual([
      "job-card-job-1",
      "job-card-job-2",
      "job-card-job-3",
      "locked-job-card-job-4",
      "locked-job-card-job-5",
      "locked-job-card-job-6",
    ]);
    expect(view.container.querySelectorAll('[data-testid^="job-card-"]')).toHaveLength(3);
    expect(view.container.querySelectorAll('[data-testid^="locked-job-card-"]')).toHaveLength(3);
    const locked = view.container.querySelector('[data-testid="locked-job-card-job-4"]');
    expect(locked).toBeTruthy();
    expect(locked.textContent).toContain("Locked Engineer");
    expect(locked.textContent).toContain("86%");
    expect(locked.textContent).toContain("Unlock");
    expect(locked.textContent).not.toContain("Acme");
    expect(locked.textContent).not.toContain("Build products");
    expect(locked.textContent).not.toContain("Remote");
    expect(locked.textContent).not.toContain("$120,000");
    expect(locked.textContent).not.toContain("React");
    expect([...locked.querySelectorAll(".blur-\\[7px\\]")].map((detail) => detail.textContent)).toEqual([
      "Company · Location",
      "Location",
      "Work mode",
      "Experience",
    ]);
    expect(locked.querySelector('[aria-hidden="true"]')).toBeTruthy();
    expect(locked.querySelector("img")).toBeNull();
    expect(locked.getAttribute("aria-label")).not.toContain("Acme");
    expect(locked.className).toContain("w-full");
    view.unmount();
  });

  it("renders accessible jobs before locked jobs while preserving backend order within each group", () => {
    const view = renderJobs([
      { id: "locked-1", locked: true },
      { id: "free-1", title: "Engineer 1", company: "Acme", description: "Build products", locked: false },
      { id: "locked-2", locked: true },
      { id: "free-2", title: "Engineer 2", company: "Acme", description: "Build products" },
      { id: "locked-3", locked: true },
    ]);

    const cards = [...view.container.querySelector('[data-testid="jobs-vertical-list"]').children];
    expect(cards.map((card) => card.dataset.testid)).toEqual([
      "job-card-free-1",
      "job-card-free-2",
      "locked-job-card-locked-1",
      "locked-job-card-locked-2",
      "locked-job-card-locked-3",
    ]);

    view.unmount();
  });

  it("routes a locked-card click only to the subscription-popup callback", () => {
    const view = renderJobs([{ id: "job-4", locked: true }]);
    act(() => view.container.querySelector('[data-testid="locked-job-card-job-4"]').click());
    expect(view.onLockedJobClick).toHaveBeenCalledTimes(1);
    expect(view.container.querySelector('[data-testid="job-track-job-4"]')).toBeNull();
    expect(view.container.querySelector('[data-testid="job-dismiss-job-4"]')).toBeNull();
    view.unmount();
  });
});
