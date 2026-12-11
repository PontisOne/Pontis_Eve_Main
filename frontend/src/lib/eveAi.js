/**
 * Helpers for the prompt-first Eve profile AI (analyst + writer).
 *
 * The backend exposes `eve_ai` on the candidate profile payload: the run
 * status, the soft jobs gate (`roles_open`) and the context Vapi needs.
 */

/** Jobs open once Eve knows the target direction and location/authorisation. */
const JOBS_VISIBILITY_DEBUG =
  import.meta.env.DEV || import.meta.env.VITE_DEBUG_JOBS_VISIBILITY === "true";

export function profileRolesOpen(profile) {
  if (!profile) {
    if (JOBS_VISIBILITY_DEBUG) console.debug("[jobs-visibility] profileRolesOpen", { result: false });
    return false;
  }
  let result;
  const detail = profile.profile_strength_detail;
  if (typeof profile.eve_ai?.roles_open === "boolean") result = profile.eve_ai.roles_open;
  else if (detail && typeof detail.roles_open === "boolean") result = detail.roles_open;
  else result = Number(profile.strengthPercent ?? profile.profile_strength_percent) >= 90;
  if (JOBS_VISIBILITY_DEBUG) {
    console.debug("[jobs-visibility] profileRolesOpen", {
      profile_strength_percent: profile.profile_strength_percent ?? profile.strengthPercent ?? null,
      eve_ai_roles_open: typeof profile.eve_ai?.roles_open === "boolean" ? profile.eve_ai.roles_open : null,
      profile_strength_detail_roles_open: typeof detail?.roles_open === "boolean" ? detail.roles_open : null,
      result,
    });
  }
  return result;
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
