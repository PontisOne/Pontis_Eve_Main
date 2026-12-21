import { act } from "react";
import ReactDOM from "react-dom/client";

import ChatHub, { ProfileEditCard, UndoOptionsCard } from "../ChatHub";
import LivingProfile, { isProfileTextUpdated, isRoleFieldUpdated } from "../LivingProfile";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

jest.mock("sonner", () => ({
  toast: { error: jest.fn(), success: jest.fn() },
}));

const EDIT = {
  status: "applied",
  sections: ["profile-work-experience"],
  problems: [],
  changes: [
    {
      section: "profile-work-experience",
      label: "Backend Engineer at Pontis · line 2",
      before: "Led migration to FastAPI.",
      after: "Built a FastAPI service handling 2M requests/day",
      highlight: "Built a FastAPI service handling 2M requests/day",
    },
  ],
};

function mount(element) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = ReactDOM.createRoot(container);
  act(() => root.render(element));
  return {
    container,
    rerender(next) {
      act(() => root.render(next));
    },
    unmount() {
      act(() => root.unmount());
      container.remove();
    },
  };
}

describe("isProfileTextUpdated", () => {
  it("matches whole lines ignoring case, spacing and end punctuation", () => {
    const highlights = [{ text: "Built the API", match: "line" }];
    expect(isProfileTextUpdated("built  the API.", highlights)).toBe(true);
    expect(isProfileTextUpdated("Built the API for billing", highlights)).toBe(false);
  });

  it("matches inside text for renames", () => {
    const highlights = [{ text: "Pontis", match: "substring" }];
    expect(isProfileTextUpdated("Backend Engineer at Pontis", highlights)).toBe(true);
    expect(isProfileTextUpdated("", highlights)).toBe(false);
  });
});

describe("ProfileEditCard", () => {
  it("shows exactly what changed, before and after", () => {
    const view = mount(<ProfileEditCard edit={EDIT} onView={jest.fn()} />);
    const card = view.container.querySelector('[data-testid="profile-edit-card"]');
    expect(card.textContent).toContain("Profile updated");
    expect(card.textContent).toContain("Backend Engineer at Pontis · line 2");
    expect(view.container.querySelector('[data-testid="profile-edit-before"]').textContent).toBe(
      "Led migration to FastAPI.",
    );
    expect(view.container.querySelector('[data-testid="profile-edit-after"]').textContent).toBe(
      "Built a FastAPI service handling 2M requests/day",
    );
    view.unmount();
  });

  it("reports parts that were not applied and counts renamed places", () => {
    const view = mount(
      <ProfileEditCard
        edit={{
          ...EDIT,
          problems: ['I don\'t see "Rust" in your skills.'],
          changes: [{ label: "Everywhere on your profile", before: "Viral Bug", after: "Pontis", count: 4 }],
        }}
      />,
    );
    expect(view.container.textContent).toContain("4 places");
    expect(view.container.querySelector('[data-testid="profile-edit-problems"]').textContent).toContain("Rust");
    expect(view.container.querySelector('[data-testid="profile-edit-view"]')).toBeNull();
    view.unmount();
  });

  it("renders nothing without applied changes", () => {
    const view = mount(<ProfileEditCard edit={{ changes: [] }} />);
    expect(view.container.innerHTML).toBe("");
    view.unmount();
  });

  it("formats removals and booleans", () => {
    const view = mount(
      <ProfileEditCard
        edit={{
          changes: [
            { label: "Skills", before: "Java", after: null },
            { label: "Willing to relocate", before: null, after: true },
          ],
        }}
      />,
    );
    expect(view.container.textContent).toContain("Java");
    expect(view.container.textContent).toContain("Yes");
    view.unmount();
  });
});

describe("ChatHub with an applied profile edit", () => {
  it("shows the card under Eve's reply and opens the profile on request", () => {
    const onViewProfileEdit = jest.fn();
    const view = mount(
      <ChatHub
        chats={[
          { id: "u1", sender: "user", content: "Change line 2" },
          { id: "e1", sender: "eve", content: "Done, line 2 is updated.", profileEdit: EDIT },
          { id: "e2", sender: "eve", content: "Anything else?" },
        ]}
        inputValue=""
        setInputValue={jest.fn()}
        onSend={jest.fn()}
        sending={false}
        onViewProfileEdit={onViewProfileEdit}
      />,
    );
    expect(view.container.querySelectorAll('[data-testid="profile-edit-card"]')).toHaveLength(1);
    act(() => {
      view.container.querySelector('[data-testid="profile-edit-view"]').click();
    });
    expect(onViewProfileEdit).toHaveBeenCalledWith(EDIT);
    view.unmount();
  });
});

