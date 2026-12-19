import { act } from "react";
import { createRoot } from "react-dom/client";
import axios from "axios";
import ResumeEditor, { AUTO_SAVE_DELAY_MS } from "../ResumeEditor";

vi.mock("react-router-dom", () => {
  const stableSearchParams = new URLSearchParams("candidate_id=candidate-1&recommendation_id=rec-1&fix_credit_claim_id=claim-initial");
  return { useSearchParams: () => [stableSearchParams] };
}, { virtual: true });

const resume = { name: "Candidate", headline: "Engineer", skills: ["Python", "FastAPI"], work_experience: [], education: [], certifications: [], projects: [] };

async function renderEditor() {
  global.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => { root.render(<ResumeEditor />); });
  await act(async () => { await Promise.resolve(); });
  return { container, unmount: async () => { await act(async () => { root.unmount(); }); } };
}

// The skills text editor saves automatically on blur when it changed.
async function editSkills(container, text) {
  const skills = container.querySelector('[data-testid="resume-skills"]');
  // jsdom does not implement HTMLElement.innerText, which the
  // contentEditable blur handler reads in browsers.
  Object.defineProperty(skills, "innerText", { configurable: true, value: text });
  await act(async () => { skills.dispatchEvent(new FocusEvent("focusout", { bubbles: true })); });
  return skills;
}

async function waitForAutoSave() {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, AUTO_SAVE_DELAY_MS + 30)); });
  await act(async () => { await Promise.resolve(); });
}

afterEach(() => { axios.get.mockReset(); axios.post.mockReset(); });

const byTestId = (container, id) => container.querySelector(`[data-testid="${id}"]`);
const matchCalls = () => axios.post.mock.calls.filter(([url]) => url.includes("match-improvement"));

