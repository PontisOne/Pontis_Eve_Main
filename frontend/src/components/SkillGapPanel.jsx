import React from "react";

const groups = [
  ["Matched", "matched"],
  ["Missing", "missing"],
  ["Partially matched", "partially_matched"],
  ["Underrepresented", "underrepresented"],
];

export default function SkillGapPanel({ skillGaps = [], confirmations = {}, onConfirm }) {
  return (
    <section className="rounded-xl bg-white p-5 shadow-sm" data-testid="skill-gap-analysis">
      <p className="text-sm font-semibold">Job-specific skill gaps</p>
      {groups.map(([label, classification]) => {
        const items = skillGaps.filter((item) => item.classification === classification);
        return (
          <div key={classification} className="mt-3">
            <p className="text-xs font-semibold uppercase tracking-wide text-[#62578F]">{label}</p>
            {items.length ? (
              <div className="mt-2 space-y-2">
                {items.map((item) => {
                  const confirmation = confirmations[item.skillKey];
                  return (
                    <div key={`${classification}-${item.skill}`} className="rounded-lg bg-slate-50 p-2 text-xs">
                      <div className="flex justify-between gap-2">
                        <span className="font-semibold">{item.skill}</span>
                        <span className="text-slate-500">{item.requirement_type || "job skill"}</span>
                      </div>
                      <p className="mt-1 text-slate-600">{item.explanation}</p>
                      {item.candidate_evidence?.length > 0 && (
                        <p className="mt-1 text-slate-500">Evidence: {item.candidate_evidence.join(", ")}</p>
                      )}
                      {item.requires_candidate_confirmation && (
                        <button
                          type="button"
                          onClick={() => onConfirm(item)}
                          className="mt-2 rounded bg-white px-2 py-1 font-medium ring-1 ring-slate-200"
                        >
                          {confirmation?.status === "confirmed" ? "Confirmed" : "Confirm experience"}
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : (
              <p className="mt-1 text-xs text-slate-500">None identified.</p>
            )}
          </div>
        );
      })}
    </section>
  );
}
