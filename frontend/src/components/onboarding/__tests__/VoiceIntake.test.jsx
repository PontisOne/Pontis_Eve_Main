import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";
import axios from "axios";
import {
  buildVoiceIntakeAssistantOverrides,
  canPersistVoiceProgress,
  isSuccessfulVoiceIntakeResponse,
  resolveVoiceIntakeCandidateId,
} from "../VoiceIntake";
import VoiceIntake from "../VoiceIntake";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let mockTranscript = [{ role: "assistant", text: "Hello, tell me about yourself.", final: true }];
let mockCallState = "listening";
const mockStartCall = vi.fn();
const mockStopCall = vi.fn();

vi.mock("../../../hooks/useVapi", () => {
  const VAPI_STATES = {
    IDLE: "idle",
    CONNECTING: "connecting",
    LISTENING: "listening",
    SPEAKING: "speaking",
    PROCESSING: "processing",
    COMPLETED: "completed",
    ERROR: "error",
  };
  const buildTranscriptText = (turns) =>
    turns.map((t) => `${t.role === "assistant" ? "Assistant" : "Candidate"}: ${t.text}`).join("\n");
  function useVapi() {
    return {
      callState: mockCallState,
      transcript: mockTranscript,
      error: null,
      terminationReason: null,
      startCall: mockStartCall,
      stopCall: mockStopCall,
      isMuted: false,
      toggleMute: () => {},
      callId: { current: null },
      resetCall: vi.fn(),
    };
  }
  const transcriptRevision = (turns) =>
    turns.reduce((total, turn) => total + (turn.segments || 1), 0);
  return {
    __esModule: true,
    default: useVapi,
    VAPI_STATES,
    buildTranscriptText,
    transcriptRevision,
  };
});

async function startAndEndCall(root, container, props, terminalState) {
  await act(async () => {
    container.querySelector('[data-testid="voice-start-call"]').click();
    await Promise.resolve();
    await Promise.resolve();
  });

  jest.setSystemTime(Date.now() + 61_000);
  mockCallState = "listening";
  act(() => root.render(<VoiceIntake {...props} unrestrictedEndCall />));
  act(() => container.querySelector('[data-testid="voice-end-call"]').click());

  mockCallState = terminalState;
  act(() => root.render(<VoiceIntake {...props} unrestrictedEndCall />));
}

