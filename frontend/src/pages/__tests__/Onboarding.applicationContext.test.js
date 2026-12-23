import fs from "node:fs";
import path from "node:path";

const source = fs.readFileSync(path.resolve(process.cwd(), "src/pages/Onboarding.jsx"), "utf8");

describe("onboarding application context persistence", () => {
  it("preserves recruiter and LinkedIn context in the persistence effect", () => {
    expect(source).toContain('applicationContext: current.applicationContext ?? null');
    expect(source).toContain('(source === "linkedin" || source === "recruiter_link")');
    expect(source).toContain('applicationContext: current.applicationContext || { source, job_id: jobId }');
  });

  it("serializes the preserved context into the resume multipart request", () => {
    expect(source).toContain('const applicationContext = loadOnboardingState().applicationContext;');
    expect(source).toContain('fd.append("application_context", JSON.stringify(applicationContext));');
  });
});
