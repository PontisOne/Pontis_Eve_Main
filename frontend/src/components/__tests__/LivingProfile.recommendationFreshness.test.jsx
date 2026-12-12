import React from "react";
import { render, screen } from "@testing-library/react";
import { JobsTab } from "../LivingProfile";

vi.mock("../ApplicationFollowUp", () => ({
  useApplicationFollowUp: () => ({ openApplication: vi.fn(), applicationFollowUpModal: null }),
}));

vi.mock("../SwipeJobCard", () => ({
  ImproveMatchModal: () => null,
  JobDetailModal: () => null,
  NotInterestedReasonModal: () => null,
}));

const baseProps = {
  jobs: [],
  matchingJobsTotal: 0,
  candidateId: "candidate-1",
  selectedJob: null,
  setSelectedJob: vi.fn(),
  onTrack: vi.fn(),
  onDismiss: vi.fn(),
  onJobViewed: vi.fn(),
  onLockedJobClick: vi.fn(),
  onApplied: vi.fn(),
};

describe("JobsTab recommendation freshness", () => {
  it.each([
    ["stale_refresh_pending", "jobs-stale-refresh-pending"],
    ["stale_refresh_in_progress", "jobs-stale-refresh-in-progress"],
    ["refresh_failed", "jobs-refresh-failed"],
    ["legacy_unverified", "jobs-legacy-unverified"],
  ])("does not show the fresh empty state for %s", (freshness, testId) => {
    render(<JobsTab {...baseProps} recommendationFreshness={freshness} />);

    expect(screen.getByTestId(testId)).toBeTruthy();
    expect(screen.queryByText("No job recommendations yet. Check back soon.")).toBeNull();
  });

  it("shows the genuine empty state for a fresh empty batch", () => {
    render(<JobsTab {...baseProps} recommendationFreshness="fresh" />);

    expect(screen.getByText("No job recommendations yet. Check back soon.")).toBeTruthy();
  });

  it("keeps recommendations visible for a fresh batch", () => {
    render(
      <JobsTab
        {...baseProps}
        jobs={[{ id: "job-1", company: "Acme", title: "Engineer" }]}
        matchingJobsTotal={1}
        recommendationFreshness="fresh"
      />,
    );

    expect(screen.getByText("Engineer")).toBeTruthy();
    expect(screen.queryByText("No job recommendations yet. Check back soon.")).toBeNull();
  });

  it("safely treats a missing or unknown header as the legacy empty behavior", () => {
    const { rerender } = render(<JobsTab {...baseProps} recommendationFreshness={null} />);
    expect(screen.getByText("No job recommendations yet. Check back soon.")).toBeTruthy();

    rerender(<JobsTab {...baseProps} recommendationFreshness="future_backend_state" />);
    expect(screen.getByText("No job recommendations yet. Check back soon.")).toBeTruthy();
  });
});