describe("LivingProfile marks what a chat edit changed", () => {
  beforeEach(() => {
    jest.useFakeTimers();
    jest.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
      callback(0);
      return 1;
    });
    jest.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
  });

  afterEach(() => {
    window.requestAnimationFrame.mockRestore();
    window.cancelAnimationFrame.mockRestore();
    jest.useRealTimers();
  });

  function profileElement(request, experience) {
    return (
      <LivingProfile
        activeTab="profile"
        userProfile={{
          name: "Asha",
          experience,
          education: [],
          keySkills: [],
          preferred_roles: [],
          certifications: [],
          isOpenToMatches: true,
        }}
        jobs={[]}
        documents={{ resume: null, certificates: [] }}
        docsLoading={false}
        candidateId="c1"
        selectedJob={null}
        setSelectedJob={jest.fn()}
        onTrackJob={jest.fn()}
        onDismissJob={jest.fn()}
        onToggleOpenToMatches={jest.fn()}
        onResumeReplaced={jest.fn()}
        onCertUploaded={jest.fn()}
        onCertReplaced={jest.fn()}
        onResumeDeleted={jest.fn()}
        onCertDeleted={jest.fn()}
        onInterested={jest.fn()}
        onPhotoChange={jest.fn()}
        onJobViewed={jest.fn()}
        profileNavigationRequest={request}
      />
    );
  }

  const experience = [
    {
      id: "exp-0",
      title: "Backend Engineer",
      company: "Pontis",
      start_date: "2022-01",
      dates: "2022 - Present",
      description: "Builds APIs. Built a FastAPI service handling 2M requests/day. Wrote tests.",
    },
  ];

  it("shows each line separately, marks the changed one and badges the section until it fades", () => {
    const view = mount(profileElement(null, experience));
    view.rerender(
      profileElement(
        {
          sections: ["profile-work-experience"],
          highlights: [{ text: "Built a FastAPI service handling 2M requests/day", match: "line" }],
          durationMs: 8000,
          requestId: "r1",
        },
        experience,
      ),
    );
    const lines = Array.from(view.container.querySelectorAll('[data-testid="experience-lines"] li'));
    expect(lines.map((line) => line.textContent)).toEqual([
      "Builds APIs.",
      "Built a FastAPI service handling 2M requests/day.",
      "Wrote tests.",
    ]);
    expect(lines[1].className).toContain("profile-line--updated");
    expect(lines[0].className).not.toContain("profile-line--updated");
    const section = view.container.querySelector("#profile-work-experience");
    expect(section.className).toContain("profile-section--highlighted");
    expect(section.querySelector('[data-testid="profile-section-updated"]')).not.toBeNull();

    act(() => {
      jest.advanceTimersByTime(7900);
    });
    expect(view.container.querySelector(".profile-line--updated")).not.toBeNull();
    act(() => {
      jest.advanceTimersByTime(200);
    });
    expect(view.container.querySelector(".profile-line--updated")).toBeNull();
    expect(view.container.querySelector('[data-testid="profile-section-updated"]')).toBeNull();
    view.unmount();
  });

  it("marks a renamed company", () => {
    const view = mount(profileElement(null, experience));
    view.rerender(
      profileElement(
        {
          sections: ["profile-work-experience"],
          highlights: [{ text: "Pontis", match: "substring" }],
          requestId: "r2",
        },
        experience,
      ),
    );
    const company = Array.from(view.container.querySelectorAll("p")).find(
      (node) => node.textContent === "Pontis",
    );
    expect(company.className).toContain("profile-line--updated");
    view.unmount();
  });

  it("expands collapsed roles when the edited role is hidden", () => {
    const many = [
      ...["A", "B", "C"].map((name, index) => ({
        id: `exp-${index}`,
        title: `Role ${name}`,
        company: `Co ${name}`,
        start_date: `202${4 - index}-01`,
        end_date: `202${5 - index}-01`,
        description: `Did ${name}.`,
      })),
      {
        id: "exp-old",
        title: "Intern",
        company: "TCS",
        start_date: "2015-01",
        end_date: "2016-01",
        description: "Fixed billing bugs.",
      },
    ];
    const view = mount(profileElement(null, many));
    expect(view.container.textContent).not.toContain("Fixed billing bugs");
    view.rerender(
      profileElement(
        {
          sections: ["profile-work-experience"],
          highlights: [{ text: "Fixed billing bugs", match: "line" }],
          requestId: "r3",
        },
        many,
      ),
    );
    expect(view.container.textContent).toContain("Fixed billing bugs");
    view.unmount();
  });

  const twoRoles = [
    ...experience,
    {
      id: "exp-1",
      title: "Intern",
      company: "TCS",
      start_date: "2020-01",
      end_date: "2021-01",
      description: "Fixed bugs in billing.",
    },
  ];

  it("marks only the edited role's dates for a start date edit, not the summary or other roles", () => {
    const view = mount(profileElement(null, twoRoles));
    view.rerender(
      profileElement(
        {
          sections: ["profile-work-experience"],
          highlights: [
            { text: "", match: "substring", target: { company: "TCS", title: "Intern", field: "start" } },
          ],
          quietSections: ["profile-work-experience"],
          requestId: "r4",
        },
        twoRoles,
      ),
    );
    const marked = Array.from(view.container.querySelectorAll(".profile-line--updated"));
    expect(marked.map((node) => node.dataset.testid)).toEqual(["experience-dates-exp-1"]);
    const section = view.container.querySelector("#profile-work-experience");
    expect(section.className).not.toContain("profile-section--highlighted");
    expect(section.querySelector('[data-testid="profile-section-updated"]')).not.toBeNull();
    const summary = view.container.querySelector("#profile-summary");
    expect(summary.className).not.toContain("profile-section--highlighted");
    expect(summary.querySelector('[data-testid="profile-section-updated"]')).toBeNull();
    view.unmount();
  });

  it("marks a retitled role by its target", () => {
    const view = mount(profileElement(null, twoRoles));
    view.rerender(
      profileElement(
        {
          sections: ["profile-work-experience"],
          highlights: [
            { text: "", match: "substring", target: { company: "Pontis", title: "Backend Engineer", field: "title" } },
          ],
          requestId: "r5",
        },
        twoRoles,
      ),
    );
    const title = Array.from(view.container.querySelectorAll("h4")).find(
      (node) => node.textContent === "Backend Engineer",
    );
    expect(title.className).toContain("profile-line--updated");
    expect(view.container.querySelectorAll(".profile-line--updated")).toHaveLength(1);
    view.unmount();
  });
});

