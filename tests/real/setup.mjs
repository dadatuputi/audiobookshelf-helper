/**
 * Stand up a real Audiobookshelf, seed it, and record how to reach it.
 *
 * The stub in tests/e2e is written from our own assumptions, so it can only
 * ever confirm them. It did: the in-page UI was broken against every stock
 * install for two separate reasons the stub could not express - the library
 * page fetches /personalized (a bare array of shelves, not {results}), and
 * card ids repeat because every shelf numbers its own from zero. Both were
 * found by running the real thing, so CI runs the real thing.
 *
 * Writes tests/real/state.json. The spec skips itself when that is absent, so
 * `npx playwright test` stays useful without a build.
 *
 *   node tests/real/setup.mjs            # build, start, seed
 *   ABS_REF=main node tests/real/setup.mjs
 */
import { execFileSync, spawn } from "node:child_process";
import { mkdirSync, writeFileSync, existsSync, rmSync, openSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "../..");
const work = process.env.ABS_WORK || join(root, ".abs-real");
// The supported range is in extension/abs-versions.json; CI runs both ends of it, and
// a moving target would turn an upstream change into a red build on unrelated
// work. ABS_REF picks the release; without it, the newest supported.
// .github/workflows/upstream.yml tests each new release before it becomes
// the newest.
const VERSIONS = JSON.parse(readFileSync(join(root, "extension/abs-versions.json"), "utf8"));
const REF = process.env.ABS_REF || VERSIONS.newest;
const PORT = Number(process.env.ABS_PORT || 13378);
const USER = "root";
const PASS = "testpass123";

const run = (cmd, args, opts = {}) =>
  execFileSync(cmd, args, { stdio: "inherit", ...opts });

const src = join(work, "abs");
const data = join(work, "data");
const device = join(work, "device");

// A tag is a name upstream can move, so the clone is held to the commit the
// tag named when this version was tested: abs-versions.json records it beside
// each end of the range, and ABS_SHA gives it for anything else (the upstream
// watch passes the commit it resolved). CI will not run without one; a local
// run against, say, ABS_REF=main says what it got and carries on.
const SHA = process.env.ABS_SHA || (VERSIONS.commits || {})[REF] || "";
if (SHA && !/^[0-9a-f]{40}$/.test(SHA)) {
  throw new Error(`ABS_SHA must be a full commit id, not ${JSON.stringify(SHA)}`);
}
if (!SHA && process.env.CI) {
  throw new Error(`no commit recorded for Audiobookshelf ${REF}: add it to ` +
                  "extension/abs-versions.json, or pass ABS_SHA");
}

if (!existsSync(join(src, "package.json"))) {
  rmSync(src, { recursive: true, force: true });
  mkdirSync(work, { recursive: true });
  console.log(`> cloning audiobookshelf ${REF}`);
  run("git", ["clone", "--depth", "1", "--branch", REF,
              "https://github.com/advplyr/audiobookshelf", src]);
}
// Every run, not only after a clone: CI restores src from a cache.
const HEAD = execFileSync("git", ["rev-parse", "HEAD"], { cwd: src, encoding: "utf8" }).trim();
if (SHA && HEAD !== SHA) {
  throw new Error(`Audiobookshelf ${REF} is ${HEAD}, not the ${SHA} it was ` +
                  `tested at. Delete ${src} if it is a stale local copy; ` +
                  "otherwise the tag has moved upstream, and needs a look before it is trusted.");
}
if (!SHA) console.log(`> no recorded commit for ${REF}; using ${HEAD}`);

if (!existsSync(join(src, "node_modules"))) {
  console.log("> installing server deps");
  run("npm", ["ci", "--no-audit", "--no-fund"], { cwd: src });
}
// v3.0.0 removed the Vue client and moved the server to TypeScript: there is
// no client/ to build, the server compiles to dist-server/, and the web client
// is a prebuilt React runtime fetched from its own release. Before v3 the
// server runs from source and the client is built with nuxt.
const V3 = !existsSync(join(src, "client"));
if (V3) {
  if (!existsSync(join(src, "dist-server", "index.js"))) {
    console.log("> building server (tsc)");
    run("npm", ["run", "build:server"], { cwd: src });
  }
  if (!existsSync(join(src, "client-react"))) {
    console.log("> fetching the React client");
    run("npm", ["run", "fetch-client"], { cwd: src });
  }
} else {
  if (!existsSync(join(src, "client", "node_modules"))) {
    console.log("> installing client deps");
    run("npm", ["ci", "--no-audit", "--no-fund"], { cwd: join(src, "client") });
  }
  if (!existsSync(join(src, "client", "dist", "200.html"))) {
    console.log("> building client (nuxt generate)");
    run("npm", ["run", "generate"], {
      cwd: join(src, "client"),
      env: { ...process.env, NODE_OPTIONS: "--openssl-legacy-provider" }
    });
  }
}

