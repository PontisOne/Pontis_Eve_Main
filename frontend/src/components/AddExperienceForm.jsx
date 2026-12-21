import React from "react";
import { z } from "zod";

const schema = z.object({
  title: z.string().trim().min(2, "Enter the job title."),
  company: z.string().trim().min(2, "Enter the company."),
  start_date: z.string().regex(/^\d{4}-(0[1-9]|1[0-2])$/, "Choose a start month."),
  end_date: z.string(),
  location: z.string(),
  description: z.string().trim().min(10, "Describe what you did in this role."),
  overlap_explanation: z.string(),
}).refine((value) => !value.end_date || value.end_date >= value.start_date, {
  message: "End month must follow the start month.", path: ["end_date"],
});

const empty = {
  title: "", company: "", start_date: "", end_date: "", location: "",
  description: "", overlap_explanation: "",
};

export default function AddExperienceForm({ onClose, onSave }) {
  const [entry, setEntry] = React.useState(empty);
  const [conflicts, setConflicts] = React.useState([]);
  const [error, setError] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const field = (name) => (event) => {
    const dateChanged = ["start_date", "end_date"].includes(name);
    setEntry((current) => ({ ...current, [name]: event.target.value,
      ...(dateChanged ? { overlap_explanation: "" } : {}) }));
    if (dateChanged) {
      setConflicts([]);
    }
  };
  const submit = async (event) => {
    event.preventDefault();
    const result = schema.safeParse(entry);
    if (!result.success) {
      setError(result.error.issues[0]?.message || "Check the entry.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      await onSave({ ...result.data, end_date: result.data.end_date || null });
      onClose();
    } catch (failure) {
      const detail = failure?.response?.data?.detail;
      if (failure?.response?.status === 409 && detail?.code === "EXPERIENCE_DATE_OVERLAP") {
        setConflicts(Array.isArray(detail.overlapping_roles) ? detail.overlapping_roles : []);
        setError(detail.message);
      } else {
        setError("Could not save this experience. Please try again.");
      }
    } finally {
      setBusy(false);
    }
  };
  const input = "mt-1 w-full rounded-lg border border-black/15 bg-white px-3 py-2 text-sm";
  return (
    <div className="fixed inset-0 z-[90] flex items-center justify-center bg-black/45 p-4" role="presentation">
      <form onSubmit={submit} aria-label="Add work experience" className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-2xl bg-[#FBFBF9] p-6 shadow-xl">
        <h2 className="text-lg font-semibold">Add work experience</h2>
        <p className="mt-1 text-sm text-[#666]">Eve will use this in your living profile and job matching.</p>
        <div className="mt-4 grid gap-3 sm:grid-cols-2">
          <label className="text-sm">Job title<input className={input} value={entry.title} onChange={field("title")} required /></label>
          <label className="text-sm">Company<input className={input} value={entry.company} onChange={field("company")} required /></label>
          <label className="text-sm">Start month<input className={input} type="month" value={entry.start_date} onChange={field("start_date")} required /></label>
          <label className="text-sm">End month (leave blank if current)<input className={input} type="month" value={entry.end_date} onChange={field("end_date")} /></label>
          <label className="text-sm sm:col-span-2">Location<input className={input} value={entry.location} onChange={field("location")} /></label>
          <label className="text-sm sm:col-span-2">Responsibilities and achievements<textarea className={input} rows={4} value={entry.description} onChange={field("description")} required /></label>
        </div>
        {conflicts.length > 0 && <div className="mt-4 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm">
          <p>These dates overlap with saved experience:</p>
          <ul className="mt-1 list-disc pl-5">{conflicts.map((role) => <li key={role}>{role}</li>)}</ul>
          <label className="mt-3 block">Were these roles concurrent, or should a date be corrected?
            <textarea className={input} rows={2} value={entry.overlap_explanation} onChange={field("overlap_explanation")} required />
          </label>
        </div>}
        {error && <p role="alert" className="mt-3 text-sm text-red-700">{error}</p>}
        <div className="mt-5 flex justify-end gap-2">
          <button type="button" onClick={onClose} className="rounded-lg px-4 py-2 text-sm">Cancel</button>
          <button type="submit" disabled={busy} className="rounded-lg bg-[#62578F] px-4 py-2 text-sm text-white disabled:opacity-50">{busy ? "Saving…" : "Add experience"}</button>
        </div>
      </form>
    </div>
  );
}
