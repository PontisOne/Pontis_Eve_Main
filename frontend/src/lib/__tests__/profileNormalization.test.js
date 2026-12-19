import {
  calculateExperienceYears,
  formatExperienceDuration,
  formatEducationDateRange,
  mergeProfilesForDisplay,
  normalizeProfileForDisplay,
} from "../profileNormalization";

describe("normalizeProfileForDisplay experience ordering", () => {
  it("prefers canonical work_experience when both fields exist", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [{ title: "Old role", company: "Old company" }],
      work_experience: [
        { title: "Old role", company: "Old company" },
        { title: "Digital marketer", company: "Viral Bug", start_date: "2024-08", end_date: "2025-10" },
      ],
    });

    expect(normalized.experience).toHaveLength(2);
    expect(normalized.experience).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ title: "Digital marketer", company: "Viral Bug" }),
      ]),
    );
  });

  it("uses canonical work_experience when it is the only field", () => {
    const normalized = normalizeProfileForDisplay({
      work_experience: [{ title: "Digital marketer", company: "Viral Bug" }],
    });

    expect(normalized.experience).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ title: "Digital marketer", company: "Viral Bug" }),
      ]),
    );
  });

  it("falls back to legacy experience when work_experience is absent", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [{ title: "Legacy role", company: "Legacy company" }],
    });

    expect(normalized.experience).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ title: "Legacy role", company: "Legacy company" }),
      ]),
    );
  });

  it("does not fall back to legacy experience when canonical work_experience is empty", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [{ title: "Stale role", company: "Stale company" }],
      work_experience: [],
    });

    expect(normalized.experience).toEqual([]);
  });

  it("puts the present job before the previous job", () => {
    const profile = {
      experience: [
        {
          id: "exp-1",
          company: "Deepija Telecom Private Limited",
          title: "Senior Engineer",
          dates: "01-11-2023 — 09-10-2024",
        },
        {
          id: "exp-2",
          company: "Viral Bug",
          title: "Co-Founder",
          dates: "2024 — Present",
        },
      ],
    };

    const normalized = normalizeProfileForDisplay(profile);

    expect(normalized.experience.map((exp) => exp.company)).toEqual([
      "Viral Bug",
      "Deepija Telecom Private Limited",
    ]);
  });

  it("sorts multiple historical jobs from newest to oldest", () => {
    const profile = {
      experience: [
        {
          id: "exp-1",
          company: "Older Co",
          title: "Analyst",
          dates: "2019 — 2021",
        },
        {
          id: "exp-2",
          company: "Newest Co",
          title: "Lead",
          dates: "2024 — 2025",
        },
        {
          id: "exp-3",
          company: "Middle Co",
          title: "Senior Analyst",
          dates: "2022 — 2023",
        },
      ],
    };

    const normalized = normalizeProfileForDisplay(profile);

    expect(normalized.experience.map((exp) => exp.company)).toEqual([
      "Newest Co",
      "Middle Co",
      "Older Co",
    ]);
  });

  it("orders chat-added work by start date without changing date formatting", () => {
    const profile = {
      experience: [
        {
          company: "Deepija Telecom Private Limited",
          title: "Software Engineer",
          start_date: "Nov 2023",
          end_date: "Oct 2024",
        },
        {
          company: "Pontis",
          title: "Backend Developer",
          start_date: "December 2022",
          end_date: "2023-10",
        },
      ],
    };

    const normalized = normalizeProfileForDisplay(profile);

    expect(normalized.experience.map((exp) => exp.company)).toEqual([
      "Deepija Telecom Private Limited",
      "Pontis",
    ]);
    expect(normalized.experience.map((exp) => exp.dates)).toEqual([
      "Nov 2023 – Oct 2024",
      "Dec 2022 – Oct 2023",
    ]);
  });

  it("keeps Present first and places newer additions above historical roles", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [
        { company: "Old Co", title: "Engineer", start_date: "2019", end_date: "2021" },
        { company: "Current Co", title: "Lead", start_date: "2024", end_date: "Present" },
        { company: "New Co", title: "Senior Engineer", start_date: "2022-06", end_date: "2023-10" },
      ],
    });

    expect(normalized.experience.map((exp) => exp.company)).toEqual([
      "Current Co",
      "New Co",
      "Old Co",
    ]);
  });

  it("treats missing or blank end dates as the most recent experience", () => {
    const profile = {
      experience: [
        {
          id: "exp-1",
          company: "Current Co",
          title: "Founder",
          start_date: "2024-01-01",
          end_date: "",
          dates: "2024",
        },
        {
          id: "exp-2",
          company: "Previous Co",
          title: "Engineer",
          dates: "2022 — 2023",
        },
      ],
    };

    const normalized = normalizeProfileForDisplay(profile);

    expect(normalized.experience.map((exp) => exp.company)).toEqual([
      "Current Co",
      "Previous Co",
    ]);
  });

  it("normalizes hyphen, en dash, em dash, and corrupted dash date ranges", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [
        { title: "Hyphen", company: "A", dates: "Jan 2020 - Mar 2021" },
        { title: "En dash", company: "B", dates: "Jan 2020 – Mar 2021" },
        { title: "Em dash", company: "C", dates: "Jan 2020 — Mar 2021" },
        { title: "Corrupted", company: "D", dates: "Jan 2020 \u0393\u00c7\u00f4 Mar 2021" },
        {
          title: "Corrupted em dash",
          company: "E",
          dates: "Jan 2020 \u00c3\u00a2\u00e2\u201a\u00ac\u00e2\u20ac\u2020\u009D Mar 2021",
        },
      ],
    });

    expect(normalized.experience.map((entry) => entry.dates)).toEqual([
      "Jan 2020 – Mar 2021",
      "Jan 2020 – Mar 2021",
      "Jan 2020 – Mar 2021",
      "Jan 2020 – Mar 2021",
      "Jan 2020 – Mar 2021",
    ]);

    const [hyphen, enDash, emDash, corrupted] = normalized.experience.map((entry) => entry.dates);
    expect([...hyphen].map((character) => character.codePointAt(0))).toContain(0x2013);
    expect([...enDash].map((character) => character.codePointAt(0))).toContain(0x2013);
    expect([...emDash].map((character) => character.codePointAt(0))).toContain(0x2013);
    expect([...corrupted].map((character) => character.codePointAt(0))).toContain(0x2013);
    expect(normalized.experience.some((entry) => entry.dates.includes("\u0393\u00c7"))).toBe(false);

    const educationDates = formatEducationDateRange({
      start_date: "2020-01-01",
      end_date: "2021-03-01",
    });
    expect(educationDates).toBe("01-20 — 03-21");
    expect([...educationDates].map((character) => character.codePointAt(0))).toContain(0x2014);

    const corruptedEducationDates = formatEducationDateRange({
      dates: "2020 \u00c3\u00a2\u00e2\u201a\u00ac\u00e2\u20ac\u2020\u009D 2021",
    });
    expect(corruptedEducationDates).toBe("2020 — 2021");
    expect([...corruptedEducationDates].map((character) => character.codePointAt(0))).toContain(0x2014);
  });

  it("deduplicates the same role and company using normalized values while keeping the most complete entry", () => {
    const profile = {
      experience: [
        {
          id: "exp-1",
          title: "Senior Engineer ",
          company: " Acme Corp",
          dates: "2024 - Present",
          description: "Built core services.",
        },
        {
          id: "exp-2",
          title: " senior engineer",
          company: "acme corp ",
          dates: "2024 - Present",
          description: "",
          location: "Remote",
          summary: "Led platform work.",
        },
      ],
    };

    const normalized = normalizeProfileForDisplay(profile);

    expect(normalized.experience).toHaveLength(1);
    expect(normalized.experience[0]).toMatchObject({
      title: "senior engineer",
      company: "acme corp",
      description: "Built core services.",
      location: "Remote",
      summary: "Led platform work.",
    });
  });

  it.skip("formats start and end dates as year-only from all supported date formats", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [
        {
          company: "January Co",
          title: "Engineer",
          start_date: "January 2026",
          end_date: "Present",
        },
        {
          company: "Jan Co",
          title: "Engineer",
          start_date: "Jan 2026",
          end_date: "Present",
        },
        {
          company: "Iso Co",
          title: "Engineer",
          start_date: "2026-01-01",
          end_date: "Present",
        },
        {
          company: "Dash Co",
          title: "Engineer",
          start_date: "01-01-2026",
          end_date: "Present",
        },
      ],
    });

    expect(normalized.experience.map((exp) => exp.dates)).toEqual([
      "2026 — Present",
      "2026 — Present",
      "2026 — Present",
      "2026 — Present",
    ]);
  });

  it.skip("displays year-month dates as year only in the profile panel", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [
        {
          company: "Acme",
          title: "Engineer",
          start_date: "2018-01",
          end_date: "2022-12",
        },
        {
          company: "Beta",
          title: "Lead",
          start_date: "2023-11",
          end_date: "Present",
        },
      ],
    });

    expect(normalized.experience.map((exp) => exp.dates)).toEqual([
      "2023 — Present",
      "2018 — 2022",
    ]);
  });

  it("formats ISO education dates as MM-YY", () => {
    const normalized = normalizeProfileForDisplay({
      education: [
        {
          degree: "B.Sc CS",
          institution: "MIT",
          start_date: "2014-09",
          end_date: "2018-06",
        },
      ],
      experience: [],
    });

    expect(normalized.education[0].dates).toBe("09-14 — 06-18");
  });
  it("formats education dates at month precision without fabricating missing months", () => {
    const normalized = normalizeProfileForDisplay({
      education: [
        { degree: "B.Sc", institution: "MIT", start_date: "2020-01-15", end_date: "2024-05" },
        { degree: "Intermediate", institution: "Central College", start_date: "2018", end_date: "2020" },
        { degree: "SSC", institution: "High School", start_date: "invalid", end_date: "2017" },
        { degree: "Invalid date", institution: "High School", end_date: "2024-02-30" },
        { degree: "Current course", institution: "University", startDate: "Aug 2025", endDate: "ongoing" },
      ],
    });

    expect(normalized.education.map((entry) => entry.dates)).toEqual([
      expect.stringMatching(/01-20.*05-24/),
      expect.stringMatching(/2018.*2020/),
      "2017",
      "",
      expect.stringMatching(/08-25.*Present/),
    ]);
  });
});

