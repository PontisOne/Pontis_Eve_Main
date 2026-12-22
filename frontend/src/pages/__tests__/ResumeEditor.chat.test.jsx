import { act } from "react";
import { createRoot } from "react-dom/client";
import axios from "axios";
import ResumeEditor, { AUTO_SAVE_DELAY_MS } from "../ResumeEditor";

// The section view has its own tests; here it would add its own request.
vi.mock("../../components/ResumeSections", () => ({ default: () => null }));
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

async function waitForAutoSave() {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, AUTO_SAVE_DELAY_MS + 30)); });
  await act(async () => { await Promise.resolve(); });
}
const matchSaves = () => axios.post.mock.calls.filter(([url]) => url.includes("/match-improvement"));

afterEach(() => { axios.get.mockReset(); axios.post.mockReset(); axios.delete.mockReset(); });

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

    axios.post
      .mockResolvedValueOnce({ data: { message: "Done, your summary now says platform services. What next?", document_changes: [] } })
      .mockResolvedValueOnce({ data: { match_score: 58, profile: { candidate_id: "candidate-1" }, recommendation_resume: { applied_document_change_ids: [rewrite.change_id], applied_document_changes: [rewrite], parsed_resume: { ...resume, bio: rewrite.content } } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    await act(async () => { button(container, "Apply to Resume").click(); });
    expect(byTestId(container, "eve-suggestion")).toBeNull();
    expect(byTestId(container, "resume-undo-toast").textContent).toContain("Rewrote your summary");
    // Approving is enough: the server applies, saves and scores the change.
    await waitForAutoSave();
    expect(matchSaves()).toHaveLength(1);
    expect(matchSaves()[0][1].profile_updates.document_changes).toEqual([rewrite]);
    expect(matchSaves()[0][1].profile_updates.bio).toBe(resume.bio);
    expect(byTestId(container, "resume-summary").textContent).toBe(rewrite.content);

    expect(byTestId(container, "match-score-delta").textContent).toBe("+8 points since you started");
    expect(byTestId(container, "match-score-impact").textContent).toContain("Rewrote your summary");
    // Eve answers the approval and moves on, in the chat.
    const approval = axios.post.mock.calls.find(([url, body]) => url.endsWith("/resume-chat") && body.approved_change_ids);
    expect(approval[1].approved_change_ids).toEqual([rewrite.change_id]);
    expect(approval[1].message).toMatch(/^Approved: /);
    expect(byTestId(container, "eve-chat-history").textContent).toContain("Done, your summary now says platform services.");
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
    chatPayload = { ...chatPayload, pending_suggestion: { document_changes: [rewrite], resume_changes: { bio: rewrite.content } } };
    axios.post
      .mockResolvedValueOnce({ data: { message: "Done, your summary now says platform services. What next?", document_changes: [] } })
      .mockResolvedValueOnce({ data: { match_score: 50, score_delta: 0, eligibility_warning: "The experience on this resume is outside the range this job asks for.", profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();

    await act(async () => { button(container, "Apply to Resume").click(); });
    await waitForAutoSave();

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
      if (url.endsWith("/resume/draft")) return { data: { pages: [page], unplaced_change_ids: [] } };
      if (url.endsWith("/resume-fix-credit-claim")) return { data: { claim_id: "claim-next" } };
      saves.push(body);
      return { data: { match_score: 55, unplaced_change_ids: [], profile: { candidate_id: "candidate-1" } } };
    });
    const { container, unmount } = await renderEditor();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 350)); });

    expect(byTestId(container, "resume-canvas")).not.toBeNull();
    expect(byTestId(container, "resume-text-editor").open).toBe(false);
    await act(async () => { byTestId(container, "resume-edit-toggle").click(); });
    await act(async () => { byTestId(container, "resume-canvas-line").click(); });
    const area = container.querySelector('textarea[aria-label="Edit this line"]');
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
    await act(async () => {
      setter.call(area, "Backend engineer building Python platform services.");
      area.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { button(container, "Update line").click(); });
    await waitForAutoSave();

    const [edit] = saves[0].profile_updates.document_changes;
    expect(edit).toMatchObject({
      section: "document",
      action: "replace_text",
      original_text: "Backend engineer building Python services.",
      content: "Backend engineer building Python platform services.",
      requires_approval: true,
    });
    expect(byTestId(container, "match-score-delta").textContent).toBe("+5 points since you started");
    expect(byTestId(container, "resume-text-readonly")).not.toBeNull();
    expect(byTestId(container, "resume-unplaced-notice")).toBeNull();
    await unmount();
  });

  it("applies the latest approved change when the candidate answers yes", async () => {
    chatPayload = { ...chatPayload, pending_suggestion: { document_changes: [rewrite], resume_changes: { bio: rewrite.content } } };
    axios.post
      .mockResolvedValueOnce({ data: { message: "Done, your summary is updated. Next up: Kubernetes. Have you used it?", document_changes: [] } })
      .mockResolvedValueOnce({ data: { match_score: 57, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();

    await type(container, "yes");
    await waitForAutoSave();

    expect(matchSaves()).toHaveLength(1);
    expect(matchSaves()[0][1].profile_updates.document_changes).toEqual([rewrite]);
    // The yes goes to Eve with what it approved; she moves on to the next gap.
    const [, body] = axios.post.mock.calls.find(([url]) => url.endsWith("/resume-chat"));
    expect(body.approved_change_ids).toEqual([rewrite.change_id]);
    expect(byTestId(container, "eve-chat-history").textContent).toContain("Next up: Kubernetes");
    await unmount();
  });

  it("applies an edit the candidate spelled out at once, with Undo and no approval card", async () => {
    const rename = { ...rewrite, change_id: "55555555-5555-4555-8555-555555555555", section: "header", original_text: "Asha", content: "Asha Rao", direct: true };
    axios.post
      .mockResolvedValueOnce({ data: { message: 'Done: changed "Asha" to "Asha Rao".', document_changes: [rename], direct_change_ids: [rename.change_id], undo_change_ids: [], approval_required: false } })
      .mockResolvedValueOnce({ data: { match_score: 50, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();

    await type(container, "change my name to Asha Rao");

    expect(byTestId(container, "eve-suggestion")).toBeNull();
    expect(byTestId(container, "resume-undo-toast").textContent).toContain('Changed "Asha" to "Asha Rao"');
    await waitForAutoSave();
    expect(matchSaves()).toHaveLength(1);
    expect(matchSaves()[0][1].profile_updates.document_changes).toEqual([rename]);
    await unmount();
  });

  it("takes saved changes back out when Eve is asked to undo them", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: { resume, match_score: 58, missing_skills: [], recommendation_resume: { exists: true, applied_document_change_ids: [rewrite.change_id], applied_document_changes: [rewrite] } } };
    });
    axios.post
      .mockResolvedValueOnce({ data: { message: "I've undone all changes for this job.", document_changes: [], direct_change_ids: [], undo_change_ids: [rewrite.change_id], approval_required: false } })
      .mockResolvedValueOnce({ data: { match_score: 50, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();

    await type(container, "undo all");
    await waitForAutoSave();

    expect(matchSaves()).toHaveLength(1);
    expect(matchSaves()[0][1].removed_change_ids).toEqual([rewrite.change_id]);
    expect(byTestId(container, "eve-chat-history").textContent).toContain("undone all changes");
    await unmount();
  });

  it("asks Eve about the part picked on the resume, as it reads there", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: { resume, match_score: 50, missing_skills: [], original_resume_mime_type: "application/pdf" } };
    });
    const bullet = { id: "bullet:9", kind: "bullet", name: "Line", section: "work_experience", text: "Cut API latency with Redis caching.", label: "Cut API latency with Redis caching.", depth: 2, bbox: [50, 100, 300, 112] };
    const page = { width: 600, height: 800, image: "data:image/png;base64,AAAA", lines: [], highlights: [], parts: [bullet] };
    const chats = [];
    axios.post.mockImplementation(async (url, body) => {
      if (url.endsWith("/resume/draft")) return { data: { pages: [page], unplaced_change_ids: [] } };
      if (url.endsWith("/resume-chat")) {
        chats.push(body);
        return { data: { message: 'That\'s a line in your work experience: "Cut API latency with Redis caching.". What would you like to do with it?', document_changes: [], direct_change_ids: [], undo_change_ids: [], undo_options: [] } };
      }
      return { data: {} };
    });
    const { container, unmount } = await renderEditor();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 350)); });

    await act(async () => { byTestId(container, "resume-edit-toggle").click(); });
    await act(async () => { byTestId(container, "resume-canvas-part").click(); });
    await act(async () => { byTestId(container, "resume-part-ask").click(); });
    expect(byTestId(container, "eve-chat-focus").textContent).toContain("Cut API latency with Redis caching.");
    // Enter with nothing typed still asks Eve about it.
    await act(async () => { container.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });

    expect(chats[0].focus).toEqual({ kind: "bullet", section: "work_experience", text: "Cut API latency with Redis caching.", ask_only: true });
    expect(byTestId(container, "eve-chat-history").textContent).toContain("a line in your work experience");
    expect(byTestId(container, "eve-chat-focus")).toBeNull();
    await unmount();
  });

  it("lets the candidate tick what to undo before anything comes off", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: { resume, match_score: 58, missing_skills: [], recommendation_resume: { exists: true, applied_document_change_ids: [rewrite.change_id], applied_document_changes: [rewrite] } } };
    });
    axios.post
      .mockResolvedValueOnce({ data: { message: "Which changes should I undo? Tick them below and press Undo selected.", document_changes: [], direct_change_ids: [], undo_change_ids: [], undo_options: [{ change_id: rewrite.change_id, label: "Changed the summary", checked: true }], approval_required: false } })
      .mockResolvedValueOnce({ data: { message: "Undone: that line is gone again.", document_changes: [], direct_change_ids: [], undo_change_ids: [rewrite.change_id], undo_options: [], approval_required: false } })
      .mockResolvedValueOnce({ data: { match_score: 50, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();

    await type(container, "undo that");

    const options = byTestId(container, "eve-undo-options");
    expect(options.textContent).toContain("Changed the summary");
    expect(byTestId(container, "eve-undo-option").checked).toBe(true);
    expect(matchSaves()).toHaveLength(0);
    await act(async () => { byTestId(container, "eve-undo-selected").click(); });
    const chatCalls = axios.post.mock.calls.filter(([url]) => url.endsWith("/resume-chat"));
    expect(chatCalls[1][1].undo_change_ids).toEqual([rewrite.change_id]);
    await waitForAutoSave();
    expect(matchSaves()[0][1].removed_change_ids).toEqual([rewrite.change_id]);
    expect(byTestId(container, "eve-undo-options")).toBeNull();
    await unmount();
  });

  it("reopens a saved job without resending stored change lists or undone suggestions", async () => {
    const stored = {
      docker: { status: "confirmed", evidence: ["Used it at Acme"] },
      rejected_change_ids: ["44444444-4444-4444-8444-444444444444"],
      removed_change_ids: [rewrite.change_id],
    };
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: { ...chatPayload, pending_suggestion: { document_changes: [rewrite] } } };
      return { data: { resume, match_score: 50, missing_skills: [], recommendation_resume: { exists: true, confirmation_state: stored } } };
    });
    axios.post
      .mockResolvedValueOnce({ data: { match_score: 52, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();
    // The candidate undid this change earlier: it is not an open suggestion.
    expect(byTestId(container, "eve-suggestion")).toBeNull();

    const summary = byTestId(container, "resume-summary");
    Object.defineProperty(summary, "innerText", { configurable: true, value: "Backend engineer shipping Python services." });
    await act(async () => { summary.dispatchEvent(new FocusEvent("focusout", { bubbles: true })); });
    await waitForAutoSave();
    expect(matchSaves()[0][1].confirmation_state).toEqual({ docker: stored.docker });
    await unmount();
  });

  it("tells the candidate when an approved change did not fit an existing section", async () => {
    const skill = { ...rewrite, change_id: "22222222-2222-4222-8222-222222222222", section: "skills", action: "add_skill", original_text: null, content: "Docker" };
    chatPayload = { ...chatPayload, pending_suggestion: { document_changes: [skill], resume_changes: { skills: ["Python", "Docker"] } } };
    axios.post
      .mockResolvedValueOnce({ data: { message: "Done, Docker is in.", document_changes: [] } })
      .mockResolvedValueOnce({ data: {
        match_score: 50,
        unplaced_change_ids: [skill.change_id],
        recommendation_resume: { applied_document_changes: [], applied_document_change_ids: [], parsed_resume: { ...resume, skills: ["Python"] } },
        profile: { candidate_id: "candidate-1" },
      } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();

    await act(async () => { button(container, "Apply to Resume").click(); });
    await waitForAutoSave();

    expect(byTestId(container, "resume-unplaced-notice").textContent).toMatch(/"Docker" doesn't fit into an existing section/);
    expect(byTestId(container, "resume-skills").textContent).toBe("Python");
    await unmount();
  });
});

describe("ResumeEditor quick edits", () => {
  beforeEach(() => {
    window.localStorage.clear();
    chatPayload = { messages: [], pending_suggestion: null };
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: { resume: { ...resume, skills: ["Python", "Go"], location: "Pune", email: "a@b.co", work_experience: [{ title: "Engineer", description: "Built APIs." }] }, match_score: 50, missing_skills: [] } };
    });
    axios.post.mockResolvedValue({ data: { match_score: 52, profile: { candidate_id: "candidate-1" } } });
  });

  async function blurWith(container, id, text) {
    const field = byTestId(container, id);
    Object.defineProperty(field, "innerText", { configurable: true, value: text });
    await act(async () => { field.dispatchEvent(new FocusEvent("focusout", { bubbles: true })); });
  }

  it("removes a skill when asked in the chat and saves it automatically", async () => {
    const { container, unmount } = await renderEditor();
    await type(container, "remove Go from skills");
    expect(byTestId(container, "eve-chat-history").textContent).toContain("I've removed Go");
    await waitForAutoSave();
    expect(matchSaves()[0][1].profile_updates.skills).toEqual(["Python"]);
    // Not one of the skills: Eve handles the request.
    axios.post.mockResolvedValueOnce({ data: { message: "Rust isn't on your resume. What should I remove?", document_changes: [] } });
    await type(container, "remove Rust");
    expect(axios.post.mock.calls.at(-1)[1].message).toBe("remove Rust");
    expect(byTestId(container, "eve-chat-history").textContent).toContain("Rust isn't on your resume.");
    await unmount();
  });

  it("rejects an open suggestion when the candidate answers no", async () => {
    chatPayload = { messages: [], pending_suggestion: { document_changes: [rewrite], resume_changes: { bio: rewrite.content } } };
    const { container, unmount } = await renderEditor();
    await type(container, "no");
    expect(byTestId(container, "eve-suggestion")).toBeNull();
    expect(byTestId(container, "eve-chat-history").textContent).toContain("I won't apply those changes");
    await waitForAutoSave();
    expect(matchSaves()).toHaveLength(0);
    await unmount();
  });

  it("saves edits made in the text editor and ignores unchanged ones", async () => {
    const { container, unmount } = await renderEditor();
    await blurWith(container, "resume-headline", "Engineer");
    await blurWith(container, "work_experience-0-title", "Engineer");
    await waitForAutoSave();
    expect(matchSaves()).toHaveLength(0);

    await blurWith(container, "resume-summary", "Backend engineer for payments.");
    await blurWith(container, "work_experience-0-detail", "Built REST APIs.");
    await blurWith(container, "resume-contact", "Mumbai | a@b.co");
    await waitForAutoSave();
    expect(matchSaves()).toHaveLength(1);
    const sent = matchSaves()[0][1].profile_updates;
    expect(sent.bio).toBe("Backend engineer for payments.");
    expect(sent.work_experience[0].description).toBe("Built REST APIs.");
    expect(sent.location).toBe("Mumbai");
    await unmount();
  });

  it("does not let Eve's chat input send an empty message", async () => {
    const { container, unmount } = await renderEditor();
    await type(container, "   ");
    expect(axios.post).not.toHaveBeenCalled();
    await unmount();
  });
});

