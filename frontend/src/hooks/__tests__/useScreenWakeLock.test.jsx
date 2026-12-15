import { renderHook, act, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import useScreenWakeLock from "@/hooks/useScreenWakeLock";

function makeSentinel() {
  const sentinel = {
    released: false,
    release: vi.fn(() => {
      sentinel.released = true;
      return Promise.resolve();
    }),
  };
  return sentinel;
}

function setVisibility(state) {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
}

describe("useScreenWakeLock", () => {
  let sentinels;
  let request;

  beforeEach(() => {
    sentinels = [];
    request = vi.fn(async () => {
      const s = makeSentinel();
      sentinels.push(s);
      return s;
    });
    Object.defineProperty(navigator, "wakeLock", { configurable: true, value: { request } });
    setVisibility("visible");
  });

  afterEach(() => {
    delete navigator.wakeLock;
    delete document.visibilityState;
  });

  it("does nothing while inactive", () => {
    renderHook(() => useScreenWakeLock(false));
    expect(request).not.toHaveBeenCalled();
  });

  it("requests a screen lock when active and releases it when inactive", async () => {
    const { rerender } = renderHook(({ active }) => useScreenWakeLock(active), {
      initialProps: { active: true },
    });
    await waitFor(() => expect(request).toHaveBeenCalledWith("screen"));
    await waitFor(() => expect(sentinels).toHaveLength(1));

    rerender({ active: false });
    expect(sentinels[0].release).toHaveBeenCalled();
  });

  it("releases the lock on unmount", async () => {
    const { unmount } = renderHook(() => useScreenWakeLock(true));
    await waitFor(() => expect(sentinels).toHaveLength(1));
    unmount();
    expect(sentinels[0].release).toHaveBeenCalled();
  });

  it("re-acquires the lock when the page becomes visible again", async () => {
    renderHook(() => useScreenWakeLock(true));
    await waitFor(() => expect(sentinels).toHaveLength(1));

    // The browser releases the lock when the page is hidden.
    sentinels[0].released = true;
    setVisibility("hidden");
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    expect(request).toHaveBeenCalledTimes(1);

    setVisibility("visible");
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  });

  it("does not request again while the current lock is held", async () => {
    renderHook(() => useScreenWakeLock(true));
    await waitFor(() => expect(sentinels).toHaveLength(1));
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("does not request while the page is hidden", () => {
    setVisibility("hidden");
    renderHook(() => useScreenWakeLock(true));
    expect(request).not.toHaveBeenCalled();
  });

  it("releases a lock granted after the hook went inactive", async () => {
    let resolve;
    request.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
    const { unmount } = renderHook(() => useScreenWakeLock(true));
    unmount();
    const late = makeSentinel();
    await act(async () => resolve(late));
    expect(late.release).toHaveBeenCalled();
  });

  it("ignores a refused request", async () => {
    request.mockRejectedValueOnce(new Error("NotAllowedError"));
    const { unmount } = renderHook(() => useScreenWakeLock(true));
    await waitFor(() => expect(request).toHaveBeenCalled());
    expect(() => unmount()).not.toThrow();
  });

  it("is a no-op when the API is unsupported", () => {
    delete navigator.wakeLock;
    const { unmount } = renderHook(() => useScreenWakeLock(true));
    expect(() => unmount()).not.toThrow();
  });
});
