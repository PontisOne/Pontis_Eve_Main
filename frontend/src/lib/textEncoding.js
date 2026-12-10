const MOJIBAKE_REPLACEMENTS = [
  ["â€™", "'"],
  ["â€œ", '"'],
  ["â€\u009d", '"'],
  ["â€\u009c", '"'],
  ["â€“", "-"],
  ["â€”", "—"],
  ["â€¦", "…"],
  ["â€¢", "•"],
];

/**
 * Repairs common UTF-8 text that was incorrectly decoded as Latin-1/Windows-1252.
 * Chat content can come from persisted history or external model responses, so
 * the UI applies this final defensive normalization before rendering it.
 */
export function repairMojibake(value) {
  if (typeof value !== "string") return value;

  return MOJIBAKE_REPLACEMENTS.reduce(
    (text, [source, replacement]) => text.split(source).join(replacement),
    value,
  );
}