describe("calculateExperienceYears", () => {
  beforeAll(() => {
    jest.useFakeTimers();
    jest.setSystemTime(new Date("2026-08-25T00:00:00Z"));
  });

  afterAll(() => {
    jest.useRealTimers();
  });

  it("counts historical and present employment periods from month-name ranges", () => {
    const years = calculateExperienceYears([
      { company: "Deepija Telecom", title: "Engineer", dates: "01-11-2023 \u00e2\u20ac\u201d 09-10-2024" },
      { company: "Viral Bug", title: "Engineer", dates: "Aug 2025 - Present" },
    ]);

    expect(years).toBeCloseTo(2.08, 2);
  });

  it("sums multiple non-overlapping jobs", () => {
    const years = calculateExperienceYears([
      { start_date: "2018-01-01", end_date: "2019-01-01" },
      { start_date: "2020-01-01", end_date: "2021-01-01" },
      { start_date: "2022-01-01", end_date: "2023-01-01" },
    ]);

    expect(years).toBeCloseTo(3.0, 2);
  });

  it("merges overlapping jobs without double counting", () => {
    const years = calculateExperienceYears([
      { start_date: "2020-01-01", end_date: "2021-01-01" },
      { start_date: "2020-06-01", end_date: "2022-01-01" },
      { start_date: "2021-12-01", end_date: "2023-01-01" },
    ]);

    expect(years).toBeCloseTo(3.0, 2);
  });

  it("counts present employment through today", () => {
    const years = calculateExperienceYears([
      { start_date: "2025-08-01", end_date: "Present" },
    ]);

    expect(years).toBeCloseTo(1.08, 2);
  });

  it("uses the updated start date when calculating total experience", () => {
    const years = calculateExperienceYears([
      { company: "Viral Bug", title: "Python Developer", start_date: "January 2026", end_date: "Present" },
    ]);

    expect(years).toBeCloseTo(0.67, 1);
  });

  it("handles missing or invalid dates safely", () => {
    const years = calculateExperienceYears([
      { start_date: "not-a-date", end_date: "also-bad" },
      { dates: "??" },
    ]);

    expect(years).toBe(0);
  });

  it("ignores the stored experience_years value when work history exists", () => {
    const normalized = normalizeProfileForDisplay({
      experience_years: 0.6,
      experience: [
        { company: "Deepija Telecom", title: "Engineer", start_date: "2023-11", end_date: "2024-10" },
        { company: "Viral Bug", title: "Engineer", start_date: "2025-08", end_date: "Present" },
      { company: "Deepija Telecom", title: "Engineer", dates: "01-11-2023 \u00e2\u20ac\u201d 09-10-2024" },
        { company: "Viral Bug", title: "Engineer", dates: "Aug 2025 - Present" },
      ],
    });

    expect(normalized.calculatedExperienceYears).toBeCloseTo(2.08, 2);
    expect(normalized.experience_years).toBeCloseTo(2.08, 2);
  });
});

