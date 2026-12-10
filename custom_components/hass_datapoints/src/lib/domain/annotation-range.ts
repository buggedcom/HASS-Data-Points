/**
 * Helpers for time-range notes created from the annotation dialog.
 */

const MAX_TAGS = 32;
const MAX_TAG_LENGTH = 64;

/**
 * Split a comma-separated tag field into clean tags: trimmed, empties dropped,
 * de-duplicated case-insensitively (first spelling wins), capped to the limits
 * the backend accepts.
 */
export function parseTagsInput(value: string): string[] {
  const tags: string[] = [];
  const seen = new Set<string>();
  for (const raw of value.split(",")) {
    const tag = raw.trim().slice(0, MAX_TAG_LENGTH);
    const key = tag.toLocaleLowerCase();
    if (!tag || seen.has(key)) {
      continue;
    }
    seen.add(key);
    tags.push(tag);
    if (tags.length >= MAX_TAGS) {
      break;
    }
  }
  return tags;
}

/**
 * Return ISO start/end strings for a note from two `datetime-local` values.
 * The end is omitted when blank, unparseable or equal to the start; the two
 * are swapped when the end comes first so the range always runs forward.
 */
export function resolveRangeDates(
  startValue: string,
  endValue: string
): { date?: string; end_date?: string } {
  const start = parseLocalDateTime(startValue);
  const end = parseLocalDateTime(endValue);
  if (!start) {
    return end ? { end_date: end.toISOString() } : {};
  }
  // A range needs some length: the dialog works in whole minutes, so a short
  // Shift-drag can give the same start and end, which is just a point.
  if (!end || end.getTime() === start.getTime()) {
    return { date: start.toISOString() };
  }
  const [first, second] =
    end.getTime() < start.getTime() ? [end, start] : [start, end];
  return { date: first.toISOString(), end_date: second.toISOString() };
}

function parseLocalDateTime(value: string): Nullable<Date> {
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const parsed = new Date(trimmed);
  return Number.isFinite(parsed.getTime()) ? parsed : null;
}
