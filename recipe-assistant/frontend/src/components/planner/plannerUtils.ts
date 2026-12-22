import { PERSON_COLORS } from "../../theme";
import type { MealSlot, Person } from "../../types";
import { formatNearDay, toDate } from "../../utils/format";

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

export const addDays = (iso: string, days: number): string => {
  const date = toDate(iso);
  date.setDate(date.getDate() + days);
  return toISO(date);
};

export const today = (): string => toISO(new Date());

/** The Monday of the week `iso` lies in. */
export const mondayOf = (iso: string): string => {
  const weekday = (toDate(iso).getDay() + 6) % 7; // Monday = 0
  return addDays(iso, -weekday);
};

export const weekDays = (monday: string): string[] =>
  Array.from({ length: 7 }, (_, i) => addDays(monday, i));

/** ISO 8601 week number. */
export const weekNumber = (iso: string): number => {
  const date = toDate(iso);
  date.setDate(date.getDate() + 3 - ((date.getDay() + 6) % 7)); // Thursday of this week
  const firstThursday = new Date(date.getFullYear(), 0, 4, 12);
  return 1 + Math.round((date.getTime() - firstThursday.getTime()) / 86_400_000 / 7);
};

export const weekdayShort = (iso: string): string =>
  toDate(iso).toLocaleDateString("de-DE", { weekday: "short" }).replace(".", "");

export const rangeLabel = (start: string, end: string): string => {
  const last = toDate(end).toLocaleDateString("de-DE", {
    day: "numeric",
    month: "long",
    year: "numeric",
  });
  const sameMonth = start.slice(0, 7) === end.slice(0, 7);
  const first = toDate(start).toLocaleDateString(
    "de-DE",
    sameMonth ? { day: "numeric" } : { day: "numeric", month: "long" }
  );
  return `${first}${sameMonth ? "." : ""} – ${last}`;
};

/** A stable color per person: by rank of the id, so a rename keeps it. */
export const personColors = (persons: Person[]): Record<number, string> => {
  const colors: Record<number, string> = {};
  [...persons]
    .sort((a, b) => a.id - b.id)
    .forEach((person, i) => {
      colors[person.id] = PERSON_COLORS[i % PERSON_COLORS.length] ?? PERSON_COLORS[0];
    });
  return colors;
};

export const cellId = (day: string, slot: MealSlot): string => `cell:${day}:${slot}`;

/** A day from the address ("2026-12-21"), or null when it is none. */
export const readDay = (value: string | null): string | null =>
  value && /^\d{4}-\d{2}-\d{2}$/.test(value) && toISO(toDate(value)) === value ? value : null;

/** One of the plan's cells, for people: "Do, 24.12. · Abend". */
export const cellName = (day: string, slot: MealSlot): string => `${formatNearDay(day)} · ${SLOT_LABELS[slot]}`;