describe("work experience dashboard normalization", () => {
  it("normalizes Python Developer dates and removes a repeated description", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [{
        company: "Acme",
        title: "Python Developer",
        start_date: "2024-01-15",
        end_date: "2025-03-20",
        description: "Built Python APIs with FastAPI Built Python APIs with FastAPI",
      }],
    });

    expect(normalized.experience[0]).toMatchObject({
      start_date: "Jan 2024",
      end_date: "Mar 2025",
      dates: "Jan 2024 – Mar 2025",
      description: "Built Python APIs with FastAPI",
    });
    expect(formatExperienceDuration(normalized.experience_years)).toBe("1 year 3 months");
  });

  it("deduplicates identical same-employer entries and repeated description boilerplate", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [
        {
          id: "dpj-primary",
          company: "DPJ Telecom",
          title: "Software Engineer",
          start_date: "2024-06",
          end_date: "2025-05",
          description: "Software engineer. Software engineer at DPJ Telecom. Built internal tools. Built internal tools.",
        },
        {
          id: "dpj-copy",
          company: "dpj telecom",
          title: "software engineer",
          dates: "Jun 2024 - May 2025",
          description: "Built internal tools.",
        },
        {
          id: "viral-bug",
          company: "Viral Bug",
          title: "Software Engineer",
          start_date: "2025-06",
          end_date: "Present",
        },
      ],
    });

    expect(normalized.experience).toHaveLength(2);
    expect(normalized.experience.find((entry) => entry.company.toLowerCase() === "dpj telecom")).toMatchObject({
      dates: "Jun 2024 – May 2025",
      description: "Built internal tools.",
    });
    expect(normalized.experience.map((entry) => entry.company)).toContain("Viral Bug");
  });

  it("uses dated work history, including Present, instead of stale experience_years", () => {
    const normalized = normalizeProfileForDisplay({
      experience_years: 0.6,
      experience: [{ company: "Viral Bug", title: "Engineer", start_date: "2025-08", end_date: "Present" }],
    });

    expect(normalized.experience_years).toBeCloseTo(normalized.calculatedExperienceYears, 8);
    expect(normalized.experience_years).not.toBe(0.6);
  });

  it("renders current and historic work dates as MMM YYYY", () => {
    const normalized = normalizeProfileForDisplay({
      experience: [
        { company: "Viral Bug", title: "Engineer", start_date: "2025-06", end_date: "Present" },
        { company: "DPJ Telecom", title: "Engineer", start_date: "2024-06", end_date: "2025-05" },
      ],
    });

    expect(normalized.experience.map((entry) => entry.dates)).toEqual([
      "Jun 2025 – Present",
      "Jun 2024 – May 2025",
    ]);
  });
});