// Audiobookshelf downloads ffmpeg/ffprobe from GitHub releases on first run,
// which a locked-down network blocks, so it is given them: FFMPEG_PATH and
// FFPROBE_PATH, the same variables Audiobookshelf itself reads. CI passes the
// runner's apt ffmpeg there, signed by the distribution. Without them - a
// local run - they come from npm, at exact versions so every run gets the
// same binaries.
let FFMPEG = process.env.FFMPEG_PATH;
let FFPROBE = process.env.FFPROBE_PATH;
if (!FFMPEG || !FFPROBE) {
  const ff = join(work, "ffbin");
  if (!existsSync(join(ff, "node_modules"))) {
    mkdirSync(ff, { recursive: true });
    writeFileSync(join(ff, "package.json"), '{"name":"ffbin","private":true}\n');
    console.log("> installing ffmpeg/ffprobe");
    run("npm", ["i", "--no-audit", "--no-fund", "--save-exact",
                "@ffmpeg-installer/ffmpeg@1.1.0", "@ffprobe-installer/ffprobe@2.1.2"], { cwd: ff });
  }
  FFMPEG = join(ff, "node_modules/@ffmpeg-installer/linux-x64/ffmpeg");
  FFPROBE = join(ff, "node_modules/@ffprobe-installer/linux-x64/ffprobe");
}

for (const d of [join(data, "config"), join(data, "metadata"),
                 join(data, "books/Brian Jacques/Redwall"),
                 join(data, "books/Louis Sachar/Holes"), device]) {
  mkdirSync(d, { recursive: true });
}

const book = (dir, title, author) => {
  const out = join(data, "books", dir, `${title}.m4b`);
  if (existsSync(out)) return;
  execFileSync(FFMPEG, ["-f", "lavfi", "-i", "sine=frequency=440:duration=2",
    "-c:a", "aac", "-b:a", "32k",
    "-metadata", `title=${title}`, "-metadata", `artist=${author}`,
    "-metadata", `album=${title}`, "-metadata", `album_artist=${author}`,
    "-y", out], { stdio: "ignore" });
};
book("Brian Jacques/Redwall", "Redwall", "Brian Jacques");
book("Louis Sachar/Holes", "Holes", "Louis Sachar");

// A series of more than ten, so a series page's one button has to ask once
// more before copying - the state a two-book library can never reach. Named
// to sort after everything else: the tests that copy "the first book" keep
// copying Holes. Audiobookshelf reads the series from the folder name,
// "<author>/<series>/<n> - <title>".
const SERIES = { name: "Zebra Chronicles", author: "Zed Zane", count: 11 };
const seriesTitles = [];
for (let n = 1; n <= SERIES.count; n++) {
  const title = `Zebra Chronicles ${String(n).padStart(2, "0")}`;
  seriesTitles.push(title);
  const dir = `${SERIES.author}/${SERIES.name}/${n} - ${title}`;
  mkdirSync(join(data, "books", dir), { recursive: true });
  book(dir, title, SERIES.author);
}

// A third book the library never sees. The upload test copies it onto the
// device so there is genuinely something present on the device and absent from
// the server - the only state in which the Upload button appears.
const stage = join(work, "device-only");
mkdirSync(stage, { recursive: true });
const ONLY = { title: "Sand", author: "Hugh Howey" };
const onlyFile = join(stage, `${ONLY.title}.m4a`);
if (!existsSync(onlyFile)) {
  execFileSync(FFMPEG, ["-f", "lavfi", "-i", "sine=frequency=330:duration=2",
    "-c:a", "aac", "-b:a", "32k",
    "-metadata", `title=${ONLY.title}`, "-metadata", `artist=${ONLY.author}`,
    "-metadata", `album=${ONLY.title}`, "-metadata", `album_artist=${ONLY.author}`,
    "-y", onlyFile], { stdio: "ignore" });
}

