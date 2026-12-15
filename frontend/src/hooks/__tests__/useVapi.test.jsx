import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";
import useVapi, {
  getVapiErrorMessage,
  mergeTranscriptChunk,
  transcriptRevision,
  VAPI_STATES,
} from "../useVapi";

const instances = [];

vi.mock("@vapi-ai/web", () => ({
  default: class MockVapi {
    constructor() {
      this.handlers = {};
      this.stop = vi.fn();
      this.removeAllListeners = vi.fn(() => { this.handlers = {}; });
      instances.push(this);
    }

    on(event, handler) {
      this.handlers[event] = handler;
      return this;
    }

    async start() {
      return MockVapi.nextCall ?? null;
    }
  },
}));

function Harness({ onValue }) {
  const value = useVapi({ publicKey: "public", assistantId: "assistant" });
  React.useEffect(() => onValue(value), [onValue, value]);
  return null;
}

describe("useVapi lifecycle", () => {
  let container;
  let root;
  let latest;

  beforeEach(() => {
    instances.length = 0;
    latest = null;
    container = document.createElement("div");
    document.body.appendChild(container);
    root = ReactDOM.createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  it("extracts nested Vapi/Daily error details", () => {
    expect(getVapiErrorMessage({
      type: "daily-error",
      error: { message: "Meeting ended due to ejection" },
    })).toBe("Meeting ended due to ejection");
  });

  it("moves a normal call end to processing and preserves the latest transcript", async () => {
    act(() => root.render(<Harness onValue={(value) => { latest = value; }} />));
    await act(async () => { await latest.startCall(); });
    const vapi = instances[0];

    act(() => vapi.handlers.message({
      type: "transcript",
      role: "user",
      transcript: "I build APIs.",
      transcriptType: "final",
    }));
    act(() => vapi.handlers["call-end"]());

    expect(latest.callState).toBe(VAPI_STATES.PROCESSING);
    expect(latest.transcript).toEqual([
      {
        role: "user",
        text: "I build APIs.",
        final: true,
        committed: "I build APIs.",
        segments: 1,
      },
    ]);
  });

  it("shows Eve's word-by-word chunks as one sentence", async () => {
    act(() => root.render(<Harness onValue={(value) => { latest = value; }} />));
    await act(async () => { await latest.startCall(); });
    const vapi = instances[0];
    const say = (role, transcript, transcriptType = "final") =>
      act(() => vapi.handlers.message({ type: "transcript", role, transcript, transcriptType }));

    say("assistant", "Hello");
    say("assistant", "Vaibhav,");
    say("assistant", "how", "partial");
    say("assistant", "how are you?");
    say("user", "I'm good.");

    expect(latest.transcript.map(({ role, text }) => ({ role, text }))).toEqual([
      { role: "assistant", text: "Hello Vaibhav, how are you?" },
      { role: "user", text: "I'm good." },
    ]);
  });

  it("keeps the Vapi call id once the call has started", async () => {
    act(() => root.render(<Harness onValue={(value) => { latest = value; }} />));
    const MockVapi = (await import("@vapi-ai/web")).default;
    MockVapi.nextCall = { id: "call-123" };
    try {
      await act(async () => { await latest.startCall(); });
    } finally {
      MockVapi.nextCall = undefined;
    }
    const vapi = instances[0];
    // Vapi can announce the start after start() resolved; the id stays.
    act(() => vapi.handlers["call-start"]());
    expect(latest.callId.current).toBe("call-123");

    act(() => vapi.handlers["call-start-success"]({ callId: "call-456" }));
    expect(latest.callId.current).toBe("call-456");
  });

  it("removes SDK listeners on unmount", async () => {
    act(() => root.render(<Harness onValue={(value) => { latest = value; }} />));
    await act(async () => { await latest.startCall(); });
    const vapi = instances[0];

    act(() => root.unmount());

    expect(vapi.stop).toHaveBeenCalledTimes(1);
    expect(vapi.removeAllListeners).toHaveBeenCalledTimes(1);
  });
});

describe("mergeTranscriptChunk", () => {
  it("keeps finalized text while a partial chunk updates", () => {
    let turns = mergeTranscriptChunk([], "assistant", "Tell me", true);
    turns = mergeTranscriptChunk(turns, "assistant", "about", false);
    expect(turns[0].text).toBe("Tell me about");
    turns = mergeTranscriptChunk(turns, "assistant", "about your role.", false);
    expect(turns[0].text).toBe("Tell me about your role.");
    turns = mergeTranscriptChunk(turns, "assistant", "about your last role.", true);
    expect(turns).toHaveLength(1);
    expect(turns[0]).toMatchObject({
      text: "Tell me about your last role.",
      final: true,
      segments: 2,
    });
  });

  it("starts a new turn when the speaker changes", () => {
    let turns = mergeTranscriptChunk([], "assistant", "Hi there.", true);
    turns = mergeTranscriptChunk(turns, "user", "Hello.", true);
    turns = mergeTranscriptChunk(turns, "assistant", "Great.", true);
    expect(turns.map((turn) => turn.role)).toEqual(["assistant", "user", "assistant"]);
  });

  it("ignores an empty chunk from a new speaker", () => {
    const turns = mergeTranscriptChunk([], "user", "   ", true);
    expect(turns).toEqual([]);
  });

  it("grows the revision with every finalized chunk, not every turn", () => {
    let turns = mergeTranscriptChunk([], "assistant", "Hello", true);
    expect(transcriptRevision(turns)).toBe(1);
    turns = mergeTranscriptChunk(turns, "assistant", "Vaibhav", false);
    turns = mergeTranscriptChunk(turns, "assistant", "Vaibhav", true);
    expect(transcriptRevision(turns)).toBe(2);
    turns = mergeTranscriptChunk(turns, "user", "Hi", true);
    expect(transcriptRevision(turns)).toBe(3);
    expect(turns).toHaveLength(2);
  });
});
