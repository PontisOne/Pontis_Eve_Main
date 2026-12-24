import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import Recruiter from "../Recruiter";

const job = (index, extra = {}) => ({
  id: `job-${index}`, title: `Role ${index}`, company_name: "Acme", skills_required: ["Python"],
  job_status: "active", is_own: false, job_url: `https://ats.example/${index}`,
  eve_url: `https://eve.example/?job_id=job-${index}`, ...extra,
});
const reply = (body, ok = true) => Promise.resolve({ ok, json: () => Promise.resolve(body) });
const range = (from, to) => Array.from({ length: to - from }, (_, i) => job(from + i));

describe("Recruiter jobs list", () => {
  let failMore;
  let ownUrl;
  beforeEach(() => {
    failMore = false;
    ownUrl = "https://acme.example/careers/0";
    vi.stubGlobal("fetch", vi.fn((url, options) => {
      if (url.endsWith("/recruiter/session")) return reply({ authorized: true });
      if (options?.method === "DELETE") return reply({ deleted: true });
      if (options?.method === "POST" || options?.method === "PATCH")
        return reply({ id: "job-0", job_url: JSON.parse(options.body).job_url });
      if (url.includes("cursor=")) {
        if (failMore) return reply({}, false);
        return url.endsWith("cursor=a%7Cb")
          ? reply({ jobs: range(10, 20), total: 23, next_cursor: "c" })
          : reply({ jobs: range(20, 23), total: 23, next_cursor: null });
      }
      const own = job(0, { is_own: true, job_url: ownUrl });
      return reply({ jobs: [own, ...range(1, 10)], total: 23, next_cursor: "a|b" });
    }));
  });
  afterEach(() => vi.unstubAllGlobals());

  const show = async () => {
    render(<MemoryRouter><Recruiter /></MemoryRouter>);
    await screen.findByText("Role 0");
  };
  const cards = () => screen.getAllByRole("article");

  it("shows ten jobs and adds ten more per click until none are left", async () => {
    await show();
    expect(cards()).toHaveLength(10);
    expect(screen.getByText("Jobs (23)")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(cards()).toHaveLength(20));
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(cards()).toHaveLength(23));
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });

  it("copies an imported job's Eve link, not the company's apply link", async () => {
    const writeText = vi.fn().mockResolvedValue();
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    await show();
    fireEvent.click(screen.getAllByRole("button", { name: "Copy job link" })[1]);
    expect(await screen.findByRole("button", { name: "Link copied" })).toBeTruthy();
    expect(writeText).toHaveBeenCalledWith("https://eve.example/?job_id=job-1");
    expect(screen.queryByText("Edit Job")).toBeNull();
  });

  it("shows the link when the browser blocks copying", async () => {
    vi.stubGlobal("navigator", { clipboard: { writeText: vi.fn().mockRejectedValue(new Error()) } });
    await show();
    fireEvent.click(screen.getAllByRole("button", { name: "Copy job link" })[1]);
    expect((await screen.findByRole("status")).textContent).toContain("https://eve.example/?job_id=job-1");
  });

  it("only lets the portal's own jobs be edited or deleted", async () => {
    await show();
    expect(screen.getAllByRole("button", { name: "Delete" })).toHaveLength(1);
    fireEvent.click(screen.getByText("Role 1"));
    expect(screen.queryByText("Edit Job")).toBeNull();
    fireEvent.click(screen.getByText("Role 0"));
    expect(screen.getByText("Edit Job")).toBeTruthy();
  });

  const saved = (method) => JSON.parse(fetch.mock.calls.find(([, options]) => options?.method === method)[1].body);

  it("requires the job URL for a new job and sends it", async () => {
    await show();
    fireEvent.click(screen.getByRole("button", { name: "+ Create Job" }));
    const input = screen.getByLabelText(/^Job URL/);
    expect(input.required).toBe(true);
    expect(input.type).toBe("url");
    fireEvent.change(input, { target: { value: "https://acme.example/careers/42" } });
    fireEvent.submit(input.form);
    expect((await screen.findByRole("status")).textContent).toBe("Job created.");
    expect(saved("POST").job_url).toBe("https://acme.example/careers/42");
  });

  it("flags an own job without a job URL until one is added", async () => {
    ownUrl = null;
    await show();
    expect(screen.getAllByText(/Job URL missing/)).toHaveLength(1);
    fireEvent.click(screen.getByText("Role 0"));
    const input = screen.getByLabelText(/^Job URL/);
    expect(input.value).toBe("");
    fireEvent.change(input, { target: { value: "https://acme.example/careers/0" } });
    fireEvent.submit(input.form);
    await waitFor(() => expect(screen.queryByText(/Job URL missing/)).toBeNull());
    expect(saved("PATCH").job_url).toBe("https://acme.example/careers/0");
  });

  it("keeps the loaded jobs on screen after a delete", async () => {
    await show();
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(cards()).toHaveLength(20));
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete Permanently" }));
    await waitFor(() => expect(cards()).toHaveLength(19));
    expect(screen.getByText("Jobs (22)")).toBeTruthy();
  });

  it("keeps the list and allows a retry when more jobs fail to load", async () => {
    await show();
    failMore = true;
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    expect((await screen.findByRole("status")).textContent).toContain("Could not load more jobs");
    expect(cards()).toHaveLength(10);
    expect(screen.getByRole("button", { name: "Show more" }).disabled).toBe(false);
  });
});
