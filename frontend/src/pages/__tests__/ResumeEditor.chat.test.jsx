import { act } from "react";
import { createRoot } from "react-dom/client";
import axios from "axios";
import ResumeEditor from "../ResumeEditor";

vi.mock("react-router-dom", () => {
  const stableSearchParams = new URLSearchParams("candidate_id=candidate-1&recommendation_id=rec-1&fix_credit_claim_id=claim-initial");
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
const rewrite = {
  change_id: "11111111-1111-4111-8111-111111111111",
  section: "summary",
  action: "replace_text",
  original_text: "Backend engineer building Python services.",
  content: "Backend engineer building Python platform services.",
  candidate_evidence: "Backend engineer building Python services.",
  requires_approval: true,
};

let chatPayload;
const routeGets = () => axios.get.mockImplementation(async (url) => {
  if (url.endsWith("/resume-chat")) return { data: chatPayload };
  return { data: { resume, match_score: 50, missing_skills: [] } };
});

async function renderEditor() {
  global.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<ResumeEditor />); });
  await act(async () => { await Promise.resolve(); });
  return { container, unmount: async () => { await act(async () => { root.unmount(); }); container.remove(); } };
}

const byTestId = (container, id) => container.querySelector(`[data-testid="${id}"]`);
const button = (container, label) => Array.from(container.querySelectorAll("button")).find((item) => item.textContent === label);

