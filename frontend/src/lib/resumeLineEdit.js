// Turn a candidate's edit of one line of their rendered resume into the
// smallest change the server can apply to the original document.
//
// A line can mix the candidate's original words with words added for this
// job (for example "Python, Redis, Kubernetes" after "Kubernetes" was added).
// The edit is routed to whichever part it touches:
//   - original words  -> a `replace_text` of just that original phrase
//   - added words     -> an update of that (unsaved) change, or a
//                        `replace_text` inside it once it is saved
//   - both at once    -> refused, so neither part is silently mangled.

const SEPARATORS = /^[\s,;|•·/]+|[\s,;|•·/]+$/g;

const tidy = (value) => String(value ?? "").replace(/\s+/g, " ").trim();

function changedSpan(before, after) {
  let start = 0;
  while (start < before.length && start < after.length && before[start] === after[start]) start += 1;
  let end = 0;
  while (
    end < before.length - start
    && end < after.length - start
    && before[before.length - 1 - end] === after[after.length - 1 - end]
  ) end += 1;
  return { start, oldEnd: before.length - end };
}

// Where each added change sits inside the line: [start, end) in `line`.
function addedSegments(line, marks) {
  const segments = [];
  for (const mark of marks) {
    const content = tidy(mark.content);
    if (!content) continue;
    if (content.includes(line)) {
      segments.push({ mark, start: 0, end: line.length, whole: true });
      continue;
    }
    const at = line.indexOf(content);
    if (at >= 0) segments.push({ mark, start: at, end: at + content.length, whole: false });
  }
  return segments.sort((a, b) => a.start - b.start);
}

export function planLineEdit(lineText, newText, marks = []) {
  const line = tidy(lineText);
  const next = tidy(newText);
  if (!next) return { kind: "error", message: "A line cannot be left empty." };
  if (line === next) return { kind: "none" };
  const segments = addedSegments(line, marks);
  if (!marks.length || !segments.length) {
    if (marks.length) {
      return { kind: "error", message: "This line includes words added for this job. Ask Eve to change them, or edit them on their own line." };
    }
    return { kind: "replace", original: line, content: next };
  }
  const { start, oldEnd } = changedSpan(line, next);
  const delta = next.length - line.length;
  const inside = segments.find((segment) => start >= segment.start && oldEnd <= segment.end);
  if (inside) {
    const before = line.slice(inside.start, inside.end);
    const after = next.slice(inside.start, inside.end + delta);
    const content = tidy(inside.mark.content);
    if (inside.mark.saved) return { kind: "replace", original: before, content: tidy(after) };
    const updated = inside.whole ? content.replace(before, tidy(after)) : tidy(after);
    return { kind: "update", changeId: inside.mark.change_id, content: tidy(updated) };
  }
  if (segments.some((segment) => start < segment.end && oldEnd > segment.start)) {
    return { kind: "error", message: "Edit your original words and the words added for this job separately." };
  }
  // The edit is in the candidate's own words: rewrite just that phrase.
  const left = Math.max(0, ...segments.filter((s) => s.end <= start).map((s) => s.end));
  const right = Math.min(line.length, ...segments.filter((s) => s.start >= oldEnd).map((s) => s.start));
  const original = line.slice(left, right).replace(SEPARATORS, "");
  const replacement = next.slice(left, right + delta).replace(SEPARATORS, "");
  if (!original || !replacement) return { kind: "error", message: "A line cannot be left empty." };
  return { kind: "replace", original, content: replacement };
}

export default planLineEdit;