describe("ResumeEditor gap suggestions", () => {
  const gaps = [
    { skill: "Docker", classification: "missing", explanation: "Required by the job." },
    { skill: "Kubernetes", classification: "partially_matched", explanation: "Mentioned once." },
    { skill: "SQL", classification: "underrepresented", explanation: "Only listed." },
    { skill: "Python", classification: "matched", explanation: "On your resume." },
  ];
  beforeEach(() => {
    window.localStorage.clear();
    chatPayload = { messages: [{ id: "m1", role: "assistant", content: "Hi Asha!" }], pending_suggestion: null };
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: { resume, match_score: 50, missing_skills: [], skill_gaps: gaps } };
    });
  });

  const gapItem = (container, skill) => Array.from(container.querySelectorAll('[data-testid="skill-gap-item"]')).find((item) => item.textContent.includes(skill));

  it("asks Eve to add a missing skill the candidate has, then shows her suggestion", async () => {
    const proposal = { ...rewrite, change_id: "33333333-3333-4333-8333-333333333333", section: "skills", action: "add_skill", original_text: null, content: "Docker" };
    axios.post.mockResolvedValueOnce({ data: { message: "Add Docker to your skills?", document_changes: [proposal], resume_changes: { skills: ["Python", "Docker"] } } });
    const { container, unmount } = await renderEditor();

    await act(async () => { gapItem(container, "Docker").querySelector('[data-testid="skill-gap-have"]').click(); });

    const [url, body] = axios.post.mock.calls[0];
    expect(url).toMatch(/\/resume-chat$/);
    expect(body.message).toBe("I have experience with Docker. Please add it to my resume.");
    expect(body.confirmation_state.docker).toMatchObject({ status: "confirmed" });
    expect(body.confirmation_state.docker.evidence.length).toBeGreaterThan(0);
    expect(gapItem(container, "Docker").textContent).toContain("Sent to Eve");
    expect(byTestId(container, "eve-suggestion-change").textContent).toContain("Docker");
    await unmount();
  });

  it("records a skill the candidate does not have and lets Eve respond", async () => {
    axios.post.mockResolvedValueOnce({ data: { message: "No problem. A small Docker project would help.", document_changes: [] } });
    const { container, unmount } = await renderEditor();

    await act(async () => { gapItem(container, "Docker").querySelector('[data-testid="skill-gap-lack"]').click(); });

    expect(axios.post.mock.calls[0][1].message).toBe("I don't have experience with Docker yet.");
    expect(axios.post.mock.calls[0][1].confirmation_state.docker).toEqual({ status: "denied", evidence: [] });
    expect(gapItem(container, "Docker").textContent).toContain("Eve won't add this skill");
    expect(byTestId(container, "eve-chat-history").textContent).toContain("A small Docker project");
    await unmount();
  });

  it("offers the right action for each kind of gap", async () => {
    axios.post.mockResolvedValueOnce({ data: { message: "Let's show SQL in your experience.", document_changes: [] } });
    const { container, unmount } = await renderEditor();

    expect(gapItem(container, "Python").querySelector("button")).toBeNull();
    expect(gapItem(container, "Kubernetes").querySelector('[data-testid="skill-gap-strengthen"]')).not.toBeNull();
    expect(gapItem(container, "SQL").querySelector('[data-testid="skill-gap-have"]')).toBeNull();
    await act(async () => { gapItem(container, "SQL").querySelector('[data-testid="skill-gap-strengthen"]').click(); });
    expect(axios.post.mock.calls[0][1].message).toBe("Help me show my SQL experience more clearly on my resume.");
    await unmount();
  });

  it("lets the candidate try again when Eve could not be reached", async () => {
    axios.post.mockRejectedValueOnce({ response: { data: { detail: "Eve is temporarily unavailable." } } });
    const { container, unmount } = await renderEditor();

    await act(async () => { gapItem(container, "Docker").querySelector('[data-testid="skill-gap-have"]').click(); });

    expect(container.textContent).toContain("Eve is temporarily unavailable.");
    expect(gapItem(container, "Docker").querySelector('[data-testid="skill-gap-have"]')).not.toBeNull();
    await unmount();
  });
});

