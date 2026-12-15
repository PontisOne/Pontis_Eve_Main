import { act } from "react";
import { createRoot } from "react-dom/client";
import ResumeSuggestionCard, { describeChange, summarizeChanges } from "../ResumeSuggestionCard";

describe("ResumeSuggestionCard", () => {
  it("labels each kind of change", () => {
    expect(describeChange({ action: "add_skill", section: "skills" })).toBe("Add skill");
    expect(describeChange({ action: "replace_text", section: "summary" })).toBe("Rewrite summary");
    expect(describeChange({ action: "replace_text", section: "work_experience", target_entry_identifier: "Acme" })).toBe("Rewrite in Acme");
    expect(describeChange({ action: "add_entry", section: "certifications" })).toBe("New certifications entry");
    expect(describeChange({ action: "add_detail", section: "work_experience", target_entry_identifier: "Acme" })).toBe("Add to Acme");
    expect(describeChange({ action: "add_detail", section: "summary" })).toBe("Add to summary");
    expect(describeChange({})).toBe("Add to resume");
  });

  it("shows every change and wires the approval buttons", async () => {
    global.IS_REACT_ACT_ENVIRONMENT = true;
    const onApply = vi.fn();
    const onReject = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    const suggestion = { document_changes: [
      { change_id: "a", action: "add_skill", section: "skills", content: "Kubernetes" },
      { change_id: "b", action: "replace_text", section: "summary", original_text: "Old", content: "New" },
    ] };
    await act(async () => { root.render(<ResumeSuggestionCard suggestion={suggestion} onApply={onApply} onReject={onReject} />); });

    expect(container.textContent).toContain("Eve suggests 2 changes");
    expect(container.querySelectorAll('[data-testid="eve-suggestion-change"]')).toHaveLength(2);
    expect(container.querySelector('[data-testid="eve-suggestion-before"]').textContent).toBe("Old");
    const [apply, reject] = container.querySelectorAll("button");
    await act(async () => { apply.click(); reject.click(); });
    expect(onApply).toHaveBeenCalledWith(["a", "b"]);
    expect(onReject).toHaveBeenCalledTimes(1);
    await act(async () => { root.unmount(); });
  });

  it("summarizes what was applied for the undo message", () => {
    expect(summarizeChanges([{ action: "add_skill", section: "skills", content: "Docker" }])).toBe('Added "Docker" to your skills');
    expect(summarizeChanges([{ action: "replace_text", section: "document", content: "x" }])).toBe("Updated a line on your resume");
    expect(summarizeChanges([{ action: "replace_text", section: "summary", content: "x" }])).toBe("Rewrote your summary");
    expect(summarizeChanges([{ action: "add_entry", section: "certifications", content: "x" }])).toBe("Added a new certifications entry");
    expect(summarizeChanges([{ action: "add_detail", section: "work_experience", target_entry_identifier: "Acme", content: "x" }])).toBe("Added a point to Acme");
    expect(summarizeChanges([{}, {}])).toBe("Applied 2 changes to your resume");
    expect(summarizeChanges(null)).toBe("Applied 0 changes to your resume");
  });

  it("applies only the changes the candidate keeps and never one that does not fit", async () => {
    global.IS_REACT_ACT_ENVIRONMENT = true;
    const onApply = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    const suggestion = { document_changes: [
      { change_id: "a", action: "add_skill", section: "skills", content: "Docker" },
      { change_id: "b", action: "add_skill", section: "skills", content: "Kubernetes" },
      { change_id: "c", action: "add_entry", section: "awards", content: "Hackathon winner" },
    ] };
    await act(async () => { root.render(<ResumeSuggestionCard suggestion={suggestion} onApply={onApply} onReject={vi.fn()} unplacedIds={["c"]} />); });
    const toggles = container.querySelectorAll('[data-testid="eve-suggestion-toggle"]');
    expect(toggles).toHaveLength(3);
    expect(toggles[2].disabled).toBe(true);
    expect(container.querySelector('[data-testid="eve-suggestion-misfit"]').textContent).toMatch(/Doesn't fit/);
    const apply = () => Array.from(container.querySelectorAll("button")).find((item) => item.textContent.startsWith("Apply selected"));
    expect(apply().textContent).toBe("Apply selected (2)");
    expect(container.textContent).toContain("Reject all");

    await act(async () => { toggles[1].click(); });
    expect(apply().textContent).toBe("Apply selected (1)");
    await act(async () => { apply().click(); });
    expect(onApply).toHaveBeenCalledWith(["a"]);

    await act(async () => { toggles[0].click(); });
    expect(apply().disabled).toBe(true);
    await act(async () => { toggles[0].click(); });
    expect(apply().disabled).toBe(false);
    await act(async () => { root.unmount(); });
  });
});
