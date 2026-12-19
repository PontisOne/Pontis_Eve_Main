import { act, fireEvent, render, screen } from "@testing-library/react";
import axios from "axios";

import { EARLIER_MATCHES } from "@/constants/testIds";
import EarlierMatches from "../EarlierMatches";

const JOBS = [
  {
    id: "r1",
    job_id: "j1",
    title: "Backend Engineer",
    company: "Acme",
    location: "Pune",
    job_url: "https://jobs.example.com/1",
  },
  { id: "r2", job_id: "j2", title: "Python Developer", company: "Globex", location: null },
];

async function renderMatches(props = {}) {
  let view;
  await act(async () => {
    view = render(<EarlierMatches candidateId="cid-1" refreshKey={0} {...props} />);
  });
  return view;
}

describe("EarlierMatches", () => {
  beforeEach(() => {
    axios.get.mockReset();
  });

  it("stays hidden when there are no earlier matches", async () => {
    axios.get.mockResolvedValue({ data: [] });
    await renderMatches();
    expect(screen.queryByTestId(EARLIER_MATCHES.section)).toBeNull();
    expect(axios.get).toHaveBeenCalledWith(
      expect.stringContaining("/candidate/cid-1/earlier-jobs"),
      { __eveSilentError: true },
    );
  });

  it("stays hidden when the request fails", async () => {
    axios.get.mockRejectedValue(new Error("offline"));
    await renderMatches();
    expect(screen.queryByTestId(EARLIER_MATCHES.section)).toBeNull();
  });

  it("does not ask before a candidate is known", async () => {
    await renderMatches({ candidateId: null });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("opens a collapsed list of earlier matches", async () => {
    axios.get.mockResolvedValue({ data: JOBS });
    await renderMatches();
    const toggle = screen.getByTestId(EARLIER_MATCHES.toggle);
    expect(toggle.textContent).toContain("Earlier matches (2)");
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByTestId(EARLIER_MATCHES.list)).toBeNull();

    fireEvent.click(toggle);
    const items = screen.getAllByTestId(EARLIER_MATCHES.item);
    expect(items).toHaveLength(2);
    expect(items[0].textContent).toContain("Acme Pune");
    expect(items[0].textContent).not.toContain("·");
    expect(items[1].textContent).toContain("Globex");
    expect(items[1].textContent).not.toContain("null");
    expect(screen.getByRole("link", { name: /view/i }).getAttribute("href")).toBe(
      "https://jobs.example.com/1",
    );

    fireEvent.click(toggle);
    expect(screen.queryByTestId(EARLIER_MATCHES.list)).toBeNull();
  });

  it("reloads when the jobs list reloads", async () => {
    axios.get.mockResolvedValue({ data: [] });
    const { rerender } = await renderMatches();
    axios.get.mockResolvedValue({ data: JOBS });
    await act(async () => {
      rerender(<EarlierMatches candidateId="cid-1" refreshKey={1} />);
    });
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId(EARLIER_MATCHES.toggle).textContent).toContain("(2)");
  });

  it("ignores a non-list response", async () => {
    axios.get.mockResolvedValue({ data: { detail: "nope" } });
    await renderMatches();
    expect(screen.queryByTestId(EARLIER_MATCHES.section)).toBeNull();
  });
});
