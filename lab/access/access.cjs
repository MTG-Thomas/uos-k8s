"use strict";
// Sign a browser into Core with the identity Cloudflare Access already proved.
//
// Core signs sessions with a key it keeps in memory, so only Core can issue
// one. Its POST /api/oauth/token asks Identity which user a token belongs to
// and then starts an ordinary session. This preload does two things in Core's
// own process:
//
//   1. It serves one private socket for nginx. It verifies the Access JWT,
//      finds the one active UniFi user with that email and gives Core a random
//      ticket that works once, for seconds.
//   2. It answers Core's question for its own tickets. Every other token goes
//      to Identity unchanged.
//
// It never creates a user, changes a role or stores a password.
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const { isMainThread } = require("node:worker_threads");

const ULP = "http://127.0.0.1:9080";
const ASK = `${ULP}/api/v2/login_by_oauth_token`;
const CORE = "/data/unifi-core/config/http/uos-http.sock";
const LOGIN = "/run/uos-access/login.sock";
const TICKETS = "/run/uos-access/tickets.sock";
const LIMIT = 16384;

/** The person is refused. Any other error means the check could not be made. */
class Refused extends Error {}

const decode = (part) => JSON.parse(Buffer.from(part, "base64url").toString("utf8"));

/** Return the claims of a valid Access application token, or throw. */
function verify(token, keys, settings, now = Date.now() / 1000) {
  try {
    return check(token, keys, settings, now);
  } catch (error) {
    throw error instanceof Refused ? error : new Refused("malformed token");
  }
}

function check(token, keys, { issuer, audience }, now) {
  if (typeof token !== "string" || token.length > LIMIT) throw new Refused("no token");
  const parts = token.split(".");
  if (parts.length !== 3 || !parts.every((p) => /^[\w-]+$/.test(p))) throw new Refused("malformed token");
  const header = decode(parts[0]);
  if (header.alg !== "RS256") throw new Refused("unexpected algorithm");
  const key = keys.find((k) => k.kid === header.kid && k.kty === "RSA");
  if (!key) throw Object.assign(new Refused("unknown key"), { unknownKey: true });
  const signed = crypto.verify(
    "RSA-SHA256",
    Buffer.from(`${parts[0]}.${parts[1]}`),
    crypto.createPublicKey({ key, format: "jwk" }),
    Buffer.from(parts[2], "base64url"),
  );
  if (!signed) throw new Refused("bad signature");
  const claims = decode(parts[1]);
  if (claims.iss !== issuer) throw new Refused("wrong issuer");
  if (![claims.aud].flat().includes(audience)) throw new Refused("wrong audience");
  if (claims.type !== "app") throw new Refused("not an application token");
  if (!(claims.exp > now)) throw new Refused("expired");
  if (!(claims.iat <= now + 60) || (claims.nbf ?? 0) > now + 60) throw new Refused("not valid yet");
  // Service tokens carry common_name and no person.
  if (typeof claims.email !== "string" || !/^[^\s@]+@[^\s@]+$/.test(claims.email)) throw new Refused("no person");
  return claims;
}

/** The one active user with this email. None or several is a refusal. */
function match(users, email) {
  const wanted = email.toLowerCase();
  const found = users.filter((u) => typeof u.email === "string" && u.email.toLowerCase() === wanted);
  if (found.length !== 1) throw new Refused(`${found.length} users have this email`);
  if (found[0].status !== "ACTIVE" || !found[0].unique_id) throw new Refused("user is not active");
  return found[0].unique_id;
}

/** End the browser's cookie no later than the Access session. */
function shorten(cookie, exp) {
  const end = new Date(exp * 1000);
  return cookie.replace(/;\s*(expires|max-age)=[^;]*/gi, "") + `; expires=${end.toUTCString()}`;
}

class Tickets {
  constructor(ttl = 10000) {
    this.ttl = ttl;
    this.open = new Map();
  }
  issue(user, now = Date.now()) {
    for (const [t, v] of this.open) if (v.until <= now) this.open.delete(t);
    const ticket = "uos-access." + crypto.randomBytes(32).toString("base64url");
    this.open.set(ticket, { user, until: now + this.ttl });
    return ticket;
  }
  redeem(ticket, now = Date.now()) {
    const held = this.open.get(ticket);
    this.open.delete(ticket);
    return held && held.until > now ? held.user : null;
  }
}

/** Access rotates its keys. Fetch at most once a minute, reuse for an hour. */
function keyring(url, get = fetch) {
  let keys = [], at = -Infinity;
  return async (fresh = false) => {
    const age = Date.now() - at;
    if (age > 3600000 || (fresh && age > 60000)) {
      const response = await get(url, { signal: AbortSignal.timeout(5000), redirect: "error" });
      if (!response.ok) throw new Error(`keys answered ${response.status}`);
      keys = (await response.json()).keys;
      at = Date.now();
    }
    return keys;
  };
}

