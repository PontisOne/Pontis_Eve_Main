import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";
import useVapi, { getVapiErrorMessage, VAPI_STATES } from "../useVapi";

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

    async start() {}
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
      { role: "user", text: "I build APIs.", final: true },
    ]);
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
