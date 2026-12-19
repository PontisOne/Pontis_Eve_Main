import { act } from "react";
import { createRoot } from "react-dom/client";
import axios from "axios";
import ResumeEditor, { AUTO_SAVE_DELAY_MS } from "../ResumeEditor";

vi.mock("react-router-dom", () => {
  const stableSearchParams = new URLSearchParams("candidate_id=candidate-1&recommendation_id=rec-1&fix_credit_claim_id=claim-initial");
  return { useSearchParams: () => [stableSearchParams] };
}, { virtual: true });

const resume = { name: "Asha", headline: "Engineer", bio: "Backend engineer.", skills: ["Python", "Docker"], work_experience: [], education: [], certifications: [], projects: [] };
const page = { width: 600, height: 800, image: "data:image/png;base64,AAAA", lines: [], highlights: [] };
const node = (fields) => ({ can_remove: true, can_move_up: false, can_move_down: false, move_note: null, children: [], ...fields });
const outline = [
  node({ key: "section:5", kind: "section", section: "skills", label: "SKILLS", text: "SKILLS\nPython, Docker", children: [
    node({ key: "skill:6:1", kind: "skill", section: "skills", label: "Docker", text: "Python, Docker" }),
  ] }),
  node({ key: "section:7", kind: "section", section: "work_experience", label: "EXPERIENCE", text: "EXPERIENCE", children: [
    node({ key: "entry:8", kind: "entry", section: "work_experience", label: "Engineer, Acme Pay", text: "Engineer, Acme Pay\nBuilt APIs", can_move_down: true, children: [
      node({ key: "bullet:10", kind: "bullet", section: "work_experience", label: "Built APIs", text: "Built APIs", move_note: "This part of your resume can't be moved without breaking its layout." }),
    ] }),
    node({ key: "entry:12", kind: "entry", section: "work_experience", label: "Intern, Globex", text: "Intern, Globex", can_move_up: true }),
  ] }),
];

const header = [
  { key: "name", kind: "name", section: "document", label: "Name", text: "Asha Rao", risky: true, sure: true },
  { key: "email:3:0", kind: "email", section: "document", label: "Email", text: "asha@mail.com", risky: true, sure: true },
];

let saves;
let outlineBodies;
function routeRequests() {
  axios.get.mockImplementation(async (url) => {
    if (url.endsWith("/resume-chat")) return { data: { messages: [], pending_suggestion: null } };
    return { data: { resume, match_score: 50, original_resume_available: true, skill_gaps: [] } };
  });
  axios.post.mockImplementation(async (url, body) => {
    if (url.endsWith("/resume/draft")) return { data: { pages: [page], unplaced_change_ids: [] } };
    if (url.endsWith("/resume/outline")) { outlineBodies.push(body); return { data: { supported: true, sections: outline, header } }; }
    if (url.endsWith("/resume-fix-credit-claim")) return { data: { claim_id: `claim-${saves.length}` } };
    saves.push(body.profile_updates);
    return { data: { match_score: 50, profile: { candidate_id: "candidate-1" }, recommendation_resume: { applied_document_change_ids: [], applied_document_changes: [] } } };
  });
}

async function renderEditor() {
  global.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<ResumeEditor />); });
  await act(async () => { await Promise.resolve(); });
  await act(async () => { await Promise.resolve(); });
  return { container, unmount: async () => { await act(async () => { root.unmount(); }); container.remove(); } };
}
async function waitForAutoSave() {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, AUTO_SAVE_DELAY_MS + 30)); });
  await act(async () => { await Promise.resolve(); });
}
const byLabel = (container, label) => container.querySelector(`[aria-label="${label}"]`);

afterEach(() => { axios.get.mockReset(); axios.post.mockReset(); });

describe("ResumeEditor section view", () => {
  beforeEach(() => { saves = []; outlineBodies = []; routeRequests(); });

  it("lists the resume's sections with remove and move where the layout allows", async () => {
    const { container, unmount } = await renderEditor();
    const items = container.querySelectorAll('[data-testid="resume-section-item"]');
    expect(Array.from(items).map((item) => item.dataset.kind)).toEqual(["section", "skill", "section", "entry", "bullet", "entry"]);
    expect(byLabel(container, "Move entry down: Engineer, Acme Pay").disabled).toBe(false);
    expect(byLabel(container, "Move entry up: Engineer, Acme Pay").disabled).toBe(true);
    // A line that would break the layout says why it cannot move.
    expect(byLabel(container, "Move line up: Built APIs").disabled).toBe(true);
    expect(container.querySelector('[data-testid="resume-sections"]').textContent).toContain("can't be moved without breaking its layout");
    // A skill is removed, never moved.
    expect(byLabel(container, "Move skill up: Docker")).toBeNull();
    await unmount();
  });

  it("removes a bullet, moves an entry and removes a skill straight into the resume", async () => {
    const { container, unmount } = await renderEditor();

    await act(async () => { byLabel(container, "Remove line: Built APIs").click(); });
    await act(async () => { byLabel(container, "Move entry down: Engineer, Acme Pay").click(); });
    await act(async () => { byLabel(container, "Remove skill: Docker").click(); });
    expect(container.querySelector('[data-testid="resume-undo-toast"]').textContent).toContain('Removed "Docker"');
    await waitForAutoSave();

    const sent = saves.at(-1).document_changes;
    expect(sent.map((change) => [change.action, change.item_key ?? change.original_text, change.direction ?? null])).toEqual([
      ["remove_item", "bullet:10", null],
      ["move_item", "entry:8", "down"],
      ["remove_text", "skill:6:1", null],
    ]);
    // A skill is removed by its own words on its own line, never a word of
    // another skill ("SQL" in "PostgreSQL").
    expect(sent[2].original_text).toBe("Docker");
    expect(sent.every((change) => change.direct && change.requires_approval && change.candidate_evidence)).toBe(true);
    // The outline is read again with the unsaved changes applied.
    expect(outlineBodies.at(-1).document_changes.length).toBeGreaterThan(0);
    await unmount();
  });

  it("edits personal info in place and asks before removing the name", async () => {
    const { container, unmount } = await renderEditor();
    const fields = container.querySelectorAll('[data-testid="resume-personal-field"]');
    expect(Array.from(fields).map((item) => item.dataset.kind)).toEqual(["name", "email"]);

    await act(async () => { byLabel(container, "Edit email: asha@mail.com").click(); });
    const input = byLabel(container, "Edit email");
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
    await act(async () => { setter.call(input, "asha.rao@mail.com"); input.dispatchEvent(new Event("input", { bubbles: true })); });
    await act(async () => { byLabel(container, "Save email").click(); });

    await act(async () => { byLabel(container, "Remove name: Asha Rao").click(); });
    expect(container.querySelector('[data-testid="resume-section-confirm"]').textContent).toContain("Remove your name?");
    await act(async () => { byLabel(container, "Yes, remove name: Asha Rao").click(); });
    await waitForAutoSave();

    const sent = saves.at(-1).document_changes;
    expect(sent.map((change) => [change.action, change.original_text, change.content])).toEqual([
      ["replace_text", "asha@mail.com", "asha.rao@mail.com"],
      ["remove_text", "Asha Rao", ""],
    ]);
    await unmount();
  });
});
