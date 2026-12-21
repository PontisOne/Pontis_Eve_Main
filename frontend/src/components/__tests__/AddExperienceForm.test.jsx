import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import AddExperienceForm from "../AddExperienceForm";

describe("AddExperienceForm", () => {
  it("asks for an explanation after the server finds an overlap", async () => {
    const onSave = vi.fn().mockRejectedValueOnce({
      response: { status: 409, data: { detail: {
        code: "EXPERIENCE_DATE_OVERLAP", message: "Explain the overlap.",
        overlapping_roles: ["Engineer at Acme (Jan 2022 - Mar 2024)"],
      } } },
    }).mockResolvedValueOnce({});
    render(<AddExperienceForm onClose={vi.fn()} onSave={onSave} />);
    fireEvent.change(screen.getByLabelText("Job title"), { target: { value: "Developer" } });
    fireEvent.change(screen.getByLabelText("Company"), { target: { value: "Beta" } });
    fireEvent.change(screen.getByLabelText("Start month"), { target: { value: "2023-01" } });
    fireEvent.change(screen.getByLabelText("End month (leave blank if current)"), { target: { value: "2023-12" } });
    fireEvent.change(screen.getByLabelText("Responsibilities and achievements"), { target: { value: "Built customer APIs." } });
    fireEvent.click(screen.getByRole("button", { name: "Add experience" }));
    expect(await screen.findByText("Engineer at Acme (Jan 2022 - Mar 2024)")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Were these roles concurrent, or should a date be corrected?"), { target: { value: "The roles were part time and concurrent." } });
    fireEvent.click(screen.getByRole("button", { name: "Add experience" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(2));
    expect(onSave.mock.calls[1][0].overlap_explanation).toBe("The roles were part time and concurrent.");
  });
});
