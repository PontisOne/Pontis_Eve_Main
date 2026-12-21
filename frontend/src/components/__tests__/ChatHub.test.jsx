import React from "react";
import { act } from "react";
import ReactDOM from "react-dom/client";

import ChatHub from "../ChatHub";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

describe("ChatHub composer", () => {
  let container;
  let root;
  let onSend;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = ReactDOM.createRoot(container);
    onSend = jest.fn((event) => event.preventDefault());
    act(() => {
      root.render(
        <ChatHub
          chats={[]}
          inputValue=""
          setInputValue={jest.fn()}
          onSend={onSend}
          sending={false}
          quickActions={[]}
        />
      );
    });
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  it("uses a wrapping multiline textarea that caps its growth", () => {
    const input = container.querySelector('[data-testid="chat-text-input"]');
    expect(input.tagName).toBe("TEXTAREA");
    expect(input.getAttribute("wrap")).toBe("soft");

    Object.defineProperty(input, "scrollHeight", { configurable: true, value: 240 });
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
    act(() => {
      setter.call(input, "A long message");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });

    expect(input.style.height).toBe("160px");
    expect(input.style.overflowY).toBe("auto");
  });

  it("submits with Enter and keeps Shift + Enter for a newline", () => {
    const input = container.querySelector('[data-testid="chat-text-input"]');
    act(() => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(onSend).toHaveBeenCalledTimes(1);

    act(() => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", shiftKey: true, bubbles: true }));
    });
    expect(onSend).toHaveBeenCalledTimes(1);

    act(() => {
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true }));
    });
    expect(onSend).toHaveBeenCalledTimes(2);
  });

  it("shows a working state with a pause control while Eve is responding", () => {
    const onPause = jest.fn();
    act(() => {
      root.render(
        <ChatHub
          chats={[]}
          inputValue="Draft message"
          setInputValue={jest.fn()}
          onSend={onSend}
          sending={true}
          onPause={onPause}
        />
      );
    });

    expect(container.querySelector('[data-testid="typing-indicator"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="chat-pause-btn"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="chat-send-btn"]')).toBeNull();
    expect(container.querySelector('[data-testid="chat-text-input"]').disabled).toBe(true);

    act(() => {
      container.querySelector('[data-testid="chat-pause-btn"]').click();
    });
    expect(onPause).toHaveBeenCalledTimes(1);
  });

  it("offers Continue for a paused Eve response", () => {
    const onResume = jest.fn();
    act(() => {
      root.render(
        <ChatHub
          chats={[]}
          inputValue=""
          setInputValue={jest.fn()}
          onSend={onSend}
          sending={false}
          paused={true}
          onResume={onResume}
        />
      );
    });

    expect(container.querySelector('[data-testid="chat-send-btn"]')).toBeNull();
    act(() => { container.querySelector('[data-testid="chat-resume-btn"]').click(); });
    expect(onResume).toHaveBeenCalledTimes(1);
  });

  it("uses a phone control to talk to Eve", () => {
    const onMicClick = jest.fn();
    act(() => {
      root.render(
        <ChatHub
          chats={[]}
          inputValue=""
          setInputValue={jest.fn()}
          onSend={onSend}
          onMicClick={onMicClick}
          sending={false}
        />
      );
    });

    const voiceButton = container.querySelector('[data-testid="chat-voice-btn"]');
    expect(voiceButton).not.toBeNull();
    expect(voiceButton.getAttribute("aria-label")).toBe("Talk to Eve");
    expect(voiceButton.getAttribute("title")).toBe("Talk to Eve");

    act(() => voiceButton.click());
    expect(onMicClick).toHaveBeenCalledTimes(1);
  });

  it("opens the file picker and sends a selected text attachment", async () => {
    const onSendWithAttachment = vi.fn((event, selectedAttachment) => {
      event.preventDefault();
      expect(selectedAttachment).toMatchObject({ name: "notes.txt", content: "Career notes" });
    });
    act(() => {
      root.render(
        <ChatHub
          chats={[]}
          inputValue=""
          setInputValue={jest.fn()}
          onSend={onSendWithAttachment}
          sending={false}
        />
      );
    });

    const input = container.querySelector('[data-testid="chat-attach-input"]');
    const file = new File(["Career notes"], "notes.txt", { type: "text/plain" });
    await act(async () => {
      Object.defineProperty(input, "files", { configurable: true, value: [file] });
      input.dispatchEvent(new Event("change", { bubbles: true }));
      await Promise.resolve();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(container.querySelector('[data-testid="chat-attachment-chip"]').textContent).toBe("notes.txt");
    act(() => container.querySelector('[data-testid="chat-send-btn"]').click());
    expect(onSendWithAttachment).toHaveBeenCalledTimes(1);
  });

  it("repairs mojibake in chat content before rendering", () => {
    act(() => {
      root.render(
        <ChatHub
          chats={[
            { id: "eve-1", sender: "eve", content: "Iâ€™ll review thisâ€¦" },
            { id: "user-1", sender: "user", content: "Thanksâ€”that helps." },
          ]}
          inputValue=""
          setInputValue={jest.fn()}
          onSend={onSend}
          sending={false}
        />
      );
    });

    expect(container.textContent).toContain("I'll review this…");
    expect(container.textContent).toContain("Thanks—that helps.");
    expect(container.textContent).not.toContain("â");
  });
});
