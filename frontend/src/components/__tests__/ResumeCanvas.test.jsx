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

async function editLine(container, index, text) {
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
    axios.post.mockResolvedValue({ data: { pages: [page], fallback_change_ids: [] } });
  });

  it("renders the candidate's pages with change highlights from the draft endpoint", async () => {
    const view = await renderCanvas();
    expect(axios.post).toHaveBeenCalledWith(
      expect.stringMatching(/\/candidate\/cand-1\/jobs\/rec-1\/resume\/draft$/),
      { document_changes: [skill] },
      { __eveSilentError: true },
    );
    expect(view.container.querySelector("img").getAttribute("alt")).toBe("Resume page 1");
    expect(all(view.container, "resume-canvas-highlight")).toHaveLength(2);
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

  it("explains why an added heading or a mixed edit cannot be applied", async () => {
    const view = await renderCanvas();
    await editLine(view.container, 2, "CERTIFICATES");
    expect(byTestId(view.container, "resume-canvas-edit-error").textContent).toMatch(/headings/);
    await act(async () => {
      Array.from(view.container.querySelectorAll("button")).find((item) => item.textContent === "Cancel").click();
    });
    await editLine(view.container, 0, "Go");
    expect(byTestId(view.container, "resume-canvas-edit-error").textContent).toMatch(/separately/);
    expect(view.onEditLine).not.toHaveBeenCalled();
    await view.unmount();
  });

  it("tells the candidate when a change went to the extra page", async () => {
    axios.post.mockResolvedValue({ data: { pages: [page], fallback_change_ids: ["a", "b"] } });
    const view = await renderCanvas();
    expect(byTestId(view.container, "resume-canvas-fallback").textContent).toMatch(/2 changes could not fit/);
    await view.unmount();
  });

  it("shows the server's reason when the resume cannot be rendered", async () => {
    axios.post.mockRejectedValue({ response: { data: { detail: "The uploaded resume was not found." } } });
    const view = await renderCanvas();
    expect(byTestId(view.container, "resume-canvas-error").textContent).toBe("The uploaded resume was not found.");
    await view.unmount();
  });

  it("falls back to a generic message when the error has no detail", async () => {
    axios.post.mockRejectedValue(new Error("offline"));
    const view = await renderCanvas();
    expect(byTestId(view.container, "resume-canvas-error").textContent).toMatch(/could not be rendered/);
    await view.unmount();
  });
});
