import { act } from "react";
import { createRoot } from "react-dom/client";
import SkillGapPanel, { gapActionMessage, orderGaps } from "../SkillGapPanel";

const gap = (skill, classification, requirement_type = "required") => ({ skill, skillKey: skill.toLowerCase(), classification, requirement_type });

async function renderPanel(props) {
  global.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<SkillGapPanel {...props} />); });
  return { container, unmount: async () => { await act(async () => { root.unmount(); }); container.remove(); } };
}
const byTestId = (container, id) => container.querySelector(`[data-testid="${id}"]`);

describe("SkillGapPanel", () => {
  it("words each one-click answer for Eve", () => {
    expect(gapActionMessage("Docker", "have")).toBe("I have experience with Docker. Please add it to my resume.");
    expect(gapActionMessage("Docker", "lack")).toBe("I don't have experience with Docker yet.");
    expect(gapActionMessage("Docker", "strengthen")).toMatch(/show my Docker experience/);
  });

  it("puts required gaps first, then the ones furthest from the resume", () => {
    const ordered = orderGaps([
      gap("Go", "underrepresented"),
      gap("Rust", "missing", "preferred"),
      gap("Kafka", "partially_matched"),
      gap("Docker", "missing"),
      { skill: "Helm", classification: "missing" },
    ]);
    expect(ordered.map((item) => item.skill)).toEqual(["Docker", "Helm", "Kafka", "Go", "Rust"]);
  });

  it("highlights the next gap to answer, shows progress and hides empty groups", async () => {
    const onAction = vi.fn();
    const view = await renderPanel({
      skillGaps: [gap("Go", "underrepresented"), gap("Docker", "missing"), gap("Kafka", "missing", "preferred"), gap("Python", "matched")],
      onAction,
      progress: { addressed: 1, total: 4 },
    });
    expect(byTestId(view.container, "skill-gap-next").textContent).toContain("Docker");
    expect(byTestId(view.container, "skill-gap-progress").textContent).toBe("1 of 4 addressed");
    expect(view.container.textContent).not.toContain("Partially matched");
    expect(byTestId(view.container, "skill-gap-matched").open).toBe(false);
    expect(byTestId(view.container, "skill-gap-matched").textContent).toContain("Matched (1)");

    await act(async () => { byTestId(byTestId(view.container, "skill-gap-next"), "skill-gap-have").click(); });
    expect(onAction).toHaveBeenCalledWith(expect.objectContaining({ skill: "Docker" }), "have");
    await view.unmount();
  });

  it("moves on once a gap is answered and says when every gap is answered", async () => {
    const skillGaps = [gap("Docker", "missing"), gap("Kafka", "missing")];
    const first = await renderPanel({ skillGaps, requests: { docker: "have" }, onAction: vi.fn() });
    expect(byTestId(first.container, "skill-gap-next").textContent).toContain("Kafka");
    expect(byTestId(first.container, "skill-gap-status").textContent).toBe("Sent to Eve. Continue in the chat below.");
    await first.unmount();

    const done = await renderPanel({ skillGaps, requests: { docker: "have" }, confirmations: { kafka: { status: "denied" } }, onAction: vi.fn() });
    expect(byTestId(done.container, "skill-gap-next")).toBeNull();
    expect(byTestId(done.container, "skill-gap-all-answered")).not.toBeNull();
    await done.unmount();
  });

  it("says when the resume already covers the job", async () => {
    const view = await renderPanel({ skillGaps: [gap("Python", "matched")] });
    expect(byTestId(view.container, "skill-gap-none")).not.toBeNull();
    expect(byTestId(view.container, "skill-gap-progress")).toBeNull();
    await view.unmount();
  });
});

describe("SkillGapPanel added gaps", () => {
  it("shows a gap that was already added as done, with no buttons, and skips it as next step", async () => {
    const view = await renderPanel({
      skillGaps: [gap("Docker", "missing"), gap("Kafka", "missing")],
      added: new Set(["docker"]),
      onAction: vi.fn(),
    });
    const items = Array.from(view.container.querySelectorAll('[data-testid="skill-gap-item"]'));
    const docker = items.find((item) => item.textContent.includes("Docker"));
    expect(docker.querySelector('[data-testid="skill-gap-added"]').textContent).toBe("Added to your resume.");
    expect(docker.querySelector("button")).toBeNull();
    expect(byTestId(view.container, "skill-gap-next").textContent).toContain("Kafka");
    await view.unmount();
  });
});

describe("SkillGapPanel experience line", () => {
  it("offers the line for an added skill until it is asked for", async () => {
    const onAction = vi.fn();
    const first = await renderPanel({ skillGaps: [gap("Docker", "matched")], added: new Set(["docker"]), needsLine: new Set(["docker"]), onAction });
    expect(gapActionMessage("Docker", "experience")).toBe("Add a short line about Docker to the role where I used it.");
    await act(async () => { byTestId(first.container, "skill-gap-experience").click(); });
    expect(onAction).toHaveBeenCalledWith(expect.objectContaining({ skill: "Docker" }), "experience");
    await first.unmount();

    const asked = await renderPanel({ skillGaps: [gap("Docker", "matched")], added: new Set(["docker"]), needsLine: new Set(["docker"]), requests: { docker: "experience" }, onAction });
    expect(byTestId(asked.container, "skill-gap-experience")).toBeNull();
    expect(byTestId(asked.container, "skill-gap-status").textContent).toBe("Sent to Eve. Continue in the chat below.");
    await asked.unmount();
  });
});