describe("mergeProfilesForDisplay", () => {
  it("preserves relocation when it is supplied by the voice profile", () => {
    const merged = mergeProfilesForDisplay(
      { willing_to_relocate: undefined },
      { willing_to_relocate: false },
    );

    expect(merged.willing_to_relocate).toBe(false);
  });

  it("merges resume and voice data without dropping resume content", () => {
    const merged = mergeProfilesForDisplay(
      {
        name: "Suram Test",
        headline: "Product Manager",
        keySkills: ["Product", "Strategy"],
        certifications: ["AWS Certified Solutions Architect - Associate"],
        experience: [
          {
            id: "exp-resume",
            title: "Product Manager",
            company: "ResumeCo",
      dates: "2021 \u00e2\u20ac\u201d 2023",
            description: "Owned roadmap.",
          },
        ],
      },
      {
        keySkills: ["Strategy", "Leadership"],
        certifications: ["AWS Certified Solutions Architect Associate"],
        experience: [
          {
            id: "exp-voice",
            title: "Senior Product Manager",
            company: "VoiceCo",
            start_date: "2024-01-01",
            end_date: "Present",
            description: "Led platform expansion.",
          },
        ],
      }
    );

    expect(merged.keySkills).toEqual(["Product", "Strategy", "Leadership"]);
    expect(merged.certifications).toEqual(["AWS Certified Solutions Architect - Associate"]);
    expect(merged.experience).toHaveLength(2);
    expect(merged.experience.map((exp) => exp.company)).toEqual(["VoiceCo", "ResumeCo"]);
    expect(merged.name).toBe("Suram Test");
    expect(merged.headline).toBe("Product Manager");
  });

  it("deduplicates duplicate skills, certifications, and experience entries", () => {
    const merged = mergeProfilesForDisplay(
      {
        keySkills: ["Python", "Docker", "Python"],
        certifications: ["AWS Certified Solutions Architect - Associate"],
        experience: [
          {
            id: "exp-1",
            title: "Engineer",
            company: "Acme",
      dates: "2024 \u00e2\u20ac\u201d Present",
            description: "Built services.",
          },
        ],
      },
      {
        keySkills: ["docker", "Kubernetes"],
        certifications: [
          "aws certified solutions architect associate",
          "AWS Certified Solutions Architect - Associate",
        ],
        experience: [
          {
            id: "exp-2",
            title: "Engineer ",
            company: " Acme ",
            start_date: "2024-01-01",
            end_date: "Present",
            description: "",
            location: "Remote",
          },
        ],
      }
    );

    expect(merged.keySkills).toEqual(["Python", "Docker", "Kubernetes"]);
    expect(merged.certifications).toEqual(["AWS Certified Solutions Architect - Associate"]);
    expect(merged.experience).toHaveLength(1);
    expect(merged.experience[0]).toMatchObject({
      title: "Engineer",
      company: "Acme",
      location: "Remote",
      description: "Built services.",
    });
  });

  it("enriches existing experience instead of appending duplicate present roles", () => {
    const merged = mergeProfilesForDisplay(
      {
        experience: [
          {
            id: "resume-exp",
            title: "Backend Developer",
            company: "Acme",
            start_date: "2022-01-01",
            end_date: "Present",
            description: "Built APIs.",
          },
        ],
        education: [
          {
            degree: "B.Sc CS",
            institution: "MIT",
            start_date: "2012",
            end_date: "2016",
          },
        ],
        keySkills: ["Python"],
      },
      {
        experience: [
          {
            id: "voice-exp",
            title: "Python Backend Developer",
            company: "Acme",
            description: "Added FastAPI endpoints.",
          },
        ],
        education: [
          {
            degree: "B.Sc CS",
            institution: "MIT",
            location: "Cambridge",
          },
          {
            degree: "M.Sc CS",
            institution: "Stanford",
          },
        ],
        keySkills: ["Docker"],
      }
    );

    expect(merged.experience).toHaveLength(1);
    expect(merged.experience[0]).toMatchObject({
      title: "Python Backend Developer",
      company: "Acme",
      start_date: "Jan 2022",
      end_date: "Present",
    });
    expect(merged.experience[0].description).toContain("Built APIs");
    expect(merged.experience[0].description).toContain("Added FastAPI endpoints");
    expect(merged.education).toHaveLength(2);
    expect(merged.education[0]).toMatchObject({
      degree: "B.Sc CS",
      institution: "MIT",
      start_date: "2012",
      end_date: "2016",
      location: "Cambridge",
    });
    expect(merged.keySkills).toEqual(["Python", "Docker"]);
  });

  it("does not synthesize Present - Present when a valid start date is missing", () => {
    const merged = mergeProfilesForDisplay(
      {
        experience: [
          {
            id: "resume-exp",
            title: "Backend Developer",
            company: "Acme",
            end_date: "Present",
          },
        ],
      },
      {
        experience: [
          {
            id: "voice-exp",
            title: "Python Backend Developer",
            company: "Acme",
            end_date: "Present",
            description: "Built APIs.",
          },
        ],
      }
    );

    expect(merged.experience).toHaveLength(1);
    expect(merged.experience[0].end_date).toBe("Present");
    expect(merged.experience[0].dates).not.toBe("Present \u00e2\u20ac\u201d Present");
    expect(merged.experience[0].dates).not.toBe("Present - Present");
  });

  it("is idempotent when the same voice intake data is merged twice", () => {
    const resume = {
      keySkills: ["Python"],
      certifications: ["AWS Certified Solutions Architect - Associate"],
      experience: [
        {
          title: "Backend Developer",
          company: "Acme",
          start_date: "2022-01-01",
          end_date: "Present",
        },
      ],
      education: [
        {
          degree: "B.Sc CS",
          institution: "MIT",
        },
      ],
    };
    const voice = {
      keySkills: ["Docker", "Python"],
      certifications: ["aws certified solutions architect associate"],
      experience: [
        {
          title: "Python Backend Developer",
          company: "Acme",
          description: "Built APIs.",
        },
      ],
      education: [
        {
          degree: "B.Sc CS",
          institution: "MIT",
        },
      ],
    };

    const once = mergeProfilesForDisplay(resume, voice);
    const twice = mergeProfilesForDisplay(once, voice);

    expect(twice).toEqual(once);
  });

  it("keeps existing profile values and does not duplicate already-known updates", () => {
    const base = {
      name: "Test Candidate",
      headline: "Product Manager",
      keySkills: ["Product", "Strategy"],
      preferred_roles: ["Product Manager"],
      additional_information: "Enjoys building products",
    };
    const updates = {
      keySkills: ["Product", "React"],
      preferred_roles: ["Product Manager", "Senior Product Manager"],
      additional_information: "Enjoys building products",
    };

    const merged = mergeProfilesForDisplay(base, updates);

    expect(merged.name).toBe("Test Candidate");
    expect(merged.headline).toBe("Product Manager");
    expect(merged.keySkills).toEqual(["Product", "Strategy", "React"]);
    expect(merged.preferred_roles).toEqual(["Product Manager", "Senior Product Manager"]);
    expect(merged.additional_information).toBe("Enjoys building products");
  });
});
