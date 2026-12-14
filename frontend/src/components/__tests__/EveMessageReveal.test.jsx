import { act } from "react";
import ReactDOM from "react-dom/client";

import { EveMessage, revealStepMs } from "../ChatHub";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const REPLY = "Lead with the automation work. Want to practise it?";

describe("Eve's word-by-word reveal", () => {
  let container;
  let root;
  const originalMatchMedia = window.matchMedia;

  function mockMotion(reduce) {
    window.matchMedia = jest.fn(() => ({ matches: reduce }));
  }

  function renderMessage(props) {
    act(() => {
      root.render(<EveMessage content={REPLY} {...props} />);
    });
  }

  beforeEach(() => {
    jest.useFakeTimers();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = ReactDOM.createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    window.matchMedia = originalMatchMedia;
    jest.useRealTimers();
  });

  it("reveals a new reply word by word, then shows the plain text", () => {
    mockMotion(false);
    const onReveal = jest.fn();
    renderMessage({ id: "reveal-1", reveal: true, onReveal });
    const revealing = container.querySelector('[data-testid="eve-message-revealing"]');
    expect(revealing.textContent).toBe("Lead ");
    expect(revealing.getAttribute("aria-hidden")).toBe("true");
    expect(container.querySelector(".sr-only").textContent).toBe(REPLY);

    act(() => { jest.advanceTimersByTime(revealStepMs(8) * 3); });
    expect(container.querySelector('[data-testid="eve-message-revealing"]').textContent)
      .toBe("Lead with the automation ");

    act(() => { jest.advanceTimersByTime(5000); });
    expect(container.querySelector('[data-testid="eve-message-revealing"]')).toBeNull();
    expect(container.textContent).toBe(REPLY);
    expect(onReveal).toHaveBeenCalled();
  });

  it("reveals each message only once", () => {
    mockMotion(false);
    renderMessage({ id: "reveal-once", reveal: true });
    act(() => { jest.advanceTimersByTime(5000); });
    act(() => root.unmount());
    root = ReactDOM.createRoot(container);
    renderMessage({ id: "reveal-once", reveal: true });
    expect(container.querySelector('[data-testid="eve-message-revealing"]')).toBeNull();
    expect(container.textContent).toBe(REPLY);
  });

  it("shows the whole reply at once for reduced motion", () => {
    mockMotion(true);
    renderMessage({ id: "reduced", reveal: true });
    expect(container.querySelector('[data-testid="eve-message-revealing"]')).toBeNull();
    expect(container.textContent).toBe(REPLY);
  });

  it("shows restored messages at once", () => {
    mockMotion(false);
    renderMessage({ id: "restored" });
    expect(container.textContent).toBe(REPLY);
  });

  it("paces long replies faster and short replies slower, within bounds", () => {
    expect(revealStepMs(0)).toBe(18);
    expect(revealStepMs(10)).toBe(45);
    expect(revealStepMs(100)).toBe(18);
    expect(revealStepMs(50)).toBe(28);
  });
});