console.log("> starting server");
// Log to a file rather than pipes: an inherited pipe keeps this process's
// event loop alive, so the script would seed the server and then hang forever
// instead of exiting for the test run that follows.
const logFd = openSync(join(work, "server.log"), "a");
const server = spawn(process.execPath, [V3 ? "dist-server/index.js" : "index.js"], {
  cwd: src,
  detached: true,
  stdio: ["ignore", logFd, logFd],
  env: {
    ...process.env,
    PORT: String(PORT),
    SKIP_BINARIES_CHECK: "1",
    FFMPEG_PATH: FFMPEG,
    FFPROBE_PATH: FFPROBE,
    CONFIG_PATH: join(data, "config"),
    METADATA_PATH: join(data, "metadata"),
    // v3 refuses to start without it; earlier releases ignore it.
    ...(V3 ? { REACT_CLIENT_PATH: join(src, "client-react") } : {}),
  },
});
server.unref();

// ROUTER_BASE_PATH defaults to /audiobookshelf in Audiobookshelf's own
// index.js, so this prefix is the stock deployment, not a proxy quirk.
const BASE = process.env.ROUTER_BASE_PATH ?? "/audiobookshelf";
const abs = `http://127.0.0.1:${PORT}${BASE}`;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const api = async (path, opts = {}) => {
  const r = await fetch(`${abs}${path}`, {
    ...opts,
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
  });
  const text = await r.text();
  try { return { status: r.status, body: JSON.parse(text) }; }
  catch { return { status: r.status, body: text }; }
};

let up = false;
for (let i = 0; i < 90; i++) {
  try {
    const r = await api("/status");
    if (r.status === 200) { up = true; break; }
  } catch { /* not listening yet */ }
  await sleep(1000);
}
if (!up) { server.kill(); throw new Error("audiobookshelf did not come up"); }

const status = (await api("/status")).body;
if (!status.isInit) {
  console.log("> creating root user");
  await api("/init", { method: "POST",
    body: JSON.stringify({ newRoot: { username: USER, password: PASS } }) });
}

const login = await api("/login", { method: "POST",
  body: JSON.stringify({ username: USER, password: PASS }) });
// v3.0.0 removed the legacy user token; the session's access token replaces it.
const token = login.body?.user?.accessToken || login.body?.user?.token;
if (!token) { server.kill(); throw new Error(`login failed: ${JSON.stringify(login.body).slice(0, 200)}`); }

const auth = { Authorization: `Bearer ${token}` };
let libs = (await api("/api/libraries", { headers: auth })).body.libraries || [];
if (!libs.length) {
  console.log("> creating library");
  await api("/api/libraries", { method: "POST", headers: auth,
    body: JSON.stringify({ name: "Audiobooks", mediaType: "book",
                           folders: [{ fullPath: join(data, "books") }] }) });
  libs = (await api("/api/libraries", { headers: auth })).body.libraries || [];
}
const libraryId = libs[0].id;

await api(`/api/libraries/${libraryId}/scan`, { method: "POST", headers: auth });
// Every book seeded above, not merely some: a re-run against an existing
// library saw the old books at once and stopped before the new had scanned.
const expected = 2 + SERIES.count;
let items = [];
for (let i = 0; i < 60; i++) {
  const r = await api(`/api/libraries/${libraryId}/items?limit=0&minified=1`, { headers: auth });
  items = r.body.results || [];
  if (items.length >= expected) break;
  await sleep(1000);
}
if (items.length < expected) {
  server.kill();
  throw new Error(`scan produced ${items.length} items, not the ${expected} seeded`);
}

// What a user pastes into Settings: an API key from Settings -> API Keys,
// not the session token the browser holds. The extension, the helper and
// every test below use this, so the suite proves the way people connect.
// Releases before v2.26.0 have no API keys; that is why it is the oldest
// supported (abs-versions.json), and this says so rather than failing later.
const made = await api("/api/api-keys", { method: "POST", headers: auth,
  body: JSON.stringify({ name: "absh tests", userId: login.body.user.id, isActive: true }) });
const apiKey = made.body?.apiKey?.apiKey;
if (!apiKey) {
  server.kill();
  throw new Error(`Audiobookshelf ${REF} made no API key (HTTP ${made.status}); ` +
                  "API keys arrived in v2.26.0, the oldest this extension supports");
}

const state = {
  absUrl: abs, token: apiKey, libraryId, device, pid: server.pid,
  libraryFolder: join(data, "books"),
  deviceOnly: { ...ONLY, source: onlyFile,
                folder: `${ONLY.author} - ${ONLY.title}`,
                file: `${ONLY.title}.m4a` },
  username: USER, password: PASS, serverVersion: status.serverVersion,
  titles: items.map((i) => i.media?.metadata?.title).filter(Boolean).sort(),
  series: { ...SERIES, titles: seriesTitles },
};
writeFileSync(join(here, "state.json"), JSON.stringify(state, null, 2) + "\n");
console.log(`> ready: ${abs} (v${status.serverVersion}), ${items.length} items, pid ${server.pid}`);