describe("ResumeEditor auto-save", () => {
  it("rotates claims across three automatic saves without skipping the stored claim", async () => {
    const claimResponses = ["claim-B", "claim-C", "claim-D"].map((claim_id) => ({ data: { claim_id } }));
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    axios.post
      .mockImplementationOnce(async () => ({ data: { match_score: 60, profile: { candidate_id: "candidate-1" } } }))
      .mockImplementationOnce(async () => claimResponses[0])
      .mockImplementationOnce(async () => ({ data: { match_score: 70, profile: { candidate_id: "candidate-1" } } }))
      .mockImplementationOnce(async () => claimResponses[1])
      .mockImplementationOnce(async () => ({ data: { match_score: 80, profile: { candidate_id: "candidate-1" } } }))
      .mockImplementationOnce(async () => claimResponses[2]);
    const { container, unmount } = await renderEditor();
    for (const text of ["Python • Go", "Python • Go • Rust", "Python • Go • Rust • Java"]) {
      await editSkills(container, text);
      await waitForAutoSave();
    }
    expect(matchCalls().map(([, body]) => body.fix_credit_claim_id)).toEqual(["claim-initial", "claim-B", "claim-C"]);
    expect(axios.post.mock.calls.filter(([url]) => url.includes("resume-fix-credit-claim"))).toHaveLength(3);
    expect(byTestId(container, "resume-save-status").textContent).toBe("All changes saved");
    await unmount();
  });

  it("keeps the successful save when claim rotation fails and fetches a fresh claim next time", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    axios.post
      .mockResolvedValueOnce({ data: { match_score: 60, profile: { candidate_id: "candidate-1" } } })
      .mockRejectedValueOnce(new Error("rotation failed"))
      .mockResolvedValueOnce({ data: { claim_id: "claim-fresh" } })
      .mockResolvedValueOnce({ data: { match_score: 70, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();
    await editSkills(container, "Python • Go");
    await waitForAutoSave();
    expect(byTestId(container, "resume-save-status").textContent).toBe("All changes saved");
    expect(byTestId(container, "resume-claim-warning").textContent).toContain("changes were saved");
    await editSkills(container, "Python • Go • Rust");
    await waitForAutoSave();
    expect(matchCalls().map(([, body]) => body.fix_credit_claim_id)).toEqual(["claim-initial", "claim-fresh"]);
    await unmount();
  });

  it("queues an edit made while a save is running and saves it afterwards", async () => {
    let resolveMatch;
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    axios.post
      .mockImplementationOnce(() => new Promise((resolve) => { resolveMatch = resolve; }))
      .mockResolvedValueOnce({ data: { claim_id: "claim-B" } })
      .mockResolvedValueOnce({ data: { match_score: 65, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-C" } });
    const { container, unmount } = await renderEditor();
    await editSkills(container, "Python • Go");
    await waitForAutoSave();
    expect(byTestId(container, "match-score-updating")).not.toBeNull();
    await editSkills(container, "Python • Go • Rust");
    await waitForAutoSave();
    expect(matchCalls()).toHaveLength(1);
    await act(async () => { resolveMatch({ data: { match_score: 60, profile: { candidate_id: "candidate-1" } } }); });
    await waitForAutoSave();
    expect(matchCalls()).toHaveLength(2);
    expect(matchCalls()[1][1].profile_updates.skills).toEqual(["Python", "Go", "Rust"]);
    await unmount();
  });

  it("keeps edits made while a save is running instead of the server's older copy", async () => {
    let resolveMatch;
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    axios.post
      .mockImplementationOnce(() => new Promise((resolve) => { resolveMatch = resolve; }))
      .mockResolvedValueOnce({ data: { claim_id: "claim-B" } })
      .mockResolvedValueOnce({ data: { match_score: 65, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-C" } });
    const { container, unmount } = await renderEditor();
    await editSkills(container, "Python • Go");
    await waitForAutoSave();
    // While the first save runs, the candidate edits the skills and the headline.
    await editSkills(container, "Python • Go • Rust");
    const headline = byTestId(container, "resume-headline");
    Object.defineProperty(headline, "innerText", { configurable: true, value: "Platform Engineer" });
    await act(async () => { headline.dispatchEvent(new FocusEvent("focusout", { bubbles: true })); });
    await act(async () => {
      resolveMatch({ data: { match_score: 60, profile: { candidate_id: "candidate-1" }, recommendation_resume: { parsed_resume: { ...resume, skills: ["Python", "Go"], bio: "Server bio." } } } });
    });
    expect(byTestId(container, "resume-headline").textContent).toBe("Platform Engineer");
    expect(byTestId(container, "resume-summary").textContent).toBe("Server bio.");
    await waitForAutoSave();
    const queued = matchCalls()[1][1].profile_updates;
    expect(queued.skills).toEqual(["Python", "Go", "Rust"]);
    expect(queued.headline).toBe("Platform Engineer");
    await unmount();
  });

  it("counts a skill the candidate types in as their confirmation of it", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, skill_gaps: [{ skill: "Kafka", classification: "missing" }] } });
    axios.post
      .mockResolvedValueOnce({ data: { match_score: 60, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();
    await editSkills(container, "Python • FastAPI • Kafka");
    await waitForAutoSave();
    expect(matchCalls()[0][1].confirmed_skills).toEqual(["Kafka"]);
    await unmount();
  });

  it("does not save when a field is left unchanged", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    const { container, unmount } = await renderEditor();
    await editSkills(container, "Python • FastAPI");
    await waitForAutoSave();
    expect(matchCalls()).toHaveLength(0);
    expect(byTestId(container, "resume-save-status").textContent).toBe("Changes save automatically");
    await unmount();
  });

  it("offers a retry when an automatic save fails", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    axios.post
      .mockRejectedValueOnce({ response: { status: 503, data: { detail: "Match could not be recalculated yet." } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-retry" } })
      .mockResolvedValueOnce({ data: { match_score: 61, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();
    await editSkills(container, "Python • Go");
    await waitForAutoSave();
    expect(byTestId(container, "resume-save-status").textContent).toBe("Not saved");
    expect(byTestId(container, "resume-save-error").textContent).toContain("could not be recalculated");
    const retry = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Retry save");
    await act(async () => { retry.click(); });
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await Promise.resolve(); });
    expect(matchCalls()).toHaveLength(2);
    // The failed save may have used its claim, so the retry gets a fresh one.
    expect(matchCalls().map(([, body]) => body.fix_credit_claim_id)).toEqual(["claim-initial", "claim-retry"]);
    expect(byTestId(container, "resume-save-status").textContent).toBe("All changes saved");
    await unmount();
  });
});

describe("ResumeEditor match score", () => {
  it("shows the job match score at the top before anything is saved", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 0.42, missing_skills: [] } });
    const { container, unmount } = await renderEditor();
    const bar = byTestId(container, "match-score-bar");
    expect(bar).not.toBeNull();
    expect(container.querySelector("main").children[1]).toBe(bar);
    expect(byTestId(container, "match-score-current").textContent).toBe("42%");
    expect(byTestId(container, "match-score-delta").textContent).toBe("No change yet");
    await unmount();
  });

  it("updates the score at the top after an automatic save", async () => {
    const raf = global.requestAnimationFrame;
    global.requestAnimationFrame = (callback) => { callback(performance.now() + 1000); return 1; };
    axios.get.mockResolvedValue({ data: { resume, match_score: 42, missing_skills: [] } });
    axios.post
      .mockResolvedValueOnce({ data: { previous_match_score: 42, match_score: 87, profile: { candidate_id: "candidate-1" } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();
    await editSkills(container, "Python • FastAPI • Kubernetes");
    await waitForAutoSave();
    expect(byTestId(container, "match-score-current").textContent).toBe("87%");
    expect(byTestId(container, "match-score-delta").textContent).toBe("+45 points since you started");
    expect(byTestId(container, "match-score-impact").textContent).toContain("+45 points");
    await unmount();
    global.requestAnimationFrame = raf;
  });

  it("offers to reload when the resume cannot be loaded", async () => {
    let failures = 1;
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/match-improvement") && failures > 0) {
        failures -= 1;
        throw { response: { status: 500, data: { detail: "Temporary failure." } } };
      }
      return { data: { resume, match_score: 50, missing_skills: [] } };
    });
    const { container, unmount } = await renderEditor();
    expect(container.textContent).toContain("Temporary failure.");
    await act(async () => { byTestId(container, "resume-load-retry").click(); });
    await act(async () => { await Promise.resolve(); });
    expect(byTestId(container, "resume-editor-page")).not.toBeNull();
    await unmount();
  });
});

describe("ResumeEditor skills and profile refresh", () => {
  it("renders separate skills with bullet separators", async () => {
    axios.get.mockResolvedValue({ data: { resume: { ...resume, skills: ["React.js", "Node.js", "Frontend Development"] }, match_score: 50, missing_skills: [] } });
    const { container, unmount } = await renderEditor();
    expect(byTestId(container, "resume-skills").textContent).toBe("React.js • Node.js • Frontend Development");
    await unmount();
  });

  it("renders each cleaned canonical skill as a separate bullet-delimited value", async () => {
    const canonicalSkills = ["React.js", "Node.js", "Frontend Development", "AI Applications", "Google Cloud Platform", "Database Design", "Problem Solving", "Object-Oriented Programming", "SQL", "HTML5"];
    axios.get.mockResolvedValue({ data: { resume: { ...resume, skills: canonicalSkills }, match_score: 50, missing_skills: [] } });
    const { container, unmount } = await renderEditor();
    expect(byTestId(container, "resume-skills").textContent).toBe(canonicalSkills.join(" • "));
    await unmount();
  });

  it("renders the reported normalized skills as four separate bullet-delimited values", async () => {
    const canonicalSkills = ["HTML5", "Express.js", "Flask", "CSS3"];
    axios.get.mockResolvedValue({ data: { resume: { ...resume, skills: canonicalSkills }, match_score: 50, missing_skills: [] } });
    const { container, unmount } = await renderEditor();
    expect(byTestId(container, "resume-skills").textContent).toBe(canonicalSkills.join(" • "));
    await unmount();
  });

  it("renders canonical separate skills after saving one newly entered value", async () => {
    const canonicalSkills = ["HTML5", "Express.js", "Flask", "CSS3"];
    axios.get.mockResolvedValue({ data: { resume: { ...resume, skills: [] }, match_score: 50, missing_skills: canonicalSkills } });
    axios.post.mockResolvedValue({ data: { match_score: 60, profile: { candidate_id: "candidate-1", keySkills: canonicalSkills }, remaining_missing_skills: [] } });
    const { container, unmount } = await renderEditor();
    const skills = await editSkills(container, "HTML5 Express.js FlaskCSS3");
    await waitForAutoSave();
    expect(axios.post).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({
      profile_updates: expect.objectContaining({ skills: ["HTML5 Express.js FlaskCSS3"] }),
    }), expect.objectContaining({ __eveSilentError: true }));
    expect(skills.textContent).toBe(canonicalSkills.join(" • "));
    await unmount();
  });

  it("posts every bullet-delimited skill as an individual array member", async () => {
    axios.get.mockResolvedValue({ data: { resume: { ...resume, skills: ["CSS3"] }, match_score: 50, missing_skills: [] } });
    axios.post.mockResolvedValue({ data: { match_score: 60, profile: { candidate_id: "candidate-1", keySkills: ["CSS3", "OpenCV", "Computer Vision"] } } });
    const { container, unmount } = await renderEditor();
    const skills = await editSkills(container, "CSS3 • OpenCV • Computer Vision");
    await waitForAutoSave();
    expect(axios.post).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({
      profile_updates: expect.objectContaining({ skills: ["CSS3", "OpenCV", "Computer Vision"] }),
    }), expect.objectContaining({ __eveSilentError: true }));
    expect(skills.textContent).toBe("CSS3 • OpenCV • Computer Vision");
    await unmount();
  });

  it("notifies the dashboard to refetch the canonical profile after save", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    axios.post
      .mockResolvedValueOnce({ data: { match_score: 60, profile: { candidate_id: "candidate-1", keySkills: ["Python", "FastAPI", "Java"] } } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    // jsdom normally has no opener; give this independent editor tab one.
    Object.defineProperty(window, "opener", { configurable: true, value: window });
    const postMessage = jest.spyOn(window, "postMessage").mockImplementation(() => {});
    const { container, unmount } = await renderEditor();
    await editSkills(container, "Python • FastAPI • Java");
    await waitForAutoSave();
    expect(postMessage).toHaveBeenCalledWith(expect.objectContaining({ type: "eve:candidate-profile-updated", candidateId: "candidate-1" }), window.location.origin);
    await unmount();
    postMessage.mockRestore();
  });

  it("uses refreshed skill_gaps after save instead of legacy missing_skills", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, skill_gaps: [{ skill: "Python", classification: "missing" }], missing_skills: ["legacy-value"] } });
    axios.post.mockResolvedValueOnce({ data: { match_score: 60, profile: { candidate_id: "candidate-1" }, skill_gaps: [{ skill: "Java", classification: "matched" }], missing_skills: ["legacy-value-after-save"] } }).mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const { container, unmount } = await renderEditor();
    expect(container.textContent).toContain("Python");
    expect(container.textContent).not.toContain("legacy-value");
    await editSkills(container, "Python • FastAPI • Java");
    await waitForAutoSave();
    expect(container.textContent).not.toContain("legacy-value-after-save");
    await unmount();
  });

  it("returns to the previous Align Your Resume step without replacing browser history", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    const history = { back: jest.fn() };
    Object.defineProperty(window, "history", { configurable: true, value: history });
    const { container, unmount } = await renderEditor();
    await act(async () => { byTestId(container, "resume-editor-back").click(); });
    expect(history.back).toHaveBeenCalledTimes(1);
    await unmount();
  });

  it("downloads the persisted updated-resume endpoint without duplicating the API prefix", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [] } });
    axios.post
      .mockResolvedValueOnce({ data: {
        match_score: 60,
        profile: { candidate_id: "candidate-1", keySkills: ["Python", "FastAPI"] },
        resume_download_url: "/candidate/candidate-1/resume/updated/download",
      } })
      .mockResolvedValueOnce({ data: { claim_id: "claim-next" } });
    const originalCreateObjectURL = URL.createObjectURL;
    const originalRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = jest.fn(() => "blob:resume");
    URL.revokeObjectURL = jest.fn();
    const { container, unmount } = await renderEditor();
    expect(byTestId(container, "resume-download").disabled).toBe(true);
    await editSkills(container, "Python • FastAPI • Go");
    await waitForAutoSave();
    expect(byTestId(container, "resume-download").disabled).toBe(false);
    axios.get.mockResolvedValueOnce({ data: new Blob(["pdf"]) });
    const downloadButton = Array.from(container.querySelectorAll("button"))
      .find((button) => button.textContent === "Download Updated Resume");
    await act(async () => { downloadButton.click(); });
    expect(axios.get).toHaveBeenCalledWith(
      expect.stringMatching(/\/api\/candidate\/candidate-1\/resume\/updated\/download$/),
      { responseType: "blob" },
    );
    await unmount();
    URL.createObjectURL = originalCreateObjectURL;
    URL.revokeObjectURL = originalRevokeObjectURL;
  });

  it("keeps a Word resume a Word file when downloading", async () => {
    axios.get.mockResolvedValue({ data: { resume, match_score: 50, missing_skills: [], recommendation_resume: { exists: true } } });
    const originalCreateObjectURL = URL.createObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:resume");
    const names = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function record() { names.push(this.download); });
    const { container, unmount } = await renderEditor();
    axios.get.mockResolvedValueOnce({ data: new Blob(["docx"], { type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document" }) });
    await act(async () => { byTestId(container, "resume-download").click(); });
    expect(names).toEqual(["updated-resume.docx"]);
    // A failed download is reported by the API error handler, not thrown.
    axios.get.mockRejectedValueOnce(new Error("offline"));
    await act(async () => { byTestId(container, "resume-download").click(); });
    expect(names).toHaveLength(1);
    await unmount();
    click.mockRestore();
    URL.createObjectURL = originalCreateObjectURL;
  });
});
