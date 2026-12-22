/** Pictures of the app's pages, to look at a change on a phone and on a desktop:
 *
 *    npm run shots -- --out <folder> [--base http://127.0.0.1:8771/]
 *                     [--routes /,/essen] [--sizes 390x844,1280x800]
 *
 *  Meant for the demo server (backend: python -m dev.demo). Writes one PNG per
 *  route and size: m-<route>.png and d-<route>.png for the two default sizes,
 *  <width>x<height>-<route>.png for any other; "/" is called "start". Ends
 *  with 1 when a page logged an error or threw, and says which. */
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { parseArgs } from "node:util";
import { chromium } from "playwright-core";

/** Every route of src/App.tsx. */
const ROUTES = [
  "/", "/vorrat", "/vorrat/auswertung",
  "/essen", "/essen/gerichte", "/essen/ideen",
  "/einkauf", "/einkauf/warenkorb", "/einkauf/suchen", "/einkauf/angebote",
  "/einkauf/bestellungen", "/einkauf/nachkauf", "/einkauf/anmelden",
  "/mehr", "/assistent", "/katzen", "/personen", "/pflege", "/werkzeuge", "/scannen",
];
const PREFIXES = { "390x844": "m", "1280x800": "d" };
const PAGES_AT_ONCE = 4;
/** Two pictures this far apart are the same and no request is out: the page is quiet. */
const QUIET_MS = 300;
const PATIENCE_MS = 10_000;

const { values: options } = parseArgs({
  options: {
    out: { type: "string" },
    base: { type: "string", default: "http://127.0.0.1:8771/" },
    routes: { type: "string", default: ROUTES.join(",") },
    sizes: { type: "string", default: Object.keys(PREFIXES).join(",") },
  },
});
if (!options.out) {
  console.error("Zielordner fehlt: npm run shots -- --out <Ordner>");
  process.exit(2);
}
const base = new URL(options.base.replace(/\/*$/, "/"));

/** The demo needs a few seconds to start; wait for it, so both can be started together. */
async function waitForServer() {
  const deadline = Date.now() + 20_000;
  for (;;) {
    try {
      return await fetch(base);
    } catch {
      if (Date.now() > deadline) {
        console.error(`Unter ${base} antwortet niemand. Läuft die Demo (python -m dev.demo)?`);
        process.exit(2);
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
  }
}

/** The page as a PNG once it is quiet (loaded, animations done), or as it is
 *  when that takes too long. */
async function pictureWhenQuiet(page, requests) {
  const deadline = Date.now() + PATIENCE_MS;
  let before = null;
  for (;;) {
    await page.waitForTimeout(QUIET_MS);
    const picture = await page.screenshot();
    if (requests.size === 0 && before?.equals(picture)) return { picture, quiet: true };
    if (Date.now() > deadline) return { picture, quiet: false };
    before = requests.size === 0 ? picture : null;
  }
}

async function shoot(context, size, route) {
  const page = await context.newPage();
  let at = "/"; // the app is loaded at its root and then sent to the route
  const problems = [];
  const requests = new Set();
  page.on("request", (request) => requests.add(request));
  page.on("requestfinished", (request) => requests.delete(request));
  page.on("requestfailed", (request) => requests.delete(request));
  page.on("pageerror", (error) => problems.push(`${at}: ${error.stack ?? error}`));
  page.on("console", (message) => {
    if (message.type() === "error") problems.push(`${at}: ${message.text()} (${message.location().url})`);
  });

  await page.goto(base.href);
  await pictureWhenQuiet(page, requests);
  at = route;
  await page.evaluate((url) => {
    history.pushState(null, "", url);
    dispatchEvent(new PopStateEvent("popstate", { state: null }));
  }, new URL(route.replace(/^\/+/, ""), base).href);
  const { picture, quiet } = await pictureWhenQuiet(page, requests);

  const name = route.replace(/^\/+|\/+$/g, "").replaceAll("/", "-") || "start";
  const file = path.join(options.out, `${PREFIXES[size] ?? size}-${name}.png`);
  await writeFile(file, picture);
  const arrived = new URL(page.url()).pathname;
  console.log(`${file}  ${arrived}${quiet ? "" : "  (kam nicht zur Ruhe)"}`);
  await page.close();
  return problems;
}

await waitForServer();
await mkdir(options.out, { recursive: true });
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM ?? "/usr/bin/chromium",
  env: { ...process.env, LANGUAGE: "de" }, // date fields follow the browser's language, not the page's locale
});
const problems = new Set();
const jobs = [];
for (const size of options.sizes.split(",")) {
  const [width, height] = size.split("x").map(Number);
  const context = await browser.newContext({
    viewport: { width, height },
    locale: "de-DE",
    timezoneId: "Europe/Berlin",
  });
  // Nothing outside the app is ever loaded; the refused request shows up as an error.
  await context.route(
    (url) => url.protocol.startsWith("http") && url.origin !== base.origin,
    (request) => request.abort()
  );
  for (const route of options.routes.split(",")) jobs.push([context, size, route]);
}
await Promise.all(
  Array.from({ length: PAGES_AT_ONCE }, async () => {
    for (let job; (job = jobs.shift()); ) {
      for (const problem of await shoot(...job)) problems.add(problem);
    }
  })
);
await browser.close();

for (const problem of problems) console.error(`Fehler auf ${problem}`);
process.exitCode = problems.size ? 1 : 0;