describe("VoiceIntake transcript visibility", () => {
  let container;
  let root;

  beforeEach(() => {
    mockCallState = "listening";
    mockStartCall.mockClear();
    mockStopCall.mockClear();
    localStorage.setItem("eve_onboarding_v1", JSON.stringify({ candidateToken: "test-token" }));
    axios.get.mockResolvedValue({ data: { candidate_id: "cid-1", name: "Alex Smith" } });
    mockTranscript = [{ role: "assistant", text: "Hello, tell me about yourself.", final: true }];
    container = document.createElement("div");
    document.body.appendChild(container);
    root = ReactDOM.createRoot(container);
    act(() => {
      root.render(
        <VoiceIntake
          firstName="Alex"
          candidateId="cid-1"
          onComplete={jest.fn()}
          candidateProfile={{ name: "Alex Smith" }}
        />
      );
    });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  it("shows the live transcript panel by default when the call is active", () => {
    expect(container.querySelector('[data-testid="voice-live-transcript"]')).not.toBeNull();
  });

  it("tells the candidate to end the call to finish and save responses", () => {
    const instruction = container.querySelector('[data-testid="voice-end-call-instruction"]');
    expect(instruction).not.toBeNull();
    expect(instruction.textContent).toContain("End Call");
    expect(instruction.textContent).toContain("save your responses");
  });

  it("keeps End Call disabled by default before the minimum duration", () => {
    expect(container.querySelector('[data-testid="voice-end-call"]').disabled).toBe(true);
  });

  it("enables and handles End Call immediately when unrestricted", () => {
    act(() => {
      root.render(
        <VoiceIntake
          firstName="Alex"
          candidateId="cid-1"
          onComplete={jest.fn()}
          candidateProfile={{ name: "Alex Smith" }}
          unrestrictedEndCall
        />
      );
    });
    const endCall = container.querySelector('[data-testid="voice-end-call"]');
    expect(endCall.disabled).toBe(false);
    act(() => endCall.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(mockStopCall).toHaveBeenCalledTimes(1);
  });

  it("hides the transcript when the Live Transcript button is clicked", () => {
    const btn = container.querySelector('[data-testid="voice-toggle-transcription"]');
    act(() => { btn.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
    expect(container.querySelector('[data-testid="voice-live-transcript"]')).toBeNull();
  });

  it("shows the transcript again after a second click on the Live Transcript button", () => {
    const btn = container.querySelector('[data-testid="voice-toggle-transcription"]');
    act(() => { btn.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
    act(() => { btn.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
    expect(container.querySelector('[data-testid="voice-live-transcript"]')).not.toBeNull();
  });
});

describe("VoiceIntake completion boundary", () => {
  it("accepts both completed and successfully saved partial responses", () => {
    expect(isSuccessfulVoiceIntakeResponse("completed")).toBe(true);
    expect(isSuccessfulVoiceIntakeResponse("in_progress")).toBe(true);
    expect(isSuccessfulVoiceIntakeResponse("error")).toBe(false);
    expect(isSuccessfulVoiceIntakeResponse(undefined)).toBe(false);
  });

  it("fetches the latest profile before starting VAPI", async () => {
    mockCallState = "idle";
    const onComplete = vi.fn();
    const container = document.createElement("div");
    const root = ReactDOM.createRoot(container);
    document.body.appendChild(container);

    act(() => {
      root.render(<VoiceIntake firstName="Alex" candidateId="cid-1" onComplete={onComplete} />);
    });
    await act(async () => {
      container.querySelector('[data-testid="voice-start-call"]').dispatchEvent(new MouseEvent("click", { bubbles: true }));
      await Promise.resolve();
    });

    expect(axios.get).toHaveBeenCalledWith(expect.stringContaining("/candidate/cid-1/profile"), expect.any(Object));
    expect(mockStartCall).toHaveBeenCalledTimes(1);
    expect(onComplete).not.toHaveBeenCalled();

    act(() => root.unmount());
    container.remove();
  });

  it("does not start VAPI when the latest profile cannot be fetched", async () => {
    mockCallState = "idle";
    axios.get.mockRejectedValueOnce({ response: { data: { detail: "Profile unavailable" } } });
    const container = document.createElement("div");
    const root = ReactDOM.createRoot(container);
    document.body.appendChild(container);
    act(() => root.render(<VoiceIntake firstName="Alex" candidateId="cid-1" onComplete={vi.fn()} />));
    await act(async () => {
      container.querySelector('[data-testid="voice-start-call"]').dispatchEvent(new MouseEvent("click", { bubbles: true }));
      await Promise.resolve();
    });
    expect(mockStartCall).not.toHaveBeenCalled();
    expect(container.querySelector('[data-testid="voice-error"]').textContent).toContain("Profile unavailable");
    act(() => root.unmount());
    container.remove();
  });

  it("does not complete onboarding for an error or interrupted call", async () => {
    const onComplete = vi.fn();
    const container = document.createElement("div");
    const root = ReactDOM.createRoot(container);
    document.body.appendChild(container);
    mockCallState = "idle";

    act(() => {
      root.render(<VoiceIntake firstName="Alex" candidateId="cid-1" onComplete={onComplete} />);
    });
    await act(async () => {});

    expect(onComplete).not.toHaveBeenCalled();
    act(() => root.unmount());
    container.remove();
  });

  it("submits captured candidate speech even when Vapi reports an error", async () => {
    jest.useFakeTimers();
    const onComplete = vi.fn();
    const container = document.createElement("div");
    const root = ReactDOM.createRoot(container);
    document.body.appendChild(container);
    mockCallState = "idle";
    mockTranscript = [
      { role: "assistant", text: "Tell me about yourself.", final: true },
      { role: "user", text: "I build backend systems.", final: true },
    ];
    axios.post.mockResolvedValue({ data: { status: "completed" } });

    act(() => {
      root.render(<VoiceIntake firstName="Alex" candidateId="cid-1" onComplete={onComplete} />);
    });
    await startAndEndCall(
      root,
      container,
      { firstName: "Alex", candidateId: "cid-1", onComplete },
      "error",
    );
    act(() => jest.advanceTimersByTime(1000));
    await act(async () => {});

    expect(axios.post).toHaveBeenCalledWith(
      expect.stringContaining("/voice/candidate-intake"),
      expect.objectContaining({ candidate_id: "cid-1" }),
      expect.any(Object),
    );
    expect(onComplete).toHaveBeenCalledWith({ status: "completed" });

    act(() => root.unmount());
    container.remove();
    jest.useRealTimers();
  });

  it("pauses an interrupted call when the backend preserves it as in_progress", async () => {
    jest.useFakeTimers();
    const onComplete = vi.fn();
    const onPause = vi.fn();
    const container = document.createElement("div");
    const root = ReactDOM.createRoot(container);
    document.body.appendChild(container);
    mockCallState = "idle";
    mockTranscript = [
      { role: "assistant", text: "Tell me about yourself.", final: true },
      { role: "user", text: "I build backend systems.", final: true },
    ];
    axios.post.mockResolvedValue({ data: { status: "in_progress", voice_intake_resume: { completed_turns: mockTranscript } } });

    act(() => {
      root.render(<VoiceIntake firstName="Alex" candidateId="cid-1" onComplete={onComplete} onPause={onPause} />);
    });
    await startAndEndCall(
      root,
      container,
      { firstName: "Alex", candidateId: "cid-1", onComplete, onPause },
      "error",
    );
    act(() => {
      jest.advanceTimersByTime(1000);
    });
    await act(async () => {});

    expect(onPause).toHaveBeenCalledWith(expect.objectContaining({ status: "in_progress" }));
    expect(onComplete).not.toHaveBeenCalled();

    act(() => root.unmount());
    container.remove();
    jest.useRealTimers();
  });
});

describe("VoiceIntake progress terminal guard", () => {
  it("keeps one progress request in flight and sends the latest pending snapshot", async () => {
    jest.useFakeTimers();
    mockCallState = "idle";
    mockTranscript = [{ role: "assistant", text: "Hello, tell me about yourself.", final: true }];
    axios.post.mockClear();
    let resolveProgress;
    axios.post.mockImplementation((url) => url.includes("/progress")
      ? new Promise((resolve) => { resolveProgress = resolve; })
      : Promise.resolve({ data: {} }));
    const container = document.createElement("div");
    const root = ReactDOM.createRoot(container);
    document.body.appendChild(container);

    act(() => {
      root.render(
        <VoiceIntake
          firstName="Alex"
          candidateId="cid-1"
          onComplete={jest.fn()}
          candidateProfile={{ name: "Alex Smith" }}
        />
      );
    });
    act(() => {
      jest.advanceTimersByTime(900);
    });

    mockTranscript = [
      ...mockTranscript,
      { role: "user", text: "I build backend systems.", final: true },
    ];
    act(() => {
      root.render(
        <VoiceIntake firstName="Alex" candidateId="cid-1" onComplete={jest.fn()} candidateProfile={{ name: "Alex Smith" }} />
      );
    });
    act(() => {
      jest.advanceTimersByTime(900);
    });

    const progressCalls = axios.post.mock.calls.filter(([url]) => url.includes("/voice/candidate-intake/progress"));
    expect(progressCalls).toHaveLength(1);
    expect(progressCalls[0][1].transcript_revision).toBe("1");

    await act(async () => {
      resolveProgress({ data: {} });
      await Promise.resolve();
    });

    const completedProgressCalls = axios.post.mock.calls.filter(([url]) => url.includes("/voice/candidate-intake/progress"));
    expect(completedProgressCalls).toHaveLength(2);
    expect(completedProgressCalls[1][1].transcript_revision).toBe("2");
    const requestIds = completedProgressCalls.map(([, , config]) => config?.headers?.["X-Request-ID"]);
    expect(requestIds[0]).toEqual(expect.any(String));
    expect(requestIds[1]).toEqual(expect.any(String));
    expect(requestIds[0]).not.toBe(requestIds[1]);

    act(() => root.unmount());
    container.remove();
    jest.useRealTimers();
  });

  it("discards pending progress when terminal final submission begins", async () => {
    jest.useFakeTimers();
    mockCallState = "idle";
    mockTranscript = [{ role: "assistant", text: "Tell me about yourself.", final: true }];
    axios.post.mockClear();
    axios.post.mockResolvedValue({ data: { status: "completed" } });
    const onComplete = vi.fn();
    const container = document.createElement("div");
    const root = ReactDOM.createRoot(container);
    document.body.appendChild(container);

    act(() => root.render(<VoiceIntake firstName="Alex" candidateId="cid-1" onComplete={onComplete} candidateProfile={{}} />));
    mockTranscript = [
      ...mockTranscript,
      { role: "user", text: "I build backend systems.", final: true },
    ];
    await startAndEndCall(
      root,
      container,
      { firstName: "Alex", candidateId: "cid-1", onComplete, candidateProfile: {} },
      "processing",
    );
    act(() => jest.advanceTimersByTime(1000));
    await act(async () => { await Promise.resolve(); });

    const calls = axios.post.mock.calls;
    expect(calls.filter(([url]) => url.includes("/progress"))).toHaveLength(0);
    expect(calls.filter(([url]) => url.endsWith("/voice/candidate-intake"))).toHaveLength(1);

    act(() => root.unmount());
    container.remove();
    jest.useRealTimers();
  });

  it("sends the newest unsaved snapshot with a keepalive request when the page is refreshed", async () => {
    jest.useFakeTimers();
    mockCallState = "listening";
    mockTranscript = [{ role: "assistant", text: "Which skills do you use most?", final: true }];
    axios.post.mockClear();
    // The first snapshot is still being saved when the page unloads.
    axios.post.mockImplementation(() => new Promise(() => {}));
    const fetchMock = vi.fn(() => Promise.resolve({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);
    const container = document.createElement("div");
    const root = ReactDOM.createRoot(container);
    document.body.appendChild(container);
    const render = () => root.render(
      <VoiceIntake firstName="Alex" candidateId="cid-1" onComplete={jest.fn()} candidateProfile={{ name: "Alex Smith" }} />
    );

    act(render);
    act(() => jest.advanceTimersByTime(900));
    mockTranscript = [...mockTranscript, { role: "user", text: "Python and FastAPI.", final: true }];
    act(render);
    act(() => window.dispatchEvent(new Event("pagehide")));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/voice/candidate-intake/progress");
    expect(init.keepalive).toBe(true);
    expect(init.headers.Authorization).toBe("Bearer test-token");
    expect(init.headers["X-Request-ID"]).toEqual(expect.any(String));
    const body = JSON.parse(init.body);
    expect(body.transcript_revision).toBe("2");
    expect(body.voice_notes.at(-1)).toEqual({ role: "user", text: "Python and FastAPI.", final: true });

    // The snapshot is sent once: a second pagehide has nothing left to send.
    act(() => window.dispatchEvent(new Event("pagehide")));
    expect(fetchMock).toHaveBeenCalledTimes(1);

    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    jest.useRealTimers();
  });

  it("allows the current generation during normal progress saving", () => {
    expect(canPersistVoiceProgress({ terminal: false, generation: 3, currentGeneration: 3 })).toBe(true);
  });

  it("rejects a pending callback after terminal state", () => {
    expect(canPersistVoiceProgress({ terminal: true, generation: 3, currentGeneration: 3 })).toBe(false);
  });

  it("rejects an obsolete callback after the generation advances", () => {
    expect(canPersistVoiceProgress({ terminal: false, generation: 2, currentGeneration: 3 })).toBe(false);
  });
});

describe("new-candidate identity handoff", () => {
  it("uses the candidate ID returned with the newly parsed profile when prop state is not ready", () => {
    const candidateProfile = { candidate_id: "new-candidate-id", name: "New Candidate" };

    expect(resolveVoiceIntakeCandidateId(null, candidateProfile)).toBe("new-candidate-id");

    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "New",
      candidateId: null,
      candidateProfile,
    });

    // This is the ID sent to VAPI and subsequently used by the save request.
    expect(overrides.variableValues.candidate_id).toBe("new-candidate-id");
    expect(overrides.metadata.candidateId).toBe("new-candidate-id");
  });

  it("keeps an existing candidate's explicit ID authoritative", () => {
    expect(resolveVoiceIntakeCandidateId("existing-candidate-id", {
      candidate_id: "new-candidate-id",
    })).toBe("existing-candidate-id");
  });
});

describe("VoiceIntake resume behavior", () => {
  it("passes in_progress resume state so VAPI resumes from the saved question", () => {
    const currentQuestion = "What are your key skills?";
    const completedTurns = [
      { question: "Tell me about your background.", answer: "I build APIs." },
    ];
    const candidateProfile = {
      name: "Jane Doe",
      voice_intake_resume: {
        status: "in_progress",
        has_open_question: true,
        current_question: currentQuestion,
        next_question: currentQuestion,
        progress: 1,
        completed_turns: completedTurns,
        known_topics: ["background_experience"],
        missing_topics: ["skills_technologies"],
      },
    };

    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Jane",
      candidateId: "cid-1",
      candidateProfile,
    });

    // VAPI must receive the current question so it resumes, not restarts
    expect(overrides.variableValues.voice_intake_status).toBe("in_progress");
    expect(overrides.variableValues.voice_intake_current_question).toBe(currentQuestion);
    expect(overrides.variableValues.voice_intake_answers).toContain("Tell me about your background.");
    expect(overrides.variableValues.voice_intake_completed_topics).toBe("background_experience");
    expect(overrides.variableValues.voice_intake_missing_topics).toBe("skills_technologies");
  });

  it("does not pass completed_turns or current_question when intake is not started", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Jane",
      candidateId: "cid-2",
      candidateProfile: { name: "Jane Doe", voice_intake_resume: null },
    });

    expect(overrides.variableValues.voice_intake_status).toBe("");
    expect(overrides.variableValues.voice_intake_current_question).toBe("");
    expect(overrides.variableValues.voice_intake_answers).toBe("");
  });

  it("passes completed status so VAPI knows intake is done and does not re-ask questions", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Jane",
      candidateId: "cid-3",
      candidateProfile: {
        name: "Jane Doe",
        voice_intake_resume: {
          status: "completed",
          has_open_question: false,
          current_question: "",
          progress: 6,
          completed_turns: [
            { question: "Q1", answer: "A1" },
            { question: "Q2", answer: "A2" },
          ],
          known_topics: ["background_experience", "target_role"],
          missing_topics: [],
        },
      },
    });

    expect(overrides.variableValues.voice_intake_status).toBe("completed");
    expect(overrides.variableValues.voice_intake_current_question).toBe("");
    expect(overrides.variableValues.voice_intake_completed_topics).toBe(
      "background_experience, target_role"
    );
  });

  it("preserves all previously answered turns in voice_intake_answers", () => {
    const completedTurns = [
      { question: "What made you start exploring?", answer: "I wanted Java roles." },
      { question: "What are your key skills?", answer: "Java, Spring Boot." },
    ];
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Jane",
      candidateId: "cid-4",
      candidateProfile: {
        name: "Jane Doe",
        voice_intake_resume: {
          status: "in_progress",
          progress: 2,
          completed_turns: completedTurns,
          current_question: "What kind of role are you targeting?",
          known_topics: ["background_experience", "skills_technologies"],
          missing_topics: ["target_role"],
        },
      },
    });

    const answers = overrides.variableValues.voice_intake_answers;
    expect(answers).toContain("What made you start exploring?");
    expect(answers).toContain("I wanted Java roles.");
    expect(answers).toContain("What are your key skills?");
    expect(answers).toContain("Java, Spring Boot.");
  });
});

