import type { MealSlot, Person } from "../../types";

export const SLOTS: MealSlot[] = ["frueh", "mittag", "abend"];

export const SLOT_LABELS: Record<MealSlot, string> = {
  frueh: "Frühstück",
  mittag: "Mittag",
  abend: "Abend",
};

/** Local date as "YYYY-MM-DD" (toISOString would shift it to UTC). */
export const toISO = (date: Date): string => {
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
};

/** "YYYY-MM-DD" as a local date at noon, clear of DST edges. */
export const fromISO = (iso: string): Date => {
  const [year = 1970, month = 1, day = 1] = iso.split("-").map(Number);
  return new Date(year, month - 1, day, 12);
};

export const addDays = (iso: string, days: number): string => {
  const date = fromISO(iso);
  date.setDate(date.getDate() + days);
  return toISO(date);
};

export const today = (): string => toISO(new Date());

/** The Monday of the week `iso` lies in. */
export const mondayOf = (iso: string): string => {
  const weekday = (fromISO(iso).getDay() + 6) % 7; // Monday = 0
  return addDays(iso, -weekday);
};

export const weekDays = (monday: string): string[] =>
  Array.from({ length: 7 }, (_, i) => addDays(monday, i));

/** ISO 8601 week number. */
export const weekNumber = (iso: string): number => {
  const date = fromISO(iso);
  date.setDate(date.getDate() + 3 - ((date.getDay() + 6) % 7)); // Thursday of this week
  const firstThursday = new Date(date.getFullYear(), 0, 4, 12);
  return 1 + Math.round((date.getTime() - firstThursday.getTime()) / 86_400_000 / 7);
};

export const weekdayShort = (iso: string): string =>
  fromISO(iso).toLocaleDateString("de-DE", { weekday: "short" }).replace(".", "");

export const weekdayLong = (iso: string): string =>
  fromISO(iso).toLocaleDateString("de-DE", { weekday: "long" });

export const dayMonth = (iso: string): string =>
  fromISO(iso).toLocaleDateString("de-DE", { day: "numeric", month: "numeric" });

export const rangeLabel = (start: string, end: string): string => {
  const last = fromISO(end).toLocaleDateString("de-DE", {
    day: "numeric",
    month: "long",
    year: "numeric",
  });
  const sameMonth = start.slice(0, 7) === end.slice(0, 7);
  const first = fromISO(start).toLocaleDateString(
    "de-DE",
    sameMonth ? { day: "numeric" } : { day: "numeric", month: "long" }
  );
  return `${first}${sameMonth ? "." : ""} – ${last}`;
};

/** Distinct on the dark theme, and from the orange used for proposals. */
const PERSON_COLORS = [
  "#4fc3f7",
  "#aed581",
  "#f48fb1",
  "#ce93d8",
  "#fff176",
  "#80cbc4",
  "#ef9a9a",
  "#9fa8da",
];

/** A stable color per person: by rank of the id, so a rename keeps it. */
export const personColors = (persons: Person[]): Record<number, string> => {
  const colors: Record<number, string> = {};
  [...persons]
    .sort((a, b) => a.id - b.id)
    .forEach((person, i) => {
      colors[person.id] = PERSON_COLORS[i % PERSON_COLORS.length] ?? "#4fc3f7";
    });
  return colors;
};

/** 0.5 -> "½", 1.5 -> "1½", 0.3 -> "0,3" */
export const fmtPacks = (x: number): string => {
  const fractions: Record<string, string> = { "0.25": "¼", "0.5": "½", "0.75": "¾" };
  const whole = Math.trunc(x);
  const rest = Math.round((x - whole) * 100) / 100;
  if (rest === 0) return String(whole);
  const fraction = fractions[String(rest)];
  if (fraction) return (whole ? String(whole) : "") + fraction;
  return String(Math.round(x * 100) / 100).replace(".", ",");
};

export const parseDecimal = (text: string): number => Number(text.trim().replace(",", "."));

export const cellId = (day: string, slot: MealSlot): string => `cell:${day}:${slot}`;

export const errorText = (e: unknown): string => (e instanceof Error ? e.message : "Fehler");
