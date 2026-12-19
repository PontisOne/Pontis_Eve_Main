import { act } from "react";
import { createRoot } from "react-dom/client";
import axios from "axios";
import ResumeEditor, { AUTO_SAVE_DELAY_MS, UNDO_WINDOW_MS, isYesNoQuestion } from "../ResumeEditor";

// The section view has its own tests; here it would add its own request.
vi.mock("../../components/ResumeSections", () => ({ default: () => null }));
vi.mock("react-router-dom", () => {
  const stableSearchParams = new URLSearchParams(
    `candidate_id=candidate-1&recommendation_id=rec-1&fix_credit_claim_id=claim-initial&selected_skills=${encodeURIComponent(JSON.stringify(["Docker", "Python"]))}`,
  );
  return { useSearchParams: () => [stableSearchParams] };
}, { virtual: true });

const resume = {
  name: "Asha",
  headline: "Engineer",
  bio: "Backend engineer building Python services.",
  skills: ["Python"],
  work_experience: [],
  education: [],
  certifications: [],
  projects: [],
};
const page = { width: 600, height: 800, image: "data:image/png;base64,AAAA", lines: [], highlights: [] };

let chatPayload;
let saves;
function routeRequests() {
  axios.get.mockImplementation(async (url) => {
    if (url.endsWith("/resume-chat")) return { data: chatPayload };
    return { data: { resume, match_score: 50, original_resume_available: true, skill_gaps: [{ skill: "Docker", classification: "missing" }] } };
  });
  axios.post.mockImplementation(async (url, body) => {
    if (url.endsWith("/resume/draft")) return { data: { pages: [page], unplaced_change_ids: [] } };
    if (url.endsWith("/resume-fix-credit-claim")) return { data: { claim_id: `claim-${saves.length}` } };
    if (url.endsWith("/resume-chat")) return { data: { message: "Tell me more about where you used it." } };
    saves.push({ ...body.profile_updates, removed_change_ids: body.removed_change_ids });
    const placed = body.profile_updates.document_changes;
    const removed = new Set(body.removed_change_ids);
    return { data: {
      match_score: removed.size ? 50 : 56,
      profile: { candidate_id: "candidate-1" },
      recommendation_resume: {
        applied_document_change_ids: placed.map((change) => change.change_id),
        applied_document_changes: placed,
        parsed_resume: { ...resume, skills: removed.size ? ["Python"] : ["Python", ...placed.map((change) => change.content)] },
      },
    } };
  });
}

