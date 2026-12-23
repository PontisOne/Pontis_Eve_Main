import { readFileSync } from "node:fs";
import { resolve } from "node:path";

describe("recruiter link homepage routing contract", () => {
  const source = readFileSync(resolve(process.cwd(), "src/App.js"), "utf8");

  it("routes the homepage through GoogleAuth and does not render JobLink", () => {
    expect(source).toContain("function HomeRoute()");
    expect(source).toContain("return <GoogleAuth />;");
    expect(source).not.toContain("<JobLink />");
  });
});
