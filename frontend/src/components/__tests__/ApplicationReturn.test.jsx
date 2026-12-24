import { act, fireEvent, render, screen } from "@testing-library/react";
import axios from "axios";
import LivingProfile, { JobsTab } from "../LivingProfile";
import SwipeJobDeck from "../SwipeJobCard";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));

const job = {
  id: "rec-1",
  job_id: "job-1",
  title: "Data Engineer",
  company: "Pontis",
  description: "Build pipelines.",
  job_url: "https://jobs.example/1",
  viewed: true,
};

function visibility(value) {
  Object.defineProperty(document, "visibilityState", { configurable: true, value });
  act(() => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
}

async function applyFromDetails() {
  expect(screen.getByTestId("job-detail-panel")).toBeTruthy();
  const applyButtons = screen.getAllByRole("button", { name: /Apply Now/ });
  await act(async () => fireEvent.click(applyButtons[applyButtons.length - 1]));
}

function jobsTab(props) {
  render(
    <JobsTab
      jobs={[job]}
      matchingJobsTotal={1}
      candidateId="c-1"
      setSelectedJob={vi.fn()}
      {...props}
    />,
  );
  fireEvent.click(screen.getByText("Data Engineer"));
}

describe("job details after coming back from an application", () => {
  beforeEach(() => {
    sessionStorage.clear();
    vi.clearAllMocks();
    vi.spyOn(window, "open").mockImplementation(() => null);
    axios.get.mockResolvedValue({ data: { match_score: 80 } });
    axios.post.mockResolvedValue({ data: {} });
  });

  const applyCurrent = async () => {
    await applyFromDetails();
    const popup = screen.getByTestId("improve-match-modal");
    const button = [...popup.querySelectorAll("button")].find((b) => /apply/i.test(b.textContent));
    fireEvent.click(button);
    expect(window.open).toHaveBeenCalledTimes(1);
  };

  it("closes under the applied question in New jobs", async () => {
    jobsTab();
    await applyCurrent();
    visibility("hidden");
    visibility("visible");
    expect(screen.queryByTestId("job-detail-panel")).toBeNull();
    expect(screen.getByTestId("application-follow-up-modal")).toBeTruthy();
  });

  it("closes for the job they came for, which gets the other-jobs question", async () => {
    jobsTab({ linkedJobId: "job-1" });
    await applyCurrent();
    visibility("hidden");
    visibility("visible");
    expect(screen.queryByTestId("job-detail-panel")).toBeNull();
    expect(screen.queryByTestId("application-follow-up-modal")).toBeNull();
  });

  it("stays open when they only switch tabs without applying", () => {
    jobsTab();
    visibility("hidden");
    visibility("visible");
    expect(screen.getByTestId("job-detail-panel")).toBeTruthy();
  });

  it("closes in Tracked Jobs", async () => {
    render(
      <LivingProfile
        activeTab="tracked"
        userProfile={{
          name: "Test",
          experience: [],
          education: [],
          keySkills: [],
          preferred_roles: [],
          certifications: [],
        }}
        jobs={[{ ...job, tracked: true }]}
        documents={{ resume: null, certificates: [] }}
        candidateId="c-1"
      />,
    );
    fireEvent.click(screen.getByTestId("tracked-job-card-rec-1"));
    await applyCurrent();
    visibility("hidden");
    visibility("visible");
    expect(screen.queryByTestId("job-detail-panel")).toBeNull();
    expect(screen.getByTestId("application-follow-up-modal")).toBeTruthy();
  });

  it("closes in the swipe deck, with the match popup, when there are no match details", async () => {
    axios.get.mockRejectedValue({ response: { status: 404 } });
    render(<SwipeJobDeck jobs={[job]} candidateId="c-1" />);
    fireEvent.click(screen.getAllByText("Data Engineer")[0]);
    await applyFromDetails();
    visibility("hidden");
    visibility("visible");
    expect(screen.queryByTestId("job-detail-panel")).toBeNull();
    expect(screen.queryByTestId("improve-match-modal")).toBeNull();
    expect(screen.getByTestId("application-follow-up-modal")).toBeTruthy();
  });
});
