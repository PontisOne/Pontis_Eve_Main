/**
 * Helpers for the prompt-first Eve profile AI (analyst + writer).
 *
 * The backend exposes `eve_ai` on the candidate profile payload: the run
 * status, the soft jobs gate (`roles_open`) and the context Vapi needs.
 */

/** Jobs open once Eve knows the target direction and location/authorisation. */
export function profileRolesOpen(profile) {
  if (!profile) return false;
  if (typeof profile.eve_ai?.roles_open === "boolean") return profile.eve_ai.roles_open;
  const detail = profile.profile_strength_detail;
  if (detail && typeof detail.roles_open === "boolean") return detail.roles_open;
  return Number(profile.strengthPercent ?? profile.profile_strength_percent) >= 90;
}

/** True once the run for `seq` (or a newer one) has finished or failed. */
export function profileRefreshSettled(profile, seq) {
  const target = Number(seq);
  if (!Number.isFinite(target) || target <= 0) return true;
  const status = profile?.eve_ai?.status;
  if (!status) return true;
  return Number(status.completed_seq || 0) >= target || Number(status.failed_seq || 0) >= target;
}

export const PROFILE_REFRESH_POLL_MS = 3000;
export const PROFILE_REFRESH_TIMEOUT_MS = 60000;

/**
 * Poll `refresh` until the profile reflects run `seq`, or the timeout passes.
 * `isCancelled` lets the caller stop polling on unmount or a newer request.
 */
export async function waitForProfileRefresh({
  seq,
  refresh,
  isCancelled = () => false,
  pollMs = PROFILE_REFRESH_POLL_MS,
  timeoutMs = PROFILE_REFRESH_TIMEOUT_MS,
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
}) {
  const deadline = Date.now() + timeoutMs;
  let profile = await refresh();
  while (!isCancelled() && !profileRefreshSettled(profile, seq) && Date.now() < deadline) {
    await sleep(pollMs);
    if (isCancelled()) break;
    profile = await refresh();
  }
  return profile;
}
