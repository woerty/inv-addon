/** Format a price in cents as a German euro string, e.g. 199 -> "€1,99".
 *  Returns "" for null/undefined so callers can omit missing prices. */
export const formatPrice = (cents: number | null | undefined): string =>
  cents != null ? `€${(cents / 100).toFixed(2).replace(".", ",")}` : "";

const counted = (n: number, one: string, many: string) => `vor ${n} ${n === 1 ? one : many}`;

/** How long ago `iso` was, in German: "gerade eben", "vor 12 Minuten",
 *  "vor 3 Stunden", "vor 2 Tagen", after a week the date ("am 3. Dez.").
 *  Written out by hand: Intl.RelativeTimeFormat is missing on iOS 12/13,
 *  which the build still targets. */
export const timeAgo = (iso: string, now: number = Date.now()): string => {
  const date = new Date(iso);
  const minutes = Math.floor((now - date.getTime()) / 60_000);
  if (minutes < 1) return "gerade eben";
  if (minutes < 60) return counted(minutes, "Minute", "Minuten");
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return counted(hours, "Stunde", "Stunden");
  const days = Math.floor(hours / 24);
  if (days < 7) return counted(days, "Tag", "Tagen");
  return `am ${date.toLocaleDateString("de-DE", { day: "numeric", month: "short" })}`;
};
