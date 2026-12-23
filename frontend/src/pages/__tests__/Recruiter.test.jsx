import { describe, expect, it } from "vitest";
import { getPublicationStatus } from "../Recruiter";

describe("Recruiter publication status", () => {
  it("prefers job_status and formats active jobs", () => {
    expect(getPublicationStatus({ job_status: "active", status: "pending" })).toBe("Active");
  });

  it("falls back to status when job_status is missing", () => {
    expect(getPublicationStatus({ status: "active" })).toBe("Active");
  });

  it("does not represent missing or unknown status as pending", () => {
    expect(getPublicationStatus({})).toBe("Unknown");
    expect(getPublicationStatus({ job_status: "awaiting_review" })).toBe("Unknown");
  });
});
