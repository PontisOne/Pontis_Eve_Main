import { render, screen, waitFor } from "@testing-library/react";
import { loadOnboardingState, saveOnboardingState } from "../../lib/onboardingStorage";
import GoogleAuth from "../GoogleAuth";

const JOB = "11111111-1111-4111-8111-111111111111";
const mocks = vi.hoisted(() => ({ navigate: vi.fn(), params: null }));
vi.mock("react-router-dom", () => ({
  useNavigate: () => mocks.navigate,
  useSearchParams: () => [mocks.params, vi.fn()],
}));

describe("job link opened while already signed in", () => {
  beforeEach(() => {
    localStorage.clear();
    mocks.navigate.mockClear();
    mocks.params = new URLSearchParams(`job_id=${JOB}`);
    saveOnboardingState({ authenticated: true, candidateId: "c-1", voiceIntakeCompleted: true });
  });

  it("stores the job before opening the dashboard", async () => {
    let respond;
    global.fetch = vi.fn(
      () =>
        new Promise((resolve) => {
          respond = resolve;
        }),
    );
    render(<GoogleAuth />);
    expect(global.fetch).toHaveBeenCalledTimes(1);
    const [url, options] = global.fetch.mock.calls[0];
    expect(url).toMatch(/\/api\/candidate\/c-1\/job-link$/);
    expect(JSON.parse(options.body)).toEqual({ source: "recruiter_link", job_id: JOB });
    expect(mocks.navigate).not.toHaveBeenCalled();
    respond({ ok: true, status: 200 });
    await waitFor(() =>
      expect(mocks.navigate).toHaveBeenCalledWith("/dashboard", { replace: true }),
    );
    expect(loadOnboardingState().applicationContext.job_id).toBe(JOB);
  });

  it("asks an expired session to sign in again, keeping the link", async () => {
    global.fetch = vi.fn(() => Promise.resolve({ ok: false, status: 401 }));
    render(<GoogleAuth />);
    await screen.findByText(/LinkedIn/);
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(loadOnboardingState().authenticated).toBe(false);
  });

  it("still opens the dashboard when the job could not be stored", async () => {
    global.fetch = vi.fn(() => Promise.reject(new Error("network")));
    render(<GoogleAuth />);
    await waitFor(() => expect(mocks.navigate).toHaveBeenCalled());
  });

  it("goes straight in without a link", () => {
    mocks.params = new URLSearchParams();
    global.fetch = vi.fn();
    render(<GoogleAuth />);
    expect(global.fetch).not.toHaveBeenCalled();
    expect(mocks.navigate).toHaveBeenCalledWith("/dashboard", { replace: true });
  });
});
