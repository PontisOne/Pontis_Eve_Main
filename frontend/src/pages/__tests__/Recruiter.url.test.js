import { readFileSync } from "node:fs";
import { resolve } from "node:path";

describe("recruiter Eve URL contract", () => {
  const source = readFileSync(resolve(process.cwd(), "src/pages/Recruiter.jsx"), "utf8");

  it("copies the backend's Eve URL and never builds one in the browser", () => {
    expect(source).toContain("writeText(job.eve_url)");
    expect(source).toContain("Copy job link");
    expect(source).not.toContain("Generate Link");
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