describe("ResumeEditor: a skill or line is added only once", () => {
  const addedSkill = { change_id: "a", section: "skills", action: "add_skill", content: "Kubernetes", requires_approval: true };
  const addedLine = { change_id: "b", section: "work_experience", action: "add_detail", target_entry_identifier: "Acme", content: "Deployed services on Kubernetes.", requires_approval: true };
  beforeEach(() => {
    window.localStorage.clear();
    chatPayload = {
      messages: [{ id: "m1", role: "assistant", content: "Want these changes?" }],
      pending_suggestion: { document_changes: [
        { ...addedSkill, change_id: "c", content: "kubernetes" },
        { ...addedLine, change_id: "d", content: "Deployed services on  Kubernetes" },
        { ...addedLine, change_id: "e", content: "Built CI pipelines with GitHub Actions." },
        { ...addedLine, change_id: "f", content: "Built CI pipelines with GitHub Actions." },
      ] },
    };
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: {
        resume,
        match_score: 50,
        missing_skills: ["Kubernetes"],
        skill_gaps: [
          { skill: "Kubernetes", classification: "missing", requirement_type: "required" },
          { skill: "Docker", classification: "missing", requirement_type: "required" },
        ],
        recommendation_resume: { exists: true, applied_document_change_ids: ["a", "b"], applied_document_changes: [addedSkill, addedLine] },
      } };
    });
  });

  it("does not offer again what was already added, in the chat or on the gap list", async () => {
    const { container, unmount } = await renderEditor();

    const offered = Array.from(container.querySelectorAll('[data-testid="eve-suggestion-change"]')).map((item) => item.textContent);
    expect(offered).toHaveLength(1);
    expect(offered[0]).toContain("Built CI pipelines");
    const gapItem = (skill) => Array.from(container.querySelectorAll('[data-testid="skill-gap-item"]')).find((item) => item.textContent.includes(skill));
    expect(gapItem("Kubernetes").querySelector('[data-testid="skill-gap-added"]')).not.toBeNull();
    expect(gapItem("Kubernetes").querySelector("button")).toBeNull();
    expect(gapItem("Docker").querySelector('[data-testid="skill-gap-have"]')).not.toBeNull();
    await unmount();
  });

  it("does not apply an already-added change when the candidate says yes", async () => {
    chatPayload.pending_suggestion.document_changes = chatPayload.pending_suggestion.document_changes.slice(0, 2);
    const { container, unmount } = await renderEditor();

    expect(byTestId(container, "eve-suggestion")).toBeNull();
    axios.post.mockResolvedValueOnce({ data: { message: "Great, what next?", document_changes: [] } });
    await type(container, "yes");
    // Nothing was left to approve, so "yes" goes to Eve as a normal message.
    expect(axios.post.mock.calls[0][0]).toMatch(/\/resume-chat$/);
    await waitForAutoSave();
    expect(matchSaves()).toHaveLength(0);
    await unmount();
  });
});