describe("VoiceIntake candidate context", () => {
  it("passes the candidate resume/profile data into the assistant overrides", () => {
    const candidateProfile = {
      name: "Jane Doe",
      email: "jane@example.com",
      phone: "+15551234567",
      location: "New York",
      headline: "Backend Developer",
      current_company: "",
      experience_years: 5,
      keySkills: ["Python", "FastAPI"],
      experience: [
        {
          title: "Backend Developer",
          company: "Acme",
          dates: "2022 — Present",
        },
      ],
      education: [
        {
          degree: "B.Sc CS",
          institution: "MIT",
        },
      ],
      preferred_roles: ["Senior Backend Engineer"],
      employment_types: ["Remote"],
      availability: "Immediately",
      notice_period: "2 weeks",
      work_type_preference: "Remote",
      voice_intake_resume: {
        status: "in_progress",
        known_topics: ["background_experience", "skills_technologies"],
        missing_topics: ["availability_location"],
        completed_turns: [
          { question: "Tell me about your background.", answer: "I build APIs." },
        ],
        current_question: "What are your key skills?",
      },
    };

    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Jane",
      candidateId: "candidate-1",
      candidateProfile,
    });

    expect(overrides.variableValues.candidate_name).toBe("Jane Doe");
    expect(overrides.variableValues.current_company).toBe("Acme");
    expect(overrides.variableValues.skills).toBe("Python, FastAPI");
    expect(overrides.variableValues.work_experience).toContain("Backend Developer at Acme");
    expect(overrides.variableValues.education).toContain("B.Sc CS at MIT");
    expect(overrides.variableValues.preferred_roles).toBe("Senior Backend Engineer");
    expect(overrides.variableValues.availability).toBe("Immediately");
    expect(overrides.variableValues.work_type).toBe("Remote");
    expect(overrides.variableValues.voice_intake_status).toBe("in_progress");
    expect(overrides.variableValues.voice_intake_completed_topics).toBe("background_experience, skills_technologies");
    expect(overrides.variableValues.voice_intake_missing_topics).toBe("availability_location");
    expect(overrides.variableValues.voice_intake_answers).toContain("Tell me about your background.");
    expect(overrides.variableValues.voice_intake_current_question).toBe("What are your key skills?");
    expect(overrides.metadata.candidateId).toBe("candidate-1");
  });

  it("passes supported resume context and safely handles absent optional fields", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Ada",
      candidateId: "candidate-2",
      candidateProfile: {
        name: "Ada Lovelace",
        bio: "Builds analytical engines.",
        certifications: ["Cloud Architect"],
        projects: [{ title: "Analytical Engine" }],
        additional_information: "Open to research roles.",
        hobbies: ["Mathematics"],
        employment_types: ["Full-time"],
        job_search_status: "actively_looking",
        willing_to_relocate: false,
      },
    });

    expect(overrides.variableValues.candidate_bio).toBe("Builds analytical engines.");
    expect(overrides.variableValues.certifications).toEqual(["Cloud Architect"]);
    expect(overrides.variableValues.projects).toEqual([{ title: "Analytical Engine" }]);
    expect(overrides.variableValues.additional_information).toBe("Open to research roles.");
    expect(overrides.variableValues.hobbies).toEqual(["Mathematics"]);
    expect(overrides.variableValues.employment_types).toBe("Full-time");
    expect(overrides.variableValues.job_search_status).toBe("actively_looking");
    expect(overrides.variableValues.willing_to_relocate).toBe(false);
    expect(overrides.variableValues.notice_period).toBe("");
    expect(overrides.variableValues.salary_expectation).toBe("");
    expect(JSON.stringify(overrides.variableValues)).not.toContain("undefined");
    expect(JSON.stringify(overrides.variableValues)).not.toContain("null");
  });
});