async function renderEditor() {
  global.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<ResumeEditor />); });
  await act(async () => { await Promise.resolve(); });
  return { container, unmount: async () => { await act(async () => { root.unmount(); }); container.remove(); } };
}
async function waitForAutoSave() {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, AUTO_SAVE_DELAY_MS + 30)); });
  await act(async () => { await Promise.resolve(); });
}
async function type(container, text) {
  const input = container.querySelector('input[aria-label="Message Eve"]');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
  await act(async () => {
    setter.call(input, text);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => { container.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
}
const byTestId = (container, id) => container.querySelector(`[data-testid="${id}"]`);

describe("ResumeEditor on the candidate's own document", () => {
  beforeEach(() => {
    window.localStorage.clear();
    saves = [];
    chatPayload = { messages: [{ id: "m1", role: "assistant", content: "Hi Asha! Your match is 50%." }], pending_suggestion: null };
    routeRequests();
  });
  afterEach(() => { axios.get.mockReset(); axios.post.mockReset(); });

  it("adds the skills picked for this job to the Skills section and lets the candidate undo it", async () => {
    const { container, unmount } = await renderEditor();
    expect(byTestId(container, "resume-undo-toast").textContent).toContain('Added "Docker" to your skills');
    expect(byTestId(container, "resume-text-readonly")).not.toBeNull();
    expect(byTestId(container, "resume-summary").getAttribute("contenteditable")).toBeNull();

    await waitForAutoSave();
    expect(saves).toHaveLength(1);
    // Python is already on the resume, so only Docker becomes a change.
    expect(saves[0].document_changes).toEqual([expect.objectContaining({ section: "skills", action: "add_skill", content: "Docker" })]);
    expect(saves[0].removed_change_ids).toEqual([]);
    expect(byTestId(container, "resume-skills").textContent).toContain("Docker");
    const dockerId = saves[0].document_changes[0].change_id;

    await act(async () => { byTestId(container, "resume-undo").click(); });
    expect(byTestId(container, "resume-undo-toast")).toBeNull();
    await waitForAutoSave();
    expect(saves).toHaveLength(2);
    expect(saves[1].removed_change_ids).toEqual([dockerId]);
    expect(byTestId(container, "match-score-impact").textContent).toContain("Undid a change");
    expect(byTestId(container, "resume-skills").textContent).not.toContain("Docker");
    await unmount();
  });

  it("removes a skill Eve added when asked in the chat", async () => {
    const { container, unmount } = await renderEditor();
    await waitForAutoSave();
    const dockerId = saves[0].document_changes[0].change_id;

    await type(container, "remove Docker from skills");
    expect(byTestId(container, "eve-chat-history").textContent).toContain("I've removed Docker");
    await waitForAutoSave();
    expect(saves[1].removed_change_ids).toEqual([dockerId]);
    await unmount();
  });

  it("closes the undo message on its own after a while", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const { container, unmount } = await renderEditor();
      expect(byTestId(container, "resume-undo-toast")).not.toBeNull();
      await act(async () => { vi.advanceTimersByTime(UNDO_WINDOW_MS + 10); });
      expect(byTestId(container, "resume-undo-toast")).toBeNull();
      await unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says so instead of claiming success when nothing Eve suggested fits", async () => {
    const award = { change_id: "33333333-3333-4333-8333-333333333333", section: "awards", action: "add_entry", content: "Hackathon winner", candidate_evidence: "I won it", requires_approval: true };
    chatPayload = { ...chatPayload, pending_suggestion: { document_changes: [award] } };
    axios.post.mockImplementation(async (url, body) => {
      if (url.endsWith("/resume/draft")) return { data: { pages: [page], unplaced_change_ids: [award.change_id] } };
      if (url.endsWith("/resume-fix-credit-claim")) return { data: { claim_id: "claim-next" } };
      saves.push(body.profile_updates);
      return { data: { match_score: 50, profile: { candidate_id: "candidate-1" } } };
    });
    const { container, unmount } = await renderEditor();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 350)); });
    expect(byTestId(container, "eve-suggestion-misfit")).not.toBeNull();

    await type(container, "yes");
    const history = byTestId(container, "eve-chat-history").textContent;
    expect(history).toContain("don't fit into an existing section");
    expect(history).not.toContain("I've applied those changes");
    expect(byTestId(container, "eve-suggestion")).toBeNull();
    await waitForAutoSave();
    expect(saves.flatMap((item) => item.document_changes).map((item) => item.change_id)).not.toContain(award.change_id);
    await unmount();
  });

  it("saves again with a fresh claim when the old one was already used", async () => {
    routeRequests();
    const route = axios.post.getMockImplementation();
    const sentClaims = [];
    let refusedOnce = false;
    axios.post.mockImplementation(async (url, body, config) => {
      if (url.endsWith("/match-improvement")) {
        sentClaims.push(body.fix_credit_claim_id);
        if (!refusedOnce) {
          refusedOnce = true;
          expect(config?.__eveSilentError).toBe(true);
          throw Object.assign(new Error("used"), { response: { status: 403, data: { detail: { code: "resume_fix_claim_used" } } } });
        }
      }
      return route(url, body, config);
    });
    const { container, unmount } = await renderEditor();
    await waitForAutoSave();

    expect(sentClaims).toHaveLength(2);
    expect(sentClaims[1]).not.toBe(sentClaims[0]);
    expect(saves).toHaveLength(1);
    expect(byTestId(container, "resume-save-error")).toBeNull();
    await unmount();
  });

  it("shows no yes or no buttons for open questions", async () => {
    chatPayload = { messages: [{ id: "m1", role: "assistant", content: "Done, I changed \"VIRALBUG\" to \"VIRAL BUG\". What's next?" }], pending_suggestion: null };
    const { container, unmount } = await renderEditor();
    expect(byTestId(container, "eve-quick-replies")).toBeNull();
    await unmount();
  });

  it("tells yes-or-no questions from open ones", () => {
    expect(isYesNoQuestion("Did you use Kafka at Acme Pay?")).toBe(true);
    expect(isYesNoQuestion('Just checking before I do that: remove your name ("Asha Rao") from this resume? Recruiters use it to reach you. Say yes and I\'ll remove it.')).toBe(true);
    expect(isYesNoQuestion("Which role did you use Kafka in: Backend Engineer at Acme Pay or Intern at Globex?")).toBe(false);
    expect(isYesNoQuestion("What did you use it for there?")).toBe(false);
    expect(isYesNoQuestion("Anything else you'd like to adjust?")).toBe(false);
    expect(isYesNoQuestion('"Python" is in your skills and summary. Should I change it everywhere, or just in one place? Tell me which.')).toBe(false);
    expect(isYesNoQuestion("Done, I added Kafka.")).toBe(false);
  });

  it("offers one-tap answers when Eve asks a question", async () => {
    chatPayload = { messages: [{ id: "m1", role: "assistant", content: "Have you used Docker in production?" }], pending_suggestion: null };
    const { container, unmount } = await renderEditor();
    const replies = byTestId(container, "eve-quick-replies");
    expect(Array.from(replies.querySelectorAll("button")).map((item) => item.textContent)).toEqual(["Yes", "No", "Not sure"]);

    await act(async () => { Array.from(replies.querySelectorAll("button")).find((item) => item.textContent === "Not sure").click(); });
    const chatCall = axios.post.mock.calls.find(([url]) => url.endsWith("/resume-chat"));
    expect(chatCall[1].message).toBe("Not sure");
    expect(byTestId(container, "eve-quick-replies")).toBeNull();
    await unmount();
  });

  it("switches between the resume and Eve on small screens", async () => {
    const { container, unmount } = await renderEditor();
    const [resumeTab, eveTab] = byTestId(container, "resume-mobile-tabs").querySelectorAll("button");
    const aside = byTestId(container, "eve-chat-panel").closest("aside");
    expect(resumeTab.getAttribute("aria-selected")).toBe("true");
    expect(aside.className).toContain("hidden");

    await act(async () => { eveTab.click(); });
    expect(eveTab.getAttribute("aria-selected")).toBe("true");
    expect(aside.className).not.toMatch(/(^|\s)hidden(\s|$)/);
    expect(byTestId(container, "resume-document").className).toMatch(/(^|\s)hidden(\s|$)/);

    await act(async () => { resumeTab.click(); });
    expect(byTestId(container, "resume-document").className).not.toMatch(/(^|\s)hidden(\s|$)/);
    await unmount();
  });
});
