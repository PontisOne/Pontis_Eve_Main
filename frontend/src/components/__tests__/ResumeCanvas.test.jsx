import { act } from "react";
import { createRoot } from "react-dom/client";
import axios from "axios";
import ResumeCanvas from "../ResumeCanvas";

const page = {
  width: 600,
  height: 800,
  image: "data:image/png;base64,AAAA",
  lines: [
    { bbox: [50, 100, 300, 112], text: "Python, Redis, Kubernetes" },
    { bbox: [50, 200, 300, 212], text: "Built REST APIs in FastAPI." },
    { bbox: [50, 300, 200, 314], text: "CERTIFICATIONS" },
  ],
  highlights: [
    { bbox: [180, 100, 300, 112], change_id: "skill-1" },
    { bbox: [50, 300, 200, 314], change_id: "cert-1:heading" },
  ],
};
const skill = {
  change_id: "skill-1",
  section: "skills",
  action: "add_skill",
  content: "Kubernetes",
  requires_approval: true,
  candidate_evidence: "I run Kubernetes",
};

async function renderCanvas(props = {}) {
  global.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const onEditLine = vi.fn();
  await act(async () => {
    root.render(
      <ResumeCanvas candidateId="cand-1" recommendationId="rec-1" changes={[skill]} savedChanges={[]} onEditLine={onEditLine} {...props} />,
    );
  });
  await act(async () => { vi.advanceTimersByTime(350); });
  await act(async () => { await Promise.resolve(); });
  vi.useRealTimers();
  return {
    container,
    onEditLine,
    unmount: async () => { await act(async () => { root.unmount(); }); container.remove(); },
  };
}

const byTestId = (container, id) => container.querySelector(`[data-testid="${id}"]`);
const all = (container, id) => Array.from(container.querySelectorAll(`[data-testid="${id}"]`));

async function turnOnEditing(container) {
  const toggle = byTestId(container, "resume-edit-toggle");
  if (toggle.getAttribute("aria-checked") !== "true") await act(async () => { toggle.click(); });
}

async function editLine(container, index, text) {
  await turnOnEditing(container);
  await act(async () => { all(container, "resume-canvas-line")[index].click(); });
  const area = container.querySelector('textarea[aria-label="Edit this line"]');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
  await act(async () => {
    setter.call(area, text);
    area.dispatchEvent(new Event("input", { bubbles: true }));
  });
  const update = Array.from(container.querySelectorAll("button")).find((item) => item.textContent === "Update line");
  await act(async () => { update.click(); });
}

