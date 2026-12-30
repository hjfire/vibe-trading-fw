import assert from "node:assert/strict";
import { createServer } from "node:http";
import { once } from "node:events";
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { desktopHandler } from "../dist/desktop-protocol.js";

const builtFrontend = "../../frontend/dist";
let frontendRoot = builtFrontend;
let fixtureRoot;
if (!existsSync(path.join(builtFrontend, "index.html"))) {
  fixtureRoot = mkdtempSync(path.join(os.tmpdir(), "vibe-desktop-protocol-frontend-"));
  mkdirSync(path.join(fixtureRoot, "assets"));
  writeFileSync(path.join(fixtureRoot, "desktop.html"),
    '<!doctype html><html><body><div id="root"></div>' +
    '<link rel="modulepreload" href="/assets/Agent-fixture01.js"></body></html>');
  writeFileSync(path.join(fixtureRoot, "index.html"),
    '<!doctype html><html><body><div id="root"></div></body></html>');
  writeFileSync(path.join(fixtureRoot, "assets", "Agent-fixture01.js"), "export {};\n");
  frontendRoot = fixtureRoot;
  console.log("No frontend build found; using temporary desktop protocol fixture");
}

let calls = 0;
const server = createServer(async (req, res) => {
  calls++;
  assert.equal(req.headers.authorization, "Bearer test-only");
  assert.equal(req.headers.cookie, undefined);
  if (req.url === "/redirect") return res.writeHead(302, { Location: "/secret" }).end();
  if (req.url === "/stream") {
    res.writeHead(200, {"Content-Type":"text/event-stream"});
    res.write("data: ready\n\n");
    return;
  }
  let body = "";
  for await (const chunk of req) body += chunk;
  res.end(JSON.stringify([req.method, req.url, body]));
});
server.listen(0, "127.0.0.1");
await once(server, "listening");
try {
  let resolve;
  const ready = new Promise(r => { resolve = r; });
  const handle = desktopHandler(frontendRoot, () => ready, "test-only");
  const send = (pathname, options) => handle(new Request("vibe-app://app" + pathname, options));
  const pending = send("/sessions");
  const page = await send("/");
  assert.equal(page.status, 200);
  assert.match(page.headers.get("Content-Security-Policy"), /connect-src 'self'/);
  const entry = await page.text();
  assert.match(entry, /id="root"/);
  const chatPreload = /<link rel="modulepreload"[^>]+href="(\/assets\/Agent-[\w-]+\.js)"/;
  assert.match(entry, chatPreload);
  assert.doesNotMatch(entry, /\/assets\/(ResearchBook|PortfolioReview|ReviewLedger)-/);
  assert.doesNotMatch(await (await send("/index.html")).text(), chatPreload);
  const deep = await send("/settings", { headers: { "sec-fetch-dest": "document" } });
  assert.doesNotMatch(await deep.text(), chatPreload);
  // Every preload must resolve locally, even while the API is starting.
  for (const [, asset] of entry.matchAll(/<link rel="(?:modulepreload|preload)"[^>]+href="([^"]+)"/g)) {
    assert.equal((await send(asset)).status, 200, asset);
  }
  assert.equal((await send("/assets/missing.js")).status, 404);
  assert.equal((await send("/sessions", {headers:{Origin:"https://example.com"}})).status,403);
  assert.equal((await handle(new Request("vibe-app://other/sessions"))).status, 403);
  assert.equal(calls, 0);
  resolve("http://127.0.0.1:" + server.address().port + "/");
  assert.deepEqual(await (await pending).json(), ["GET","/sessions",""]);
  const post = await send("/upload?q=1", {method:"POST",body:"payload",headers:{Authorization:"invalid",Cookie:"omit"}});
  assert.deepEqual(await post.json(), ["POST","/upload?q=1","payload"]);
  assert.deepEqual(await (await send("//example.com/path")).json(), ["GET","//example.com/path",""]);
  assert.equal((await send("/redirect")).status,502);
  assert.equal(calls,4);
  const reader = (await send("/stream", { signal: AbortSignal.timeout(3000) })).body.getReader();
  assert.equal(new TextDecoder().decode((await reader.read()).value),"data: ready\n\n");
  await reader.cancel();
  console.log("Desktop protocol, startup, origin, auth, upload, redirect and stream checks passed");
} finally {
  server.closeAllConnections();
  server.close();
  if (fixtureRoot) rmSync(fixtureRoot, { recursive: true, force: true });
}
