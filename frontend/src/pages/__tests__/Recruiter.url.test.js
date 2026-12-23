import { readFileSync } from "node:fs";
import { resolve } from "node:path";

describe("recruiter Eve URL contract", () => {
  const source = readFileSync(resolve(process.cwd(), "src/pages/Recruiter.jsx"), "utf8");

  it("uses persisted backend URLs as authoritative and repairs missing URLs", () => {
    expect(source).toContain("job.job_url");
    expect(source).toContain("This job has no persisted Eve URL. Repair it first.");
    expect(source).toContain('method: "PATCH"');
    expect(source).toContain("/recruiter/jobs/${job.id}");
    expect(source).toContain("Copy Link");
    expect(source).not.toContain("window.location.origin");
  });

  it("captures the native form before awaiting creation and resets only after success", () => {
    expect(source).toContain("const formElement = event.currentTarget");
    expect(source).toContain("const form = new FormData(formElement)");
    expect(source).toContain("formElement.reset()");
    expect(source).not.toContain("event.currentTarget.reset()");
    expect(source).toContain("if (saving) return");
  });
});