describe("ResumeCanvas", () => {
  beforeEach(() => {
    axios.post.mockReset();
    axios.post.mockResolvedValue({ data: { pages: [page], unplaced_change_ids: [] } });
  });

  it("renders the candidate's pages with change highlights from the draft endpoint", async () => {
    const view = await renderCanvas();
    expect(axios.post).toHaveBeenCalledWith(
      expect.stringMatching(/\/candidate\/cand-1\/jobs\/rec-1\/resume\/draft$/),
      { document_changes: [skill], removed_change_ids: [] },
      { __eveSilentError: true },
    );
    expect(view.container.querySelector("img").getAttribute("alt")).toBe("Resume page 1");
    expect(all(view.container, "resume-canvas-highlight")).toHaveLength(2);
    // Lines are editable only with Edit on resume turned on.
    expect(all(view.container, "resume-canvas-line")).toHaveLength(0);
    await turnOnEditing(view.container);
    expect(all(view.container, "resume-canvas-line")).toHaveLength(3);
    const highlight = all(view.container, "resume-canvas-highlight")[0];
    expect(highlight.style.left).toBe("30%");
    expect(highlight.style.width).toBe("20%");
    await view.unmount();
  });

  it("turns an edit of the candidate's own line into a page rewrite", async () => {
    const view = await renderCanvas();
    await editLine(view.container, 1, "Built REST and gRPC APIs in FastAPI.");
    expect(view.onEditLine).toHaveBeenCalledWith({
      kind: "replace",
      original: "Built REST APIs in FastAPI.",
      content: "Built REST and gRPC APIs in FastAPI.",
    });
    expect(byTestId(view.container, "resume-canvas-line-editor")).toBeNull();
    await view.unmount();
  });

  it("updates an unsaved suggestion when its own words are edited", async () => {
    const view = await renderCanvas();
    await editLine(view.container, 0, "Python, Redis, Kubernetes (EKS)");
    expect(view.onEditLine).toHaveBeenCalledWith({ kind: "update", changeId: "skill-1", content: "Kubernetes (EKS)" });
    await view.unmount();
  });

  it("explains why a mixed edit cannot be applied", async () => {
    const view = await renderCanvas();
    await editLine(view.container, 0, "Go");
    expect(byTestId(view.container, "resume-canvas-edit-error").textContent).toMatch(/separately/);
    expect(view.onEditLine).not.toHaveBeenCalled();
    await view.unmount();
  });

  it("tells the candidate when a change does not fit an existing section", async () => {
    axios.post.mockResolvedValue({ data: { pages: [page], unplaced_change_ids: ["a", "b"] } });
    const view = await renderCanvas();
    const notice = byTestId(view.container, "resume-canvas-unplaced").textContent;
    expect(notice).toMatch(/2 changes don't fit into an existing/);
    expect(notice).toMatch(/No new section is/);
    await view.unmount();
  });

  it("shows the server's warning when changes had to be left out of the view", async () => {
    axios.post.mockResolvedValue({ data: { pages: [page], unplaced_change_ids: [], warning: "Some unsaved changes could not be shown in your resume." } });
    const view = await renderCanvas();
    expect(byTestId(view.container, "resume-canvas-warning").textContent).toMatch(/could not be shown/);
    expect(all(view.container, "resume-canvas-page-0")).toHaveLength(1);
    await view.unmount();
  });

  it("retries rendering the resume after a failure", async () => {
    axios.post
      .mockRejectedValueOnce({ response: { status: 500, data: { detail: "Temporary failure." } } })
      .mockResolvedValue({ data: { pages: [page], unplaced_change_ids: [] } });
    const view = await renderCanvas();
    expect(byTestId(view.container, "resume-canvas-error").textContent).toMatch(/Temporary failure/);
    vi.useFakeTimers();
    await act(async () => { byTestId(view.container, "resume-canvas-retry").click(); });
    await act(async () => { vi.advanceTimersByTime(350); });
    await act(async () => { await Promise.resolve(); });
    vi.useRealTimers();
    expect(byTestId(view.container, "resume-canvas-error")).toBeNull();
    expect(byTestId(view.container, "resume-canvas-page-0")).not.toBeNull();
    await view.unmount();
  });

  it("shows the server's reason when the resume cannot be rendered", async () => {
    axios.post.mockRejectedValue({ response: { data: { detail: "The uploaded resume was not found." } } });
    const view = await renderCanvas();
    expect(byTestId(view.container, "resume-canvas-error").textContent).toBe("The uploaded resume was not found.Try again");
    await view.unmount();
  });

  it("falls back to a generic message when the error has no detail", async () => {
    axios.post.mockRejectedValue(new Error("offline"));
    const view = await renderCanvas();
    expect(byTestId(view.container, "resume-canvas-error").textContent).toMatch(/could not be rendered/);
    await view.unmount();
  });
});

describe("ResumeCanvas highlights", () => {
  const suggestion = { change_id: "sug-1", section: "skills", action: "add_skill", content: "Docker", requires_approval: true };
  const previewPage = {
    ...page,
    highlights: [
      { bbox: [180, 100, 300, 112], change_id: "skill-1" },
      { bbox: [50, 200, 300, 212], change_id: "sug-1" },
    ],
  };
  const clickButton = async (container, label) => {
    await act(async () => { Array.from(container.querySelectorAll("button")).find((item) => item.textContent === label).click(); });
  };

  beforeEach(() => {
    axios.post.mockReset();
    axios.post.mockResolvedValue({ data: { pages: [previewPage], unplaced_change_ids: ["sug-1"] } });
  });

  it("previews Eve's suggestion and accepts or rejects it on the page", async () => {
    const onAcceptPreview = vi.fn();
    const onRejectPreview = vi.fn();
    const onRendered = vi.fn();
    const view = await renderCanvas({ previewChanges: [suggestion], removedIds: ["old-1"], onAcceptPreview, onRejectPreview, onRendered });
    expect(axios.post.mock.calls[0][1]).toEqual({ document_changes: [skill, suggestion], removed_change_ids: ["old-1"] });
    expect(onRendered).toHaveBeenCalledWith(expect.objectContaining({ pages: [previewPage] }));
    expect(byTestId(view.container, "resume-canvas-legend").textContent).toContain("not applied yet");
    // A suggestion that does not fit is reported on its card, not here.
    expect(byTestId(view.container, "resume-canvas-unplaced")).toBeNull();

    await act(async () => { byTestId(view.container, "resume-canvas-preview").click(); });
    const popover = byTestId(view.container, "resume-canvas-mark-popover");
    expect(popover.textContent).toContain("Eve's suggestion (not applied yet)");
    expect(popover.textContent).toContain("Docker");
    await act(async () => { byTestId(view.container, "resume-canvas-accept").click(); });
    expect(onAcceptPreview).toHaveBeenCalledWith("sug-1");
    expect(byTestId(view.container, "resume-canvas-mark-popover")).toBeNull();

    await act(async () => { byTestId(view.container, "resume-canvas-preview").click(); });
    await act(async () => { byTestId(view.container, "resume-canvas-reject").click(); });
    expect(onRejectPreview).toHaveBeenCalledWith("sug-1");
    await view.unmount();
  });

  it("undoes or edits an applied change from its highlight", async () => {
    const onUndo = vi.fn();
    const view = await renderCanvas({ onUndo });
    expect(byTestId(view.container, "resume-canvas-legend").textContent).not.toContain("not applied yet");
    await act(async () => { byTestId(view.container, "resume-canvas-highlight").click(); });
    expect(byTestId(view.container, "resume-canvas-mark-popover").textContent).toContain("Added for this job");
    await act(async () => { byTestId(view.container, "resume-canvas-undo").click(); });
    expect(onUndo).toHaveBeenCalledWith(["skill-1"]);

    await act(async () => { byTestId(view.container, "resume-canvas-highlight").click(); });
    await act(async () => { byTestId(view.container, "resume-canvas-edit-marked").click(); });
    expect(byTestId(view.container, "resume-canvas-mark-popover")).toBeNull();
    expect(view.container.querySelector('textarea[aria-label="Edit this line"]').value).toBe("Python, Redis, Kubernetes");
    await clickButton(view.container, "Cancel");

    await act(async () => { byTestId(view.container, "resume-canvas-highlight").click(); });
    await clickButton(view.container, "Close");
    expect(byTestId(view.container, "resume-canvas-mark-popover")).toBeNull();
    await view.unmount();
  });

  it("shows a placeholder page while the resume first loads", async () => {
    global.IS_REACT_ACT_ENVIRONMENT = true;
    axios.post.mockReturnValue(new Promise(() => {}));
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => { root.render(<ResumeCanvas candidateId="cand-1" recommendationId="rec-1" changes={[]} />); });
    expect(byTestId(container, "resume-canvas-skeleton")).not.toBeNull();
    await act(async () => { root.unmount(); });
    container.remove();
  });
});

