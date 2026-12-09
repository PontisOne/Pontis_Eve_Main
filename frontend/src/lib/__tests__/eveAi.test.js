import { describe, expect, it, vi } from "vitest";
import { profileRefreshSettled, profileRolesOpen, waitForProfileRefresh } from "../eveAi";

describe("profileRolesOpen", () => {
  it("uses the Eve analyst gate when present", () => {
    expect(profileRolesOpen({ eve_ai: { roles_open: true }, strengthPercent: 40 })).toBe(true);
    expect(profileRolesOpen({ eve_ai: { roles_open: false }, strengthPercent: 95 })).toBe(false);
  });

  it("falls back to the strength detail and then the legacy 90% rule", () => {
    expect(profileRolesOpen({ profile_strength_detail: { roles_open: true } })).toBe(true);
    expect(profileRolesOpen({ strengthPercent: 90 })).toBe(true);
    expect(profileRolesOpen({ profile_strength_percent: 70 })).toBe(false);
    expect(profileRolesOpen(null)).toBe(false);
  });
});

describe("profileRefreshSettled", () => {
  it("waits until the requested run completed or failed", () => {
    expect(
      profileRefreshSettled({ eve_ai: { status: { completed_seq: 2, failed_seq: 0 } } }, 3),
    ).toBe(false);
    expect(
      profileRefreshSettled({ eve_ai: { status: { completed_seq: 3, failed_seq: 0 } } }, 3),
    ).toBe(true);
    expect(
      profileRefreshSettled({ eve_ai: { status: { completed_seq: 1, failed_seq: 4 } } }, 3),
    ).toBe(true);
  });

  it("does not wait without a sequence or status", () => {
    expect(profileRefreshSettled({}, 0)).toBe(true);
    expect(profileRefreshSettled({}, 5)).toBe(true);
  });
});

describe("waitForProfileRefresh", () => {
  const status = (completed) => ({
    eve_ai: { status: { completed_seq: completed, failed_seq: 0 } },
  });

  it("polls until the run lands", async () => {
    const refresh = vi
      .fn()
      .mockResolvedValueOnce(status(1))
      .mockResolvedValueOnce(status(1))
      .mockResolvedValueOnce(status(2));
    const sleep = vi.fn().mockResolvedValue(undefined);
    const profile = await waitForProfileRefresh({ seq: 2, refresh, sleep });
    expect(profile).toEqual(status(2));
    expect(refresh).toHaveBeenCalledTimes(3);
    expect(sleep).toHaveBeenCalledTimes(2);
  });

  it("stops when cancelled or past the timeout", async () => {
    const refresh = vi.fn().mockResolvedValue(status(0));
    let cancelled = false;
    const sleep = vi.fn(async () => {
      cancelled = true;
    });
    await waitForProfileRefresh({ seq: 2, refresh, sleep, isCancelled: () => cancelled });
    expect(refresh).toHaveBeenCalledTimes(1);

    const late = vi.fn().mockResolvedValue(status(0));
    await waitForProfileRefresh({ seq: 2, refresh: late, sleep: vi.fn(), timeoutMs: -1 });
    expect(late).toHaveBeenCalledTimes(1);
  });
});
