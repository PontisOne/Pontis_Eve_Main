import { planLineEdit } from "../resumeLineEdit";

const skill = { change_id: "skill-1", content: "Kubernetes", saved: false };

describe("planLineEdit", () => {
  it("rewrites a plain line of the candidate's own resume", () => {
    expect(planLineEdit("Built REST APIs in FastAPI.", "Built REST and gRPC APIs in FastAPI.", [])).toEqual({
      kind: "replace",
      original: "Built REST APIs in FastAPI.",
      content: "Built REST and gRPC APIs in FastAPI.",
    });
  });

  it("does nothing when the text is unchanged and refuses an empty line", () => {
    expect(planLineEdit("Python", " Python ", [])).toEqual({ kind: "none" });
    expect(planLineEdit("Python", "   ", []).kind).toBe("error");
  });

  it("updates an unsaved added skill when only its words change", () => {
    expect(planLineEdit("Python, Redis, Kubernetes", "Python, Redis, Kubernetes (EKS)", [skill])).toEqual({
      kind: "update",
      changeId: "skill-1",
      content: "Kubernetes (EKS)",
    });
  });

  it("rewrites only the original phrase when the candidate's own words change", () => {
    expect(planLineEdit("Python, Redis, Kubernetes", "Python 3, Redis, Kubernetes", [skill])).toEqual({
      kind: "replace",
      original: "Python, Redis",
      content: "Python 3, Redis",
    });
  });

  it("targets a saved addition with a rewrite inside it", () => {
    expect(planLineEdit("Python, Kubernetes", "Python, Kubernetes on EKS", [{ ...skill, saved: true }])).toEqual({
      kind: "replace",
      original: "Kubernetes",
      content: "Kubernetes on EKS",
    });
  });

  it("edits one wrapped line of an unsaved rewrite", () => {
    const rewrite = {
      change_id: "bio-1",
      content: "Backend engineer building Python platform services, focused on reliable APIs.",
      saved: false,
    };
    expect(planLineEdit("Backend engineer building Python platform services,", "Backend engineer building Python cloud services,", [rewrite])).toEqual({
      kind: "update",
      changeId: "bio-1",
      content: "Backend engineer building Python cloud services, focused on reliable APIs.",
    });
  });

  it("refuses an edit that spans original and added words", () => {
    expect(planLineEdit("Python, Redis, Kubernetes", "Go", [skill]).kind).toBe("error");
  });

  it("refuses when added words cannot be located on the line", () => {
    expect(planLineEdit("Python, Redis", "Python, Redis, Go", [{ ...skill, content: "Terraform" }]).kind).toBe("error");
  });
});