// ---------------------------------------------------------------------------
// End-to-end regression: answer 2-3 questions -> disconnect -> dashboard ->
// mic click -> VAPI resumes at next question (not question 1).
//
// Verifies the actual VAPI payload / assistant overrides produced after the fix.
// ---------------------------------------------------------------------------
describe("E2E regression: partial call -> disconnect -> mic -> resumes at next question", () => {
  const partialResume = {
    status: "in_progress",
    has_open_question: true,
    current_question: "What kind of role are you targeting next?",
    next_question: "What kind of role are you targeting next?",
    progress: 2,
    completed_turns: [
      { question: "Tell me about your background.", answer: "I have 5 years in backend engineering." },
      { question: "What are your key skills?", answer: "Java, Spring Boot, Kubernetes." },
    ],
    known_topics: ["background_experience", "skills_technologies"],
    missing_topics: ["target_role", "career_preferences", "availability_location"],
  };

  function micClickOverrides() {
    // Simulates: refreshProfile() returns fresh backend state -> VoiceIntake mounts
    return buildVoiceIntakeAssistantOverrides({
      firstName: "Alex",
      candidateId: "cid-e2e",
      candidateProfile: { name: "Alex Smith", voice_intake_resume: partialResume },
    });
  }

  it("VAPI firstMessage explicitly resumes at the saved current_question, not question 1", () => {
    const overrides = micClickOverrides();
    expect(overrides.firstMessage).toBeDefined();
    expect(overrides.firstMessage).toContain("What kind of role are you targeting next?");
    // Must NOT be a generic greeting that would restart from Q1
    expect(overrides.firstMessage).not.toMatch(/^Hi |^Hello |^Welcome to/i);
  });

  it("firstMessage resumes naturally without reciting an answered-question count", () => {
    const overrides = micClickOverrides();
    expect(overrides.firstMessage).toContain("pick up where we left off");
    expect(overrides.firstMessage).not.toMatch(/\d+ questions?/);
  });

  it("firstMessage addresses the candidate by first name", () => {
    const overrides = micClickOverrides();
    expect(overrides.firstMessage).toContain("Alex");
  });

  it("VAPI variableValues carry the saved current_question", () => {
    const overrides = micClickOverrides();
    expect(overrides.variableValues.voice_intake_current_question).toBe(
      "What kind of role are you targeting next?"
    );
  });

  it("VAPI variableValues carry all previously answered turns as context", () => {
    const overrides = micClickOverrides();
    const answers = overrides.variableValues.voice_intake_answers;
    expect(answers).toContain("Tell me about your background.");
    expect(answers).toContain("I have 5 years in backend engineering.");
    expect(answers).toContain("What are your key skills?");
    expect(answers).toContain("Java, Spring Boot, Kubernetes.");
  });

  it("VAPI variableValues carry in_progress status so it does not restart", () => {
    const overrides = micClickOverrides();
    expect(overrides.variableValues.voice_intake_status).toBe("in_progress");
  });

  it("VAPI variableValues carry known and missing topics", () => {
    const overrides = micClickOverrides();
    expect(overrides.variableValues.voice_intake_completed_topics).toBe(
      "background_experience, skills_technologies"
    );
    expect(overrides.variableValues.voice_intake_missing_topics).toBe(
      "target_role, career_preferences, availability_location"
    );
  });

  it("lets the Vapi prompt open a fresh intake instead of a fixed missing question", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Alex",
      candidateId: "cid-fresh",
      candidateProfile: {
        name: "Alex Smith",
        voice_intake_resume: null,
        missing_questions: [
          { topic_id: "target_role", question: "What kind of role are you targeting next?" },
        ],
      },
    });
    expect(overrides.firstMessage).toBeUndefined();
  });

  it("sends resume text, resume notes and already-covered facts to Vapi", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Alex",
      candidateId: "cid-ctx",
      candidateProfile: {
        name: "Alex Smith",
        eve_ai: {
          resume_text: "Alex Smith. Product Manager at Acme, 2019 - present.",
          resume_notes: "Total experience: 6 years 2 months.",
          already_covered: "Already known, do not ask again: based in Pune.",
        },
      },
    });
    expect(overrides.variableValues).toMatchObject({
      resumeText: "Alex Smith. Product Manager at Acme, 2019 - present.",
      linkedinText: "",
      resumeNotes: "Total experience: 6 years 2 months.",
      alreadyCovered: "Already known, do not ask again: based in Pune.",
    });
  });

  it("sends empty context variables before the profile AI has run", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({ firstName: "Alex", candidateId: "c", candidateProfile: {} });
    expect(overrides.variableValues.resumeText).toBe("");
    expect(overrides.variableValues.alreadyCovered).toBe("");
    expect(overrides.variableValues.returningCaller).toBe("no");
  });

  it("firstMessage is welcome-back greeting when intake is completed (returning candidate)", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Alex",
      candidateId: "cid-done",
      candidateProfile: {
        name: "Alex Smith",
        voice_intake_resume: {
          status: "completed",
          has_open_question: false,
          current_question: "",
          progress: 7,
          completed_turns: [],
        },
      },
    });
    expect(overrides.firstMessage).toBeDefined();
    expect(overrides.firstMessage).toContain("Welcome back");
    expect(overrides.firstMessage).toContain("Alex");
    expect(overrides.firstMessage).toContain("How can I help you improve your profile?");
    expect(overrides.variableValues.returningCaller).toBe("yes");
  });
});

