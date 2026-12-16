import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

const root = resolve(process.cwd(), "src/pages");
const editor = readFileSync(resolve(root, "ResumeEditor.jsx"), "utf8");
const dashboard = readFileSync(resolve(root, "Dashboard.jsx"), "utf8");

describe("application-resume notification contract", () => {
  it("creates one shared notification identity only after a successful download", () => {
    const download = editor.slice(editor.indexOf("const download = async () =>"));
    const success = download.indexOf("const response = await axios.get");
    const notification = download.indexOf("const notification = {");
    const catchBlock = download.indexOf("} catch {");

    expect(notification).toBeGreaterThan(success);
    expect(notification).toBeLessThan(catchBlock);
    expect(download).toContain("notificationId:");
    expect(download).toContain("candidateId,");
    expect(download).toContain("timestamp: Date.now()");
    expect(download.match(/notificationId:/g)).toHaveLength(1);
  });

  it("uses the same payload across supported transports", () => {
    expect(editor).toContain('window.dispatchEvent(new CustomEvent("eve:application-resume-persisted"');
    expect(editor).toContain("window.opener?.postMessage(notification, window.location.origin)");
    expect(editor).toContain('channel.postMessage(notification)');
    expect(editor).toContain("JSON.stringify(notification)");
  });

  it("validates identity, candidate, freshness, and bounded deduplication", () => {
    expect(dashboard).toContain("processedNotificationIds = new Set()");
    expect(dashboard).toContain("payload.candidateId !== candidateId");
    expect(dashboard).toContain("typeof payload.notificationId !== \"string\"");
    expect(dashboard).toContain("Number.isFinite(payload.timestamp)");
    expect(dashboard).toContain("age < -30_000");
    expect(dashboard).toContain("age > MAX_NOTIFICATION_AGE_MS");
    expect(dashboard).toContain("processedNotificationIds.has(payload.notificationId)");
    expect(dashboard).toContain("processedNotificationIds.size > 32");
  });

  it("validates postMessage origin and cleans up every listener", () => {
    expect(dashboard).toContain('window.addEventListener("eve:application-resume-persisted", onSameDocumentNotification)');
    expect(dashboard).toContain('window.removeEventListener("eve:application-resume-persisted", onSameDocumentNotification)');
    expect(dashboard).toContain("event.origin !== window.location.origin");
    expect(dashboard).toContain('window.removeEventListener("message", onMessage)');
    expect(dashboard).toContain('window.removeEventListener("storage", onStorage)');
    expect(dashboard).toContain('window.removeEventListener("pageshow", refreshOnReturn)');
    expect(dashboard).toContain("channel?.close()");
  });
});