async function people(get = fetch) {
  const users = [];
  let cursor = 0;
  do {
    const r = await get(`${ULP}/api/ucore/users?cursor=${cursor}&limit=200`, { signal: AbortSignal.timeout(10000) });
    const page = await r.json();
    if (!r.ok || !Array.isArray(page.data)) throw new Error("user list unavailable");
    users.push(...page.data);
    cursor = page.next_cursor;
  } while (cursor);
  return users;
}

async function body(request) {
  const chunks = [];
  let size = 0;
  for await (const chunk of request) {
    if ((size += chunk.length) > LIMIT) throw new Error("body too large");
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

function askCore(request, ticket) {
  const data = JSON.stringify({ token: ticket });
  const headers = { host: request.headers.host || "localhost", "content-type": "application/json",
    "content-length": Buffer.byteLength(data), "x-forwarded-proto": "https",
    "x-forwarded-for": request.headers["x-forwarded-for"] || "", "user-agent": request.headers["user-agent"] || "" };
  return new Promise((resolve, reject) => {
    const out = http.request({ socketPath: CORE, method: "POST", path: "/api/oauth/token", headers, timeout: 20000 }, (r) => {
      r.resume();
      r.on("end", () => resolve(r));
    });
    out.on("timeout", () => out.destroy(new Error("Core did not answer")));
    out.on("error", reject);
    out.end(data);
  });
}

function listen(path, mode, handler) {
  fs.rmSync(path, { force: true });
  const server = http.createServer((q, s) => handler(q, s).catch((error) => {
    if (!s.headersSent) s.writeHead(500);
    s.end();
    console.error("Access sign-in error:", error.message);
  }));
  server.listen(path, () => fs.chmodSync(path, mode));
  server.unref();
}

function start(settings) {
  const keys = keyring(settings.certs);
  const tickets = new Tickets();
  fs.mkdirSync("/run/uos-access", { recursive: true, mode: 0o755 });

  listen(LOGIN, 0o666, async (request, response) => {
    let user, claims;
    try {
      if (request.method !== "POST") throw new Refused("use POST");
      const token = request.headers["cf-access-jwt-assertion"];
      try {
        claims = verify(token, await keys(), settings);
      } catch (error) {
        if (!error.unknownKey) throw error;
        claims = verify(token, await keys(true), settings);
      }
      user = match(await people(), claims.email);
    } catch (error) {
      const refused = error instanceof Refused;
      console.log("Access sign-in", refused ? "refused:" : "unavailable:", error.message);
      response.writeHead(refused ? 401 : 503, { "cache-control": "no-store" }).end();
      return;
    }
    const session = await askCore(request, tickets.issue(user));
    const cookies = (session.headers["set-cookie"] || []).map((c) => shorten(c, claims.exp));
    const ok = session.statusCode === 204 && cookies.length > 0;
    console.log("Access sign-in", ok ? "for user" : "failed in Core for user", user);
    response.writeHead(ok ? 204 : 502, { "cache-control": "no-store", ...(ok && { "set-cookie": cookies }) }).end();
  });

  // Core's request below arrives here instead of at Identity.
  listen(TICKETS, 0o600, async (request, response) => {
    const data = await body(request);
    let token;
    try { token = JSON.parse(data).token; } catch {}
    if (typeof token === "string" && token.startsWith("uos-access.")) {
      const id = tickets.redeem(token);
      response.writeHead(id ? 200 : 401, { "content-type": "application/json" });
      response.end(JSON.stringify(id ? { code: 1, data: { id } } : { code: 0, data: null }));
      return;
    }
    const r = await fetch(ASK, { method: "POST", body: data, signal: AbortSignal.timeout(20000) });
    response.writeHead(r.status, { "content-type": r.headers.get("content-type") || "application/json" });
    response.end(Buffer.from(await r.arrayBuffer()));
  });

  // Core calls Identity through node-fetch, which uses http.request(url, options).
  const real = http.request;
  http.request = function (url, options, callback) {
    if (String(url) === ASK && options?.method === "POST") {
      return real.call(http, { ...options, socketPath: TICKETS, path: "/" }, callback);
    }
    return real.apply(http, arguments);
  };
  console.log("Access sign-in ready");
}

if (isMainThread && (process.argv[1] || "").endsWith("/unifi-core/app/service.js")) {
  start(JSON.parse(fs.readFileSync("/lab/access.json", "utf8")));
}

module.exports = { Refused, verify, match, shorten, Tickets, keyring, people };
