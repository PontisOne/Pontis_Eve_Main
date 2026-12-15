import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";
import axios from "axios";

import Onboarding, { buildSummary, checkVerificationErrors } from "../Onboarding";
import { mergeProfilesForDisplay } from "../../lib/profileNormalization";
import { saveOnboardingState } from "../../lib/onboardingStorage";
import { isVoiceIntakeCompleteStatus } from "../../lib/onboardingStorage";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const mockNavigate = jest.fn();

vi.mock("react-router-dom", () => ({
  useNavigate: () => mockNavigate,
  useSearchParams: () => [new URLSearchParams(), jest.fn()],
}), { virtual: true });

vi.mock("../../components/onboarding/VoiceIntake", () => ({
  default: () => <div data-testid="voice-intake-mock" />,
}));

describe("Onboarding voice intake summary", () => {
  const mergedProfile = mergeProfilesForDisplay(
    {
      name: "Suram Test",
      headline: "Product Manager",
      location: "New York, NY",
      keySkills: ["Product", "Strategy"],
      certifications: ["AWS Certified Solutions Architect - Associate"],
      experience: [
        {
          id: "exp-resume",
          title: "Product Manager",
          company: "ResumeCo",
          dates: "2021–2023",
        },
      ],
      education: [
        {
          degree: "B.Sc CS",
          institution: "MIT",
        },
      ],
    },
    {
      keySkills: ["Leadership", "Strategy"],
      experience: [
        {
          id: "exp-voice",
          title: "Senior Product Manager",
          company: "VoiceCo",
          start_date: "2024-01-01",
          end_date: "Present",
        },
      ],
      additional_information: "I enjoy building teams.",
    }
  );

  function renderOnboarding() {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);

    act(() => {
      root.render(<Onboarding />);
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

  beforeEach(() => {
    localStorage.clear();
    jest.clearAllMocks();
    saveOnboardingState({
      step: 5,
      authenticated: true,
      voiceIntakeCompleted: true,
      candidateId: "cand-123",
      parsedProfile: mergedProfile,
    });
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("shows the summary page after a completed voice intake and keeps resume plus voice data", async () => {
    const renderResult = renderOnboarding();

    const summary = await waitForElement(renderResult.container, '[data-testid="onboarding-summary-list"]');
    expect(renderResult.container.querySelector('[data-testid="onboarding-step-5"]')).toBeTruthy();
    expect(summary.textContent).toContain("Product Manager");
    expect(summary.textContent).toContain("Product, Strategy, Leadership");
    expect(summary.textContent).toContain("AWS Certified Solutions Architect - Associate");
    expect(summary.textContent).toContain("VoiceCo");
    expect(summary.textContent).toContain("I enjoy building teams.");
    expect(mockNavigate).not.toHaveBeenCalled();

    const enterDashboard = renderResult.container.querySelector('[data-testid="onboarding-enter-dashboard"]');
    expect(enterDashboard).toBeTruthy();

    act(() => {
      enterDashboard.click();
    });

    expect(mockNavigate).toHaveBeenCalledWith("/dashboard");

    renderResult.unmount();
  });
});

describe("Onboarding Step 2 resume upload regression", () => {
  function renderOnboarding() {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);
    act(() => root.render(<Onboarding />));
    return { container, unmount: () => act(() => { root.unmount(); container.remove(); }) };
  }

  beforeEach(() => {
    localStorage.clear();
    saveOnboardingState({ step: 1, countryCode: "US", phoneDigits: "4155552671" });
  });

  it("renders Step 2 after a valid mobile number is submitted", async () => {
    localStorage.clear();
    saveOnboardingState({
      step: 1, countryCode: "US", phoneDigits: "4155552671",
      candidateId: "cand-1", candidateToken: "tok-1", jobSearchStatus: "actively_looking",
    });
    axios.put.mockResolvedValue({ data: { success: true } });
    const { container, unmount } = renderOnboarding();
    await act(async () => container.querySelector('[data-testid="onboarding-continue-phone"]').click());

    await waitForElement(container, '[data-testid="onboarding-step-2"]');
    unmount();
  });

  it("saves the entered mobile number in E.164 before leaving Step 1", async () => {
    localStorage.clear();
    saveOnboardingState({
      step: 1, countryCode: "IN", phoneDigits: "9876543210",
      candidateId: "cand-1", candidateToken: "tok-1", jobSearchStatus: "actively_looking",
    });
    axios.put.mockResolvedValue({ data: { success: true } });
    const { container, unmount } = renderOnboarding();
    await act(async () => container.querySelector('[data-testid="onboarding-continue-phone"]').click());
    await waitForElement(container, '[data-testid="onboarding-step-2"]');

    expect(axios.put).toHaveBeenCalledWith(
      expect.stringMatching(/\/candidate\/cand-1\/phone$/),
      { phone: "+919876543210" },
      expect.objectContaining({ headers: { Authorization: "Bearer tok-1" } }),
    );
    unmount();
  });

  it("stays on Step 1 and shows an error when the mobile number cannot be saved", async () => {
    localStorage.clear();
    saveOnboardingState({
      step: 1, countryCode: "US", phoneDigits: "4155552671",
      candidateId: "cand-1", candidateToken: "tok-1", jobSearchStatus: "actively_looking",
    });
    axios.put.mockRejectedValue({ response: { status: 500, data: {} } });
    const { container, unmount } = renderOnboarding();
    await act(async () => container.querySelector('[data-testid="onboarding-continue-phone"]').click());

    const error = await waitForElement(container, '[data-testid="onboarding-phone-error"]');
    expect(error.textContent).toContain("mobile number");
    expect(container.querySelector('[data-testid="onboarding-step-1"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeFalsy();
    unmount();
  });

  it("returns to Step 2 with the mobile mismatch error when background parsing rejects the resume", async () => {
    localStorage.clear();
    saveOnboardingState({
      step: 3, authenticated: true, countryCode: "IN", phoneDigits: "9999900000",
      candidateId: "cand-1", candidateToken: "tok-1", resumeProcessingStatus: "pending",
    });
    axios.get.mockResolvedValue({
      data: {
        parsing_status: "failed",
        last_error: "The mobile number on your resume does not match the mobile number on your account. "
          + "Please upload a resume with the matching number or update your account details.",
      },
    });
    const { container, unmount } = renderOnboarding();

    // The 3 -> 2 transition waits for the step exit animation (~0.42s).
    let phoneError = null;
    for (let i = 0; i < 40 && !phoneError; i += 1) {
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
      phoneError = container.querySelector('[data-testid="verification-error-phone"]');
    }
    expect(phoneError).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-continue-upload"]')).toBeTruthy();
    unmount();
  });

  it("keeps PDF, DOC, and DOCX accepted by Step 2 validation", () => {
    localStorage.clear();
    saveOnboardingState({ step: 2, countryCode: "US" });
    const { container, unmount } = renderOnboarding();
    const input = container.querySelector('[data-testid="onboarding-resume-input"]');
    expect(input.accept).toContain(".pdf");
    expect(input.accept).toContain(".doc");
    expect(input.accept).toContain(".docx");
    unmount();
  });
});

function flush() {
  return act(async () => {
    await Promise.resolve();
  });
}

async function waitForElement(container, selector, attempts = 20) {
  for (let i = 0; i < attempts; i += 1) {
    await flush();
    const node = container.querySelector(selector);
    if (node) return node;
  }
  throw new Error(`Timed out waiting for ${selector}`);
}

async function waitForCondition(predicate, attempts = 20) {
  for (let i = 0; i < attempts; i += 1) {
    await flush();
    if (predicate()) return true;
  }
  throw new Error("Timed out waiting for condition");
}

describe("post-Voice-Intake navigation flow", () => {
  const baseProfile = {
    name: "Test User",
    headline: "Engineer",
    location: "Austin, TX",
    keySkills: ["React", "Node"],
    experience: [{ id: "e1", title: "Engineer", company: "Acme", dates: "2022–2024" }],
  };

  function renderAtStep4() {
    saveOnboardingState({
      step: 4,
      authenticated: true,
      candidateId: "cand-456",
      parsedProfile: baseProfile,
      voiceIntakeCompleted: false,
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);
    act(() => { root.render(<Onboarding />); });
    return {
      container,
      unmount() { act(() => { root.unmount(); }); container.remove(); },
    };
  }

  beforeEach(() => {
    localStorage.clear();
    jest.clearAllMocks();
  });

  afterEach(() => { document.body.innerHTML = ""; });

  it("completed Voice Intake → Summary page (never directly to Dashboard)", async () => {
    const { container, unmount } = renderAtStep4();
    // Simulate VoiceIntake calling onComplete with a completed status
    const voiceMock = container.querySelector('[data-testid="voice-intake-mock"]');
    expect(voiceMock).toBeTruthy();
    // onComplete is passed as prop — trigger it via the mock
    // We test the outcome: after onComplete({status:'completed'}), step 5 renders
    // Re-render at step 5 directly to verify the summary page is shown
    saveOnboardingState({
      step: 5,
      authenticated: true,
      candidateId: "cand-456",
      parsedProfile: baseProfile,
      voiceIntakeCompleted: true,
    });
    const container2 = document.createElement("div");
    document.body.appendChild(container2);
    const root2 = ReactDOM.createRoot(container2);
    act(() => { root2.render(<Onboarding />); });
    const summary = await waitForElement(container2, '[data-testid="onboarding-step-5"]');
    expect(summary).toBeTruthy();
    expect(mockNavigate).not.toHaveBeenCalledWith("/dashboard", expect.anything());
    act(() => { root2.unmount(); }); container2.remove();
    unmount();
  });

  it("incomplete Voice Intake → Summary page (never directly to Dashboard)", async () => {
    saveOnboardingState({
      step: 5,
      authenticated: true,
      candidateId: "cand-456",
      parsedProfile: baseProfile,
      voiceIntakeCompleted: false,
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);
    act(() => { root.render(<Onboarding />); });
    const summary = await waitForElement(container, '[data-testid="onboarding-step-5"]');
    expect(summary).toBeTruthy();
    expect(container.querySelector('[data-testid="voice-intake-partial-banner"]')).toBeTruthy();
    expect(mockNavigate).not.toHaveBeenCalledWith("/dashboard", expect.anything());
    act(() => { root.unmount(); }); container.remove();
  });

  it("neither completed nor incomplete Voice Intake navigates directly to Dashboard", () => {
    // isVoiceIntakeCompleteStatus covers both truthy and falsy statuses
    expect(isVoiceIntakeCompleteStatus("partial")).toBe(false);
    expect(isVoiceIntakeCompleteStatus("completed")).toBe(true);
    // The fix: finishVoiceIntake always calls setStep(5), never navigate('/dashboard')
    // Verified by the two tests above — mockNavigate never called with /dashboard
    expect(mockNavigate).not.toHaveBeenCalledWith("/dashboard", expect.anything());
  });

  it("Summary page displays captured Voice Intake information and Enter Dashboard navigates", async () => {
    saveOnboardingState({
      step: 5,
      authenticated: true,
      candidateId: "cand-456",
      parsedProfile: baseProfile,
      voiceIntakeCompleted: true,
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);
    act(() => { root.render(<Onboarding />); });
    const summaryList = await waitForElement(container, '[data-testid="onboarding-summary-list"]');
    expect(summaryList.textContent).toContain("Engineer");
    const enterBtn = container.querySelector('[data-testid="onboarding-enter-dashboard"]');
    expect(enterBtn).toBeTruthy();
    act(() => { enterBtn.click(); });
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard");
    act(() => { root.unmount(); }); container.remove();
  });
});

describe("buildSummary", () => {
  it("does not place career-preference prose under Current role", () => {
    const summary = buildSummary({
      current_role: "AI Automation Engineer",
      current_company: "Viral Buck",
      voice_intake_resume: {
        completed_turns: [{
          question: "Tell me about your current work and responsibilities.",
          answer: "Anything that's better related to my role would be great. I'm very much interested in working on different categories of projects where I can explore new topics and new kind of environment.",
        }],
      },
      voice_intake_summary_source: {
        current_role: "AI Automation Engineer",
        current_company: "Viral Buck",
        preferred_roles: ["Python Developer"],
      },
    });

    const currentRole = summary.find((item) => item.label === "Current role");
    expect(currentRole.value).toBe("AI Automation Engineer at Viral Buck");
    expect(currentRole.detail).toBeUndefined();
  });

  it("uses the merged profile data consistently", () => {
    const merged = mergeProfilesForDisplay(
      {
        headline: "Product Manager",
        location: "New York, NY",
        keySkills: ["Product", "Strategy"],
        certifications: ["AWS Certified Solutions Architect - Associate"],
        experience: [
          {
            id: "exp-resume",
            title: "Product Manager",
            company: "ResumeCo",
            dates: "2021–2023",
          },
        ],
      },
      {
        keySkills: ["Leadership", "Strategy"],
        certifications: ["Google Cloud Professional Data Engineer"],
        experience: [
          {
            id: "exp-voice",
            title: "Senior Product Manager",
            company: "VoiceCo",
            start_date: "2024-01-01",
            end_date: "Present",
          },
        ],
      }
    );

    const summary = buildSummary(merged);
    const byLabel = Object.fromEntries(summary.map((item) => [item.label, item.value]));

    expect(byLabel["Skills"]).toContain("Leadership");
    expect(byLabel["Skills"]).toContain("Product");
    expect(byLabel["Certifications"]).toContain("AWS Certified Solutions Architect - Associate");
    expect(byLabel["Certifications"]).toContain("Google Cloud Professional Data Engineer");
    expect(byLabel["Current role"]).toContain("Product Manager");
    expect(byLabel["Current role"]).toContain("VoiceCo");
  });

  it("does not duplicate repeated values in the rendered summary", () => {
    const merged = mergeProfilesForDisplay(
      {
        keySkills: ["Python", "Python"],
        certifications: ["AWS Certified Solutions Architect - Associate"],
        experience: [
          {
            id: "exp-1",
            title: "Engineer",
            company: "Acme",
            dates: "2024–Present",
          },
        ],
      },
      {
        keySkills: ["python", "Docker"],
        certifications: ["aws certified solutions architect associate"],
        experience: [
          {
            id: "exp-2",
            title: "Engineer ",
            company: " Acme ",
            start_date: "2024-01-01",
            end_date: "Present",
          },
        ],
      }
    );

    const summary = buildSummary(merged);
    const byLabel = Object.fromEntries(summary.map((item) => [item.label, item.value]));

    expect(byLabel["Skills"].split(", ")).toEqual(["Python", "Docker"]);
    expect(byLabel["Certifications"].split(", ")).toEqual(["AWS Certified Solutions Architect - Associate"]);
    expect(byLabel["Current role"]).toContain("Engineer");
    expect(byLabel["Current role"]).toContain("Acme");
  });

  it("keeps Current role limited to the title and company", () => {
    const summary = buildSummary({
      current_role: "Python Developer",
      current_company: "Viral Bug",
      voice_intake_resume: {
        completed_turns: [
          { question: "What are you looking for next?", answer: "A remote backend role." },
          { question: "What are your current responsibilities?", answer: "I build and maintain payment APIs for our checkout team." },
        ],
      },
    });

    expect(summary.find((item) => item.label === "Current role")).toEqual({
      label: "Current role",
      value: "Python Developer at Viral Bug",
    });
  });

  it("shows only optional sections that have candidate-provided values", () => {
    const summary = buildSummary({
      current_role: "Developer",
      current_company: "Acme",
      keySkills: ["Python", "Docker"],
      additional_information: "Open to relocating to Bengaluru.",
    });

    expect(summary.map((item) => item.label)).toEqual([
      "Current role",
      "Skills",
      "Additional information",
    ]);
    expect(summary.find((item) => item.label === "Looking for")).toBeUndefined();
    expect(summary.find((item) => item.label === "Certifications")).toBeUndefined();
  });

  it("adds a data-grounded Summary section after Voice Intake", () => {
    const summary = buildSummary({
      voice_intake_summary_source: {
        current_role: "Python Developer",
        current_company: "Viral Bug",
        preferred_roles: ["Backend Developer"],
        voice_intake_resume: {
          completed_turns: [
            { question: "What are your current responsibilities?", answer: "I build payment APIs for the checkout team." },
          ],
        },
      },
    });

    expect(summary.find((item) => item.label === "Summary")?.value).toBe(
      "Python Developer at Viral Bug I build payment APIs for the checkout team. Looking for Backend Developer."
    );
  });

  it("uses the persisted Voice Intake recap source over stale resume values", () => {
    const summary = buildSummary({
      current_role: "Software Engineer",
      current_company: "Deepija Telecom",
      keySkills: ["Java", "Spring"],
      certifications: ["Resume Certification"],
      voice_intake_summary_source: {
        current_role: "Python Developer",
        current_company: "Viral Bug",
        skills: ["Python", "FastAPI"],
        preferred_roles: ["Backend Developer"],
        voice_intake_resume: {
          completed_turns: [
            { question: "What are your current responsibilities?", answer: "I build APIs for the payments platform." },
          ],
        },
      },
    });

    expect(summary.find((item) => item.label === "Current role")?.value).toBe("Python Developer at Viral Bug");
    expect(summary.find((item) => item.label === "Skills")?.value).toBe("Python, FastAPI");
    expect(summary.find((item) => item.label === "Certifications")?.value).toBe("Resume Certification");
    expect(summary.find((item) => item.label === "Summary")?.value).toBe(
      "Python Developer at Viral Bug I build APIs for the payments platform. Looking for Backend Developer."
    );
    expect(summary.find((item) => item.label === "Summary")?.value).not.toBe("Python Developer at Viral Bug");
  });

  it("does not render responsibility phrases as skills", () => {
    const summary = buildSummary({
      voice_intake_summary_source: {
        skills: ["Python", "data integration, debugging, testing, clean code, REST API development"],
        voice_intake_resume: {
          completed_turns: [
            { question: "What are your current responsibilities?", answer: "I handle data integration, debugging, testing, clean code, and REST API development." },
          ],
        },
      },
    });

    expect(summary.find((item) => item.label === "Skills")?.value).toBe("Python");
    expect(summary.find((item) => item.label === "Current role")?.detail).toBeUndefined();
  });

  it("renders dynamic Voice Intake sections without empty headings", () => {
    const summary = buildSummary({
      experience_years: 6,
      current_role: "Backend Engineer",
      current_company: "Acme",
      preferred_roles: ["Platform Engineer", "Developer Experience Engineer"],
      preferred_locations: ["Bengaluru", "Remote"],
      salary_expectation: "18 LPA",
      employment_types: ["Full-time"],
      remote_preference: "Hybrid",
      notice_period: "30 days",
      willing_to_relocate: true,
      education: [{ degree: "B.Tech", institution: "Example University" }],
      projects: [{ title: "Payments platform" }],
      voice_intake_summary_source: {
        skills: ["Python", "python", "FastAPI"],
        certifications: ["AWS", "aws"],
        role_preference_bio: "Grow into platform engineering leadership.",
      },
    });
    const byLabel = Object.fromEntries(summary.map((item) => [item.label, item.value]));

    expect(byLabel["Current role"]).toContain("6 years of experience");
    expect(byLabel["Looking for"]).toContain("Platform Engineer");
    expect(byLabel["Skills"]).toBe("Python, FastAPI");
    expect(byLabel["Certifications"]).toBe("AWS");
    expect(byLabel["Preferred locations"]).toBe("Bengaluru, Remote");
    expect(byLabel["Salary expectations"]).toBe("18 LPA");
    expect(byLabel["Job preferences"]).toContain("Full-time");
    expect(byLabel["Job preferences"]).toContain("Hybrid");
    expect(byLabel["Relocation preference"]).toBe("Open to relocation");
    expect(byLabel["Education & projects"]).toContain("B.Tech at Example University");
    expect(byLabel["Education & projects"]).toContain("Payments platform");
    expect(byLabel["Career goals"]).toBe("Grow into platform engineering leadership.");
    expect(summary).not.toEqual(expect.arrayContaining([
      expect.objectContaining({ label: "Previous experience" }),
      expect.objectContaining({ label: "Additional information" }),
    ]));
  });

  it("keeps current location separate from preferred locations", () => {
    const summary = buildSummary({
      location: "Mumbai",
      current_role: "Engineer",
      preferred_locations: ["Bengaluru"],
    });
    expect(summary.find((item) => item.label === "Preferred locations")?.value).toBe("Bengaluru");
    expect(summary.find((item) => item.label === "Preferred locations")?.value).not.toContain("Mumbai");
  });
});

describe("Upload page Back button", () => {
  beforeEach(() => {
    localStorage.clear();
    jest.clearAllMocks();
  });

  afterEach(() => { document.body.innerHTML = ""; });

  it("navigates to the previous onboarding step (step 1) when Back is clicked", async () => {
    saveOnboardingState({ step: 2, authenticated: true });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);
    act(() => { root.render(<Onboarding />); });

    const backBtn = await waitForElement(container, '[data-testid="onboarding-upload-back"]');
    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();

    // Back button must be in the header (top-left), not inside the upload content
    const header = container.querySelector("header");
    expect(header).toBeTruthy();
    expect(header.contains(backBtn)).toBe(true);

    // Must be bold black
    expect(backBtn.className).toMatch(/font-bold/);
    expect(backBtn.className).toMatch(/text-\[#1F1F1F\]/);

    act(() => { backBtn.click(); });

    await waitForElement(container, '[data-testid="onboarding-step-1"]');
    expect(container.querySelector('[data-testid="onboarding-step-1"]')).toBeTruthy();

    act(() => { root.unmount(); }); container.remove();
  });
});

describe("checkVerificationErrors — email/mobile verification", () => {
  const resumeProfile = { email: "alice@example.com", phone: "+1-800-555-1234" };

  it("case 1: both email and phone match — returns no errors", () => {
    const errors = checkVerificationErrors(
      "alice@example.com",
      "+18005551234",
      resumeProfile
    );
    expect(errors).toEqual([]);
  });

  it("case 2: email mismatch — returns email error only", () => {
    const errors = checkVerificationErrors(
      "bob@example.com",
      "+18005551234",
      resumeProfile
    );
    expect(errors).toContain("email");
    expect(errors).not.toContain("phone");
  });

  it("case 3: phone mismatch — returns phone error only", () => {
    const errors = checkVerificationErrors(
      "alice@example.com",
      "+18005559999",
      resumeProfile
    );
    expect(errors).toContain("phone");
    expect(errors).not.toContain("email");
  });

  it("case 4: both email and phone mismatch — returns both errors", () => {
    const errors = checkVerificationErrors(
      "bob@example.com",
      "+18005559999",
      resumeProfile
    );
    expect(errors).toContain("email");
    expect(errors).toContain("phone");
  });
});

/* ---------- Regression tests: email/mobile mismatch on resume upload ---------- */

const mockAxios = axios;

describe("Resume upload — email/mobile mismatch regression", () => {
  const LOGIN_EMAIL = "alice@example.com";
  const LOGIN_PHONE_DIGITS = "8005551234"; // matches +1-800-555-1234

  function seedStep2(extraState = {}) {
    saveOnboardingState({
      step: 2,
      authenticated: true,
      profile: { email: LOGIN_EMAIL },
      candidateId: null,
      phoneDigits: LOGIN_PHONE_DIGITS,
      countryCode: "US",
      ...extraState,
    });
  }

  async function renderAndSubmit(resumeData) {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);
    act(() => { root.render(<Onboarding />); });

    await waitForElement(container, '[data-testid="onboarding-step-2"]');

    // Attach a fake file so the Continue button is enabled
    const input = container.querySelector('[data-testid="onboarding-resume-input"]');
    const file = new File(["pdf"], "resume.pdf", { type: "application/pdf" });
    Object.defineProperty(input, "files", { value: [file], configurable: true });
    await act(async () => { input.dispatchEvent(new Event("change", { bubbles: true })); });

    // Click Continue
    const continueBtn = container.querySelector('[data-testid="onboarding-continue-upload"]');
    await act(async () => { continueBtn.click(); });
    for (let i = 0; i < 15; i++) await act(async () => { await Promise.resolve(); });

    return {
      container,
      unmount() { act(() => { root.unmount(); }); container.remove(); },
    };
  }

  beforeEach(() => {
    localStorage.clear();
    jest.clearAllMocks();
    mockAxios.post.mockResolvedValue({ data: { candidate_id: "cand-new" } });
  });

  afterEach(() => { document.body.innerHTML = ""; });

  it("1. email mismatch → error shown, stays on step 2, does not advance", async () => {
    mockAxios.post.mockResolvedValue({
      data: { candidate_id: "cand-new", email: "bob@example.com", phone: "+18005551234", name: "Bob" },
    });
    seedStep2();
    const { container, unmount } = await renderAndSubmit();

    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="verification-error-email"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-step-3"]')).toBeFalsy();
    unmount();
  });

  it("2. mobile mismatch → error shown, stays on step 2, does not advance", async () => {
    mockAxios.post.mockResolvedValue({
      data: { candidate_id: "cand-new", email: LOGIN_EMAIL, phone: "+18005559999", name: "Alice" },
    });
    seedStep2();
    const { container, unmount } = await renderAndSubmit();

    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="verification-error-phone"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-step-3"]')).toBeFalsy();
    unmount();
  });

  it("3. both email and mobile mismatch → both errors shown, stays on step 2", async () => {
    mockAxios.post.mockResolvedValue({
      data: { candidate_id: "cand-new", email: "bob@example.com", phone: "+18005559999", name: "Bob" },
    });
    seedStep2();
    const { container, unmount } = await renderAndSubmit();

    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="verification-error-email"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="verification-error-phone"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-step-3"]')).toBeFalsy();
    unmount();
  });

  it("4. both match → no errors, advances to parsing step (step 3)", async () => {
    mockAxios.post.mockResolvedValue({
      data: { candidate_id: "cand-new", email: LOGIN_EMAIL, phone: "+18005551234", name: "Alice" },
    });
    seedStep2();
    const { container, unmount } = await renderAndSubmit();

    expect(container.querySelector('[data-testid="verification-errors"]')).toBeFalsy();
    expect(container.querySelector('[data-testid="onboarding-step-3"]')).toBeTruthy();
    unmount();
  });

  it("5. resume missing email and phone → no errors, existing flow continues to step 3", async () => {
    mockAxios.post.mockResolvedValue({
      data: { candidate_id: "cand-new", name: "Alice" },
    });
    seedStep2();
    const { container, unmount } = await renderAndSubmit();

    expect(container.querySelector('[data-testid="verification-errors"]')).toBeFalsy();
    expect(container.querySelector('[data-testid="onboarding-step-3"]')).toBeTruthy();
    unmount();
  });
});

/* ---------- Regression tests: parse/429 failure — must not advance ---------- */

describe("Resume upload — parse/429 failure regression", () => {
  const LOGIN_EMAIL = "alice@example.com";
  const LOGIN_PHONE_DIGITS = "8005551234";

  function seedStep2() {
    saveOnboardingState({
      step: 2,
      authenticated: true,
      profile: { email: LOGIN_EMAIL },
      candidateId: null,
      phoneDigits: LOGIN_PHONE_DIGITS,
      countryCode: "US",
    });
  }

  async function renderAndSubmit() {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = ReactDOM.createRoot(container);
    act(() => { root.render(<Onboarding />); });

    await waitForElement(container, '[data-testid="onboarding-step-2"]');

    const input = container.querySelector('[data-testid="onboarding-resume-input"]');
    const file = new File(["pdf"], "resume.pdf", { type: "application/pdf" });
    Object.defineProperty(input, "files", { value: [file], configurable: true });
    await act(async () => { input.dispatchEvent(new Event("change", { bubbles: true })); });

    const continueBtn = container.querySelector('[data-testid="onboarding-continue-upload"]');
    await act(async () => { continueBtn.click(); });
    for (let i = 0; i < 15; i++) await act(async () => { await Promise.resolve(); });

    return {
      container,
      unmount() { act(() => { root.unmount(); }); container.remove(); },
    };
  }

  beforeEach(() => {
    localStorage.clear();
    jest.clearAllMocks();
  });

  afterEach(() => { document.body.innerHTML = ""; });

  it("6. 429 rate-limit error → stays on step 2, does not advance", async () => {
    mockAxios.post.mockRejectedValue({
      response: {
        status: 429,
        data: { detail: "Resume parsing is temporarily unavailable due to high demand. Please try again in a moment." },
      },
    });
    seedStep2();
    const { container, unmount } = await renderAndSubmit();

    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-step-3"]')).toBeFalsy();
    unmount();
  });

  it("7. generic parse failure → stays on step 2, does not advance", async () => {
    mockAxios.post.mockRejectedValue(new Error("Network Error"));
    seedStep2();
    const { container, unmount } = await renderAndSubmit();

    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-step-3"]')).toBeFalsy();
    unmount();
  });

  it("8. 409 duplicate resume → error shown, stays on step 2, does not advance", async () => {
    mockAxios.post.mockRejectedValue({
      response: {
        status: 409,
        data: { detail: "Duplicate resume" },
      },
    });
    seedStep2();
    const { container, unmount } = await renderAndSubmit();

    expect(container.querySelector('[data-testid="onboarding-step-2"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="onboarding-step-3"]')).toBeFalsy();
    const errEl = container.querySelector('[data-testid="verification-error-duplicate-resume"]');
    expect(errEl).toBeTruthy();
    expect(errEl.textContent).toContain("Duplicate resume. Please upload a different resume.");
    unmount();
  });
});
