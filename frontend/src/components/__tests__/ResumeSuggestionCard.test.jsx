import { act } from "react";
import { createRoot } from "react-dom/client";
import ResumeSuggestionCard, { describeChange } from "../ResumeSuggestionCard";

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
    expect(onApply).toHaveBeenCalledTimes(1);
    expect(onReject).toHaveBeenCalledTimes(1);
    await act(async () => { root.unmount(); });
  });
});