async function type(container, text) {
  const input = container.querySelector('input[aria-label="Message Eve"]');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
  await act(async () => {
    setter.call(input, text);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => { container.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
}

describe("ResumeEditor Fix My Resume chat", () => {
  beforeEach(() => {
    window.localStorage.clear();
    chatPayload = { messages: [{ id: "m1", role: "assistant", content: "Hi Asha! Your match is 50%.\n- Kubernetes is missing." }], pending_suggestion: null };
    routeGets();
  });

  it("loads this job's conversation from the server, not local storage", async () => {
    window.localStorage.setItem("eve:resume-chat:candidate-1:rec-1", JSON.stringify([{ role: "user", content: "stale local message" }]));
    const { container, unmount } = await renderEditor();

    const history = byTestId(container, "eve-chat-history").textContent;
    expect(history).toContain("Hi Asha! Your match is 50%.");
    expect(history).not.toContain("stale local message");
    expect(axios.get).toHaveBeenCalledWith(expect.stringMatching(/\/candidate\/candidate-1\/jobs\/rec-1\/resume-chat$/), { __eveSilentError: true });
    await unmount();
  });

  it("sends only the new message and applies an approved rewrite to the draft", async () => {
    axios.post.mockResolvedValueOnce({ data: {
      message: "I can tighten your summary for this job.",
      document_changes: [rewrite],
      resume_changes: { bio: rewrite.content },
      approval_required: true,
    } });
    const { container, unmount } = await renderEditor();

    await type(container, "Improve my summary");
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toMatch(/\/jobs\/rec-1\/resume-chat$/);
    expect(body.message).toBe("Improve my summary");
    expect(body).not.toHaveProperty("messages");
    expect(byTestId(container, "eve-suggestion-before").textContent).toBe(rewrite.original_text);

    await act(async () => { button(container, "Apply to Resume").click(); });
    expect(byTestId(container, "resume-summary").textContent).toBe(rewrite.content);
    expect(byTestId(container, "eve-suggestion")).toBeNull();
    await unmount();
  });

  it("restores an open suggestion from the server unless it was rejected here", async () => {
    chatPayload = { ...chatPayload, pending_suggestion: { document_changes: [rewrite], resume_changes: { bio: rewrite.content } } };
    const first = await renderEditor();
    expect(byTestId(first.container, "eve-suggestion-change").textContent).toContain(rewrite.content);
    await act(async () => { button(first.container, "Reject").click(); });
    await first.unmount();

    const second = await renderEditor();
    expect(byTestId(second.container, "eve-suggestion")).toBeNull();
    await second.unmount();
  });

  it("starts the conversation over", async () => {
    axios.delete.mockResolvedValueOnce({ data: { cleared: true } });
    const { container, unmount } = await renderEditor();
    chatPayload = { messages: [{ id: "m2", role: "assistant", content: "Fresh start for this job." }], pending_suggestion: null };

    await act(async () => { byTestId(container, "eve-chat-reset").click(); });
    await act(async () => { await Promise.resolve(); });

    expect(axios.delete).toHaveBeenCalledWith(expect.stringMatching(/\/jobs\/rec-1\/resume-chat$/));
    expect(byTestId(container, "eve-chat-history").textContent).toContain("Fresh start for this job.");
    await unmount();
  });

  it("keeps the editor usable when the conversation cannot load", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) throw { response: { data: { detail: "Session unavailable" } } };
      return { data: { resume, match_score: 50, missing_skills: [] } };
    });
    const { container, unmount } = await renderEditor();

    expect(container.textContent).toContain("Session unavailable");
    expect(container.querySelector('input[aria-label="Message Eve"]')).not.toBeNull();
    await unmount();
  });

  it("explains when the edited resume no longer qualifies for the job", async () => {
    axios.post
      .mockResolvedValueOnce({ data: { match_score: 50, score_delta: 0, eligibility_warning: "The experience on this resume is outside the range this job asks for.", profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();

    await act(async () => { button(container, "Save Changes").click(); });

    expect(byTestId(container, "resume-eligibility-warning").textContent).toContain("outside the range");
    expect(container.textContent).not.toContain("The score did not change");
    await unmount();
  });

  it("opens the text editor when the uploaded file is missing on the server", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: { resume, match_score: 50, missing_skills: [], original_resume_mime_type: "application/pdf" } };
    });
    axios.post.mockImplementation(async (url) => {
      if (url.endsWith("/resume/draft")) throw { response: { status: 404, data: { detail: "Your uploaded resume file was not found. Upload it again to edit it." } } };
      return { data: {} };
    });
    const { container, unmount } = await renderEditor();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 350)); });

    expect(byTestId(container, "resume-original-missing").textContent).toMatch(/Upload your resume again/);
    expect(byTestId(container, "resume-canvas")).toBeNull();
    expect(byTestId(container, "resume-text-editor").open).toBe(true);
    await unmount();
  });

  it("shows the candidate's own resume and saves a line edited on the page", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: { resume, match_score: 50, missing_skills: [], original_resume_mime_type: "application/pdf" } };
    });
    const page = { width: 600, height: 800, image: "data:image/png;base64,AAAA", lines: [{ bbox: [50, 100, 300, 112], text: "Backend engineer building Python services." }], highlights: [] };
    const saves = [];
    axios.post.mockImplementation(async (url, body) => {
      if (url.endsWith("/resume/draft")) return { data: { pages: [page], fallback_change_ids: [] } };
      if (url.endsWith("/resume-fix-credit-claim")) return { data: { claim_id: "claim-next" } };
      saves.push(body);
      return { data: { match_score: 55, fallback_change_ids: ["x"], profile: { candidate_id: "candidate-1" } } };
    });
    const { container, unmount } = await renderEditor();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 350)); });

    expect(byTestId(container, "resume-canvas")).not.toBeNull();
    expect(byTestId(container, "resume-text-editor").open).toBe(false);
    await act(async () => { byTestId(container, "resume-canvas-line").click(); });
    const area = container.querySelector('textarea[aria-label="Edit this line"]');
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
    await act(async () => {
      setter.call(area, "Backend engineer building Python platform services.");
      area.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { button(container, "Update line").click(); });
    await act(async () => { button(container, "Save Changes").click(); });

    const [edit] = saves[0].profile_updates.document_changes;
    expect(edit).toMatchObject({
      section: "document",
      action: "replace_text",
      original_text: "Backend engineer building Python services.",
      content: "Backend engineer building Python platform services.",
      requires_approval: true,
    });
    expect(byTestId(container, "resume-fallback-notice").textContent).toMatch(/1 change could not fit/);
    await unmount();
  });
});