describe("ResumeCanvas Edit on resume boxes", () => {
  const parts = [
    { id: "name", kind: "name", name: "Name", section: "header", text: "Asha Rao", label: "Asha Rao", depth: 1, bbox: [50, 40, 200, 60] },
    { id: "entry:8", kind: "entry", name: "Entry", section: "work_experience", text: "Engineer Acme Pay Built REST APIs in FastAPI.", label: "Engineer, Acme Pay", depth: 1, bbox: [50, 180, 400, 220] },
    { id: "bullet:9", kind: "bullet", name: "Line", section: "work_experience", text: "Built REST APIs in FastAPI.", label: "Built REST APIs in FastAPI.", depth: 2, bbox: [50, 200, 300, 212] },
  ];
  beforeEach(() => {
    axios.post.mockReset();
    axios.post.mockResolvedValue({ data: { pages: [{ ...page, parts }], unplaced_change_ids: [] } });
  });
  const openPart = async (container, kind) => {
    await turnOnEditing(container);
    const box = all(container, "resume-canvas-part").find((item) => item.dataset.kind === kind);
    await act(async () => { box.click(); });
  };

  it("boxes every part only when Edit on resume is on, instead of bare lines", async () => {
    const view = await renderCanvas();
    expect(all(view.container, "resume-canvas-part")).toHaveLength(0);
    await turnOnEditing(view.container);
    expect(all(view.container, "resume-canvas-part").map((item) => item.dataset.kind)).toEqual(["name", "entry", "bullet"]);
    expect(all(view.container, "resume-canvas-line")).toHaveLength(0);
    await view.unmount();
  });

  it("edits a line's wording from its box", async () => {
    const onEditPart = vi.fn();
    const view = await renderCanvas({ onEditPart });
    await openPart(view.container, "bullet");
    const area = view.container.querySelector('textarea[aria-label="Edit line"]');
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
    await act(async () => { setter.call(area, "Built REST and gRPC APIs in FastAPI."); area.dispatchEvent(new Event("input", { bubbles: true })); });
    await act(async () => { byTestId(view.container, "resume-part-save").click(); });
    expect(onEditPart).toHaveBeenCalledWith(parts[2], "Built REST and gRPC APIs in FastAPI.");
    await view.unmount();
  });

  it("asks before removing the candidate's name", async () => {
    const onRemovePart = vi.fn();
    const view = await renderCanvas({ onRemovePart });
    await openPart(view.container, "name");
    await act(async () => { byTestId(view.container, "resume-part-remove").click(); });
    expect(onRemovePart).not.toHaveBeenCalled();
    expect(byTestId(view.container, "resume-part-confirm").textContent).toContain("Remove your name");
    await act(async () => { byTestId(view.container, "resume-part-remove").click(); });
    expect(onRemovePart).toHaveBeenCalledWith(parts[0]);
    await view.unmount();
  });

  it("hands a whole role to Eve rather than editing it as one block", async () => {
    const onAskEve = vi.fn();
    const view = await renderCanvas({ onAskEve });
    await openPart(view.container, "entry");
    expect(view.container.querySelector('[data-testid="resume-part-editor"] textarea')).toBeNull();
    expect(byTestId(view.container, "resume-part-remove")).toBeNull();
    await act(async () => { byTestId(view.container, "resume-part-ask").click(); });
    expect(onAskEve).toHaveBeenCalledWith(parts[1]);
    await view.unmount();
  });
});
