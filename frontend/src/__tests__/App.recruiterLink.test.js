import { readFileSync } from "node:fs";
import { resolve } from "node:path";

describe("recruiter link homepage routing contract", () => {
  const source = readFileSync(resolve(process.cwd(), "src/App.js"), "utf8");

  it("routes the homepage through GoogleAuth and does not render JobLink", () => {
    expect(source).toContain("function HomeRoute()");
    expect(source).toContain("return <GoogleAuth />;");
    expect(source).not.toContain("<JobLink />");
  });

  it("keeps DashboardRoute's onboarding-state dependency imported", async () => {
    expect(source).toContain('import { loadOnboardingState } from "./lib/onboardingStorage";');
    const storage = await import("../lib/onboardingStorage");
    expect(typeof storage.loadOnboardingState).toBe("function");
    expect(source).toContain("function DashboardRoute()");
    expect(source).toContain("const state = loadOnboardingState();");
  });
});
