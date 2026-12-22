// How the app writes prices, dates and numbers, and reads numbers and errors.
// Pure functions, no imports: they can be run on their own.

// --- Prices ---

const euro = new Intl.NumberFormat("de-DE", { style: "currency", currency: "EUR" });

/** Cents as "1,99 €" (with a no-break space). "" for a missing price, so
 *  callers can leave it out. */
export const formatPrice = (cents: number | null | undefined): string =>
  cents == null ? "" : euro.format(cents / 100);

/** Picnic's price for "not deliverable in the chosen slot". */
const NOT_DELIVERABLE_CENTS = 99_999;

/** One article's price that is none: it cannot be had for the chosen slot. */
export const isUndeliverable = (cents: number | null | undefined): boolean => cents === NOT_DELIVERABLE_CENTS;

/** formatPrice for one article, "nicht lieferbar" for the price that means that. */
export const formatUnitPrice = (cents: number | null | undefined): string =>
  isUndeliverable(cents) ? "nicht lieferbar" : formatPrice(cents);

// --- Dates ---

/** A moment, or a plain day "YYYY-MM-DD" as that local day at noon (clear of
 *  the time zone and of DST edges; `new Date` would read it as UTC). */
export const toDate = (value: string | Date): Date => {
  if (value instanceof Date) return value;
  const day = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  return day ? new Date(Number(day[1]), Number(day[2]) - 1, Number(day[3]), 12) : new Date(value);
};

type DateLike = string | Date | null | undefined;

/** `write` applied to the date; "" for one that is missing or can't be read. */
const written = (value: DateLike, write: (date: Date) => string): string => {
  const date = value ? toDate(value) : null;
  return date === null || Number.isNaN(date.getTime()) ? "" : write(date);
};

/** "20.12.2026" */
export const formatDate = (value: DateLike): string =>
  written(value, (date) => date.toLocaleDateString("de-DE", { day: "numeric", month: "numeric", year: "numeric" }));

/** "20.12." */
export const formatDayMonth = (value: DateLike): string =>
  written(value, (date) => date.toLocaleDateString("de-DE", { day: "numeric", month: "numeric" }));

/** "Sonntag" */
export const formatWeekday = (value: DateLike): string =>
  written(value, (date) => date.toLocaleDateString("de-DE", { weekday: "long" }));

/** "Dienstag, 22. Dezember" */
export const formatLongDay = (value: DateLike): string =>
  written(value, (date) => date.toLocaleDateString("de-DE", { weekday: "long", day: "numeric", month: "long" }));

/** A day that is near: "Heute", "Morgen", else "Do, 24.12." */
export const formatNearDay = (value: DateLike, now: Date = new Date()): string =>
  written(value, (date) => {
    const tomorrow = new Date(now);
    tomorrow.setDate(tomorrow.getDate() + 1);
    if (date.toDateString() === now.toDateString()) return "Heute";
    if (date.toDateString() === tomorrow.toDateString()) return "Morgen";
    const weekday = date.toLocaleDateString("de-DE", { weekday: "short" }).replace(".", "");
    return `${weekday}, ${formatDayMonth(date)}`;
  });

