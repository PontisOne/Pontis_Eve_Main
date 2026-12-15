/**
 * useScreenWakeLock — keep the device screen on while `active` is true.
 *
 * Uses the Screen Wake Lock API. The browser releases the lock whenever the
 * page is hidden (tab switch, app switch), so it is requested again when the
 * page becomes visible while still active. Unsupported browsers and refused
 * requests are ignored: the screen then follows the device's normal timeout.
 */
import React from "react";

export default function useScreenWakeLock(active) {
  const sentinelRef = React.useRef(null);

  React.useEffect(() => {
    if (!active) return undefined;
    if (typeof navigator === "undefined" || !navigator.wakeLock?.request) return undefined;

    let cancelled = false;

    const release = () => {
      const sentinel = sentinelRef.current;
      sentinelRef.current = null;
      if (sentinel && !sentinel.released) {
        sentinel.release().catch(() => {});
      }
    };

    const acquire = async () => {
      if (cancelled || document.visibilityState !== "visible") return;
      if (sentinelRef.current && !sentinelRef.current.released) return;
      try {
        const sentinel = await navigator.wakeLock.request("screen");
        if (cancelled) {
          sentinel.release().catch(() => {});
          return;
        }
        sentinelRef.current = sentinel;
      } catch (_) {
        // Refused (battery saver, permissions policy, page not visible).
      }
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") acquire();
    };

    acquire();
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      cancelled = true;
      document.removeEventListener("visibilitychange", onVisibilityChange);
      release();
    };
  }, [active]);
}