describe("isRoleFieldUpdated", () => {
  const role = { company: "TCS", title: "Intern", projects: [{ title: "Billing" }] };

  it("matches the targeted role and field only", () => {
    const highlights = [{ target: { company: " tcs ", title: "INTERN", field: "start" } }];
    expect(isRoleFieldUpdated(role, ["start", "end"], highlights)).toBe(true);
    expect(isRoleFieldUpdated(role, ["title"], highlights)).toBe(false);
    expect(isRoleFieldUpdated({ ...role, company: "Pontis" }, ["start"], highlights)).toBe(false);
  });

  it("matches a grouped project's title and ignores highlights without a target", () => {
    expect(
      isRoleFieldUpdated(role, ["line"], [{ target: { company: "TCS", title: "Billing", field: "line" } }]),
    ).toBe(true);
    expect(isRoleFieldUpdated(role, ["line"], [{ target: { company: "TCS", title: "Other", field: "line" } }])).toBe(false);
    expect(isRoleFieldUpdated(role, ["start"], [{ text: "Intern" }])).toBe(false);
    expect(isRoleFieldUpdated(role, ["start"])).toBe(false);
  });
});

describe("ChatHub while an edit is running", () => {
  function hub(props) {
    return (
      <ChatHub
        chats={[]}
        inputValue=""
        setInputValue={jest.fn()}
        onSend={jest.fn()}
        onPause={jest.fn()}
        {...props}
      />
    );
  }

  it("shows the live stage and locks the composer without a pause option", () => {
    const view = mount(hub({ sending: true, progressLabel: "Found it: Backend Engineer at Pontis · line 2", pauseLocked: true }));
    expect(view.container.querySelector('[data-testid="chat-progress-label"]').textContent).toBe(
      "Found it: Backend Engineer at Pontis · line 2",
    );
    expect(view.container.querySelector('[data-testid="chat-text-input"]').disabled).toBe(true);
    expect(view.container.querySelector('[data-testid="chat-pause-btn"]')).toBeNull();
    expect(view.container.querySelector('[data-testid="chat-busy-btn"]').disabled).toBe(true);
    expect(view.container.querySelector('[data-testid="chat-send-btn"]')).toBeNull();
    view.unmount();
  });

  it("falls back to the generic text and allows pausing before any edit starts", () => {
    const view = mount(hub({ sending: true }));
    expect(view.container.querySelector('[data-testid="chat-progress-label"]').textContent).toBe(
      "Eve is working on it…",
    );
    expect(view.container.querySelector('[data-testid="chat-pause-btn"]')).not.toBeNull();
    view.unmount();
  });
});