/** "18:20" */
export const formatTime = (value: DateLike): string =>
  written(value, (date) => date.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" }));

/** How long ago: "gerade eben", "vor 5 min", "vor 9 h" (up to a day),
 *  "gestern", before that the date. A moment slightly ahead (the server's
 *  clock and the device's differ) is "gerade eben" too. */
export const relativeTime = (value: DateLike, now: Date = new Date()): string =>
  written(value, (date) => {
    const minutes = Math.floor((now.getTime() - date.getTime()) / 60_000);
    if (minutes < 1) return "gerade eben";
    if (minutes < 60) return `vor ${minutes} min`;
    if (minutes < 24 * 60) return `vor ${Math.floor(minutes / 60)} h`;
    const yesterday = new Date(now);
    yesterday.setDate(yesterday.getDate() - 1);
    return date.toDateString() === yesterday.toDateString() ? "gestern" : formatDate(date);
  });

// --- Numbers ---

const FRACTIONS: Record<string, string> = { "0.25": "¼", "0.5": "½", "0.75": "¾" };

/** 2 -> "2", 0.5 -> "½", 1.5 -> "1½", 0.3 -> "0,3" (at most two decimals) */
export const formatFraction = (n: number): string => {
  const rounded = Math.round(n * 100) / 100;
  const whole = Math.trunc(rounded);
  const fraction = FRACTIONS[String(Math.round((rounded - whole) * 100) / 100)];
  if (fraction) return (whole ? String(whole) : "") + fraction;
  return String(rounded).replace(".", ",");
};

/** An amount of cat food, the way the terminal writes it: "½ Beutel Nassfutter" */
export const formatPortion = (amount: number, unit: string, food: string): string =>
  [formatFraction(amount), unit, food].filter(Boolean).join(" ");

/** A typed number, with comma or point: "1,5" -> 1.5. null for anything else. */
export const parseDecimal = (text: string): number | null => {
  const typed = text.trim();
  return /^[+-]?(\d+([.,]\d*)?|[.,]\d+)$/.test(typed) ? Number(typed.replace(",", ".")) : null;
};

// --- What the backend says ---

/** Error codes the backend answers with instead of a sentence. */
const ERROR_TEXTS: Record<string, string> = {
  picnic_not_configured: "Picnic ist nicht eingerichtet.",
  picnic_reauth_required: "Picnic ist nicht angemeldet.",
  picnic_auth_failed: "Die Anmeldung bei Picnic ist fehlgeschlagen.",
  picnic_login_failed: "Die Anmeldung bei Picnic ist fehlgeschlagen.",
  picnic_send_code_failed: "Picnic konnte den Code nicht senden.",
  picnic_verify_failed: "Der Code ließ sich nicht prüfen.",
  no_login_in_progress: "Die Anmeldung ist abgelaufen. Bitte neu beginnen.",
  invalid_2fa_code: "Der Code stimmt nicht.",
  picnic_product_not_found: "Bei Picnic gibt es dieses Produkt nicht.",
  already_tracked: "Dafür gibt es schon eine Nachkauf-Regel.",
  already_real_barcode: "Diese Nachkauf-Regel hat schon einen Barcode.",
  invalid_new_barcode: "Das ist kein gültiger Barcode.",
  target_must_be_gte_min: "Die Zielmenge darf nicht kleiner als die Mindestmenge sein.",
  query_too_short: "Der Suchbegriff ist zu kurz.",
  not_found: "Das gibt es nicht mehr.",
};

/** The backend's English sentences that people get to see. */
const ERROR_SENTENCES: [RegExp, string][] = [
  [/^delivery .+ already imported$/, "Diese Lieferung ist schon eingebucht."],
  [
    /^match_existing target barcode '?(.+?)'? not found in inventory$/,
    "Der zugeordnete Artikel mit dem Barcode $1 ist nicht mehr im Inventar.",
  ],
];

/** A request failed without a reason from the backend: the message only says
 *  that the server is away or answered with an error. */
export class GenericError extends Error {}

/** The backend answered with an error and a reason (`message`: its sentence or
 *  its code; `code`: beside a sentence, for what the app itself reacts to). */
export class ReasonedError extends Error {
  status: number;
  code?: string;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

/** A clear no: the request was not carried out. After anything else (no
 *  answer, a gateway's timeout, a crash) it may have been. */
export const isRefusal = (e: unknown): boolean => e instanceof ReasonedError && e.status < 500;

/** What went wrong, for people: the backend's sentence or its code in German.
 *  `fallback` says what was tried; it stands in for a missing reason and in
 *  front of a generic one ("… ließ sich nicht leeren. Der Server …"). */
export const errorText = (e: unknown, fallback?: string): string => {
  const message = e instanceof Error ? e.message : "";
  if (!message) return fallback ?? "Fehler";
  if (e instanceof GenericError && fallback) {
    return `${/[.!?]$/.test(fallback) ? fallback : `${fallback}.`} ${message}`;
  }
  const sentence = ERROR_SENTENCES.find(([english]) => english.test(message));
  return sentence ? message.replace(...sentence) : (ERROR_TEXTS[message] ?? message);
};

/** Picnic's order status: "unterwegs", "geliefert", "storniert", else "offen". */
export const orderStatusLabel = (status: string): string => {
  switch (status.toUpperCase()) {
    case "CURRENT":
      return "unterwegs";
    case "COMPLETED":
      return "geliefert";
    case "CANCELLED":
      return "storniert";
    default:
      return "offen";
  }
};

const MATCH_REASONS: Record<string, string> = {
  "known mapping": "schon einmal zugeordnet",
  "name match": "Name passt",
  "unit match": "Packung passt",
  "unit mismatch": "Packung weicht ab",
};

/** Why an article was suggested for a delivered product: "name match + unit
 *  match" -> "Name passt, Packung passt". Unknown reasons stay as they are. */
export const matchReasonLabel = (reason: string): string =>
  reason
    .split(" + ")
    .map((part) => MATCH_REASONS[part] ?? part)
    .join(", ");