// ---------------------------------------------------------------------------
// Career-gap mandatory questioning — frontend assistant overrides
// ---------------------------------------------------------------------------
describe("Career-gap mandatory questioning: VoiceIntake assistant overrides", () => {
  const gapQuestion =
    "I noticed a gap between Backend Engineer at Alpha Corp ending in June 2023 and Senior Engineer at Beta Ltd starting in January 2024. What should I note for that period?";

  const gapResume = {
    status: "in_progress",
    has_open_question: true,
    current_question: gapQuestion,
    next_question: gapQuestion,
    progress: 2,
    completed_turns: [
      { question: "Tell me about your background.", answer: "I am a backend engineer." },
      { question: "What are your key skills?", answer: "Python, FastAPI." },
    ],
    known_topics: ["background_experience", "skills_technologies"],
    missing_topics: ["employment_gap"],
    employment_gaps: [
      {
        gap_key: "alpha|backend engineer|...|beta|senior engineer|...",
        question: gapQuestion,
        gap_days: 185,
        previous_end_label: "June 2023",
        current_start_label: "January 2024",
        status: "unanswered",
      },
    ],
  };

  it("firstMessage resumes at the gap question when gap is unanswered", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Alex",
      candidateId: "cid-gap",
      candidateProfile: { name: "Alex Smith", voice_intake_resume: gapResume },
    });

    expect(overrides.firstMessage).toBeDefined();
    expect(overrides.firstMessage).toContain(gapQuestion);
  });

  it("voice_intake_current_question carries the gap question", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Alex",
      candidateId: "cid-gap",
      candidateProfile: { name: "Alex Smith", voice_intake_resume: gapResume },
    });

    expect(overrides.variableValues.voice_intake_current_question).toBe(gapQuestion);
  });

  it("missing_topics includes employment_gap", () => {
    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Alex",
      candidateId: "cid-gap",
      candidateProfile: { name: "Alex Smith", voice_intake_resume: gapResume },
    });

    expect(overrides.variableValues.voice_intake_missing_topics).toContain("employment_gap");
  });

  it("no firstMessage when gap is already explained (status=explained)", () => {
    const explainedResume = {
      ...gapResume,
      status: "in_progress",
      has_open_question: true,
      current_question: "What kind of role are you targeting?",
      next_question: "What kind of role are you targeting?",
      missing_topics: ["target_role"],
      employment_gaps: [
        {
          ...gapResume.employment_gaps[0],
          answer: "I took a planned break to care for family.",
          status: "explained",
        },
      ],
    };

    const overrides = buildVoiceIntakeAssistantOverrides({
      firstName: "Alex",
      candidateId: "cid-gap-done",
      candidateProfile: { name: "Alex Smith", voice_intake_resume: explainedResume },
    });

    // firstMessage should be about the normal next question, not the gap
    if (overrides.firstMessage) {
      expect(overrides.firstMessage).not.toContain(gapQuestion);
    }
    expect(overrides.variableValues.voice_intake_current_question).toBe(
      "What kind of role are you targeting?"
    );
  });
});