describe("UndoOptionsCard", () => {
  const UNDO = {
    status: "undo_options",
    undo_options: [
      { id: "a", label: "Workflow Developer at Viral Bug · title", before: "AI Automation Engineer", after: "Workflow Developer", selected: true, exact: true },
      { id: "b", label: "Role removed", before: "Intern at TCS", after: null, selected: false, exact: false },
    ],
  };

  it("pre-ticks the edits the candidate named and undoes only the ticked ones", async () => {
    const onUndo = jest.fn().mockResolvedValue(true);
    const view = mount(<UndoOptionsCard edit={UNDO} onUndo={onUndo} />);
    const boxes = view.container.querySelectorAll('[data-testid="undo-option-checkbox"]');
    expect(boxes).toHaveLength(2);
    expect(boxes[0].checked).toBe(true);
    expect(boxes[1].checked).toBe(false);
    expect(view.container.textContent).toContain("Back to: AI Automation Engineer");
    expect(view.container.textContent).toContain("Restored from your resume");
    act(() => boxes[1].click());
    expect(view.container.querySelector('[data-testid="undo-submit"]').textContent).toBe("Undo 2 changes");
    await act(async () => {
      view.container.querySelector('[data-testid="undo-submit"]').click();
    });
    expect(onUndo).toHaveBeenCalledWith(["a", "b"]);
    expect(view.container.querySelector('[data-testid="undo-submit"]')).toBeNull();
    expect(view.container.textContent).toContain("Undone");
    view.unmount();
  });

  it("cannot be submitted with nothing ticked, and can retry after a failure", async () => {
    const onUndo = jest.fn().mockResolvedValue(false);
    const view = mount(<UndoOptionsCard edit={UNDO} onUndo={onUndo} />);
    const first = view.container.querySelector('[data-testid="undo-option-checkbox"]');
    act(() => first.click());
    const submit = view.container.querySelector('[data-testid="undo-submit"]');
    expect(submit.disabled).toBe(true);
    act(() => first.click());
    await act(async () => submit.click());
    expect(onUndo).toHaveBeenCalledWith(["a"]);
    expect(view.container.querySelector('[data-testid="undo-submit"]').disabled).toBe(false);
    view.unmount();
  });

  it("is shown under Eve's reply instead of the edit card", () => {
    const view = mount(
      <ChatHub
        chats={[{ id: "m1", sender: "eve", content: "Tick what to undo.", profileEdit: UNDO }]}
        inputValue=""
        setInputValue={() => {}}
        onSend={() => {}}
        onUndoProfileEdits={() => Promise.resolve(true)}
      />,
    );
    expect(view.container.querySelector('[data-testid="undo-options-card"]')).not.toBeNull();
    expect(view.container.querySelector('[data-testid="profile-edit-card"]')).toBeNull();
    view.unmount();
  });

  it("labels an undo confirmation as changes undone", () => {
    const view = mount(<ProfileEditCard edit={{ ...EDIT, undone: true }} />);
    expect(view.container.textContent).toContain("Changes undone");
    view.unmount();
  });
});