describe("ResumeEditor: an added skill also gets a line in experience", () => {
  const withRole = { ...resume, work_experience: [{ title: "Backend Engineer", company: "Acme Pay", description: "Built REST APIs." }] };
  const docker = { change_id: "55555555-5555-4555-8555-555555555555", section: "skills", action: "add_skill", content: "Docker", candidate_evidence: "I use Docker", requires_approval: true };
  const line = { change_id: "66666666-6666-4666-8666-666666666666", section: "work_experience", action: "add_detail", target_entry_identifier: "Acme Pay", content: "Containerized payment services with Docker.", candidate_evidence: "I use Docker", requires_approval: true };
  const chatCalls = () => axios.post.mock.calls.filter(([url]) => url.endsWith("/resume-chat"));
  const offered = (container) => Array.from(container.querySelectorAll('[data-testid="eve-suggestion-change"]')).map((item) => item.textContent);

  beforeEach(() => {
    window.localStorage.clear();
    chatPayload = { messages: [{ id: "m1", role: "assistant", content: "Add Docker to your skills. Did you use Docker at Acme Pay?" }], pending_suggestion: { document_changes: [docker] } };
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: { resume: withRole, match_score: 50, missing_skills: ["Docker"], skill_gaps: [{ skill: "Docker", classification: "missing", requirement_type: "required" }] } };
    });
  });

  it("answering yes applies the skill and lets Eve ask for its line", async () => {
    axios.post.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: { message: "What did you use Docker for at Acme Pay?", document_changes: [] } };
      if (url.endsWith("/resume-fix-credit-claim")) return { data: { claim_id: "claim-next" } };
      return { data: { match_score: 55, profile: { candidate_id: "candidate-1" } } };
    });
    const { container, unmount } = await renderEditor();

    await type(container, "yes");
    // "yes" also answers Eve's question, so it reaches her.
    const [[, body]] = chatCalls();
    expect(body.message).toBe("yes");
    expect(body.resume.document_changes.map((change) => change.content)).toEqual(["Docker"]);
    expect(body.interaction_state.applied_change_ids).toContain(docker.change_id);
    const history = byTestId(container, "eve-chat-history").textContent;
    expect(history).toContain("What did you use Docker for at Acme Pay?");
    expect(history).not.toContain("I've applied those changes");
    expect(byTestId(container, "resume-undo-toast").textContent).toContain('Added "Docker" to your skills');
    await waitForAutoSave();
    expect(matchSaves()[0][1].profile_updates.document_changes.map((change) => change.content)).toEqual(["Docker"]);
    await unmount();
  });

  it("answering no tells Eve about that role and keeps the skill to approve", async () => {
    axios.post.mockResolvedValueOnce({ data: { message: "Okay, Docker stays in your skills only. Apply it above?", document_changes: [] } });
    const { container, unmount } = await renderEditor();

    await type(container, "no");
    expect(chatCalls()[0][1].message).toBe("no");
    expect(offered(container)).toEqual([expect.stringContaining("Docker")]);
    await waitForAutoSave();
    expect(matchSaves()).toHaveLength(0);
    await unmount();
  });

  it("keeps the skill open while Eve asks a follow-up, then offers both", async () => {
    axios.post
      .mockResolvedValueOnce({ data: { message: "What did you use Docker for there?", document_changes: [] } })
      .mockResolvedValueOnce({ data: { message: "Add this line to Acme Pay?", document_changes: [line] } });
    const { container, unmount } = await renderEditor();

    await type(container, "At Acme Pay");
    expect(offered(container)).toHaveLength(1);
    await type(container, "Containerized our payment services");
    expect(offered(container)).toEqual([expect.stringContaining("Containerized payment services"), expect.stringContaining("Docker")]);
    await unmount();
  });

  it("offers the experience line on the gap list once the skill is added", async () => {
    chatPayload = { messages: [{ id: "m1", role: "assistant", content: "Hi!" }], pending_suggestion: null };
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/resume-chat")) return { data: chatPayload };
      return { data: {
        resume: { ...withRole, skills: ["Python", "Docker"] },
        match_score: 55,
        skill_gaps: [{ skill: "Docker", classification: "matched", requirement_type: "required" }],
        recommendation_resume: { exists: true, applied_document_change_ids: [docker.change_id], applied_document_changes: [docker] },
      } };
    });
    axios.post.mockResolvedValueOnce({ data: { message: "Did you use Docker at Acme Pay?", document_changes: [] } });
    const { container, unmount } = await renderEditor();

    const gap = Array.from(container.querySelectorAll('[data-testid="skill-gap-item"]')).find((item) => item.textContent.includes("Docker"));
    expect(gap.querySelector('[data-testid="skill-gap-added"]').textContent).toBe("Added to your skills.");
    await act(async () => { gap.querySelector('[data-testid="skill-gap-experience"]').click(); });
    expect(chatCalls()[0][1].message).toBe("Add a short line about Docker to the role where I used it.");
    expect(byTestId(container, "eve-chat-history").textContent).toContain("Did you use Docker at Acme Pay?");
    await unmount();
  });
});
