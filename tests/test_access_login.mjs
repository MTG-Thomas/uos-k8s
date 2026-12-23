import fs from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import { createRequire } from "node:module";
import test from "node:test";

const { Refused, verify, match, shorten, Tickets, keyring } = createRequire(import.meta.url)("../lab/access/access.cjs");
const issuer = "https://example.cloudflareaccess.com", audience = "a".repeat(64), now = 1000000;
const pair = () => crypto.generateKeyPairSync("rsa", { modulusLength: 2048 });
const good = pair(), other = pair();
const keys = [{ ...good.publicKey.export({ format: "jwk" }), kid: "k1", alg: "RS256", use: "sig" }];
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const base = { iss: issuer, aud: [audience], type: "app", email: "one@example.org", iat: now - 5, nbf: now - 5, exp: now + 600 };
function token(claims = {}, header = {}, key = good.privateKey) {
  const text = `${b64({ alg: "RS256", kid: "k1", ...header })}.${b64({ ...base, ...claims })}`;
  return `${text}.${crypto.sign("RSA-SHA256", Buffer.from(text), key).toString("base64url")}`;
}
const check = (t) => verify(t, keys, { issuer, audience }, now);

test("a valid assertion names its person", () => assert.equal(check(token()).email, "one@example.org"));

test("anything else is refused", () => {
  const [h, , s] = token().split(".");
  const bad = {
    missing: undefined,
    malformed: "a.b",
    "other key": token({}, {}, other.privateKey),
    "changed claims": `${h}.${b64({ ...base, email: "two@example.org" })}.${s}`,
    "alg none": `${b64({ alg: "none", kid: "k1" })}.${b64(base)}.`,
    "hmac with public key": token({}, { alg: "HS256" }),
    "unknown key": token({}, { kid: "k2" }),
    "other team": token({ iss: "https://other.cloudflareaccess.com" }),
    "other application": token({ aud: ["b".repeat(64)] }),
    "organisation token": token({ type: "org" }),
    expired: token({ exp: now - 1 }),
    "no expiry": token({ exp: undefined }),
    "not yet": token({ iat: now + 600 }),
    "service token": token({ email: undefined, common_name: "robot.access" }),
  };
  for (const [name, t] of Object.entries(bad)) assert.throws(() => check(t), Refused, name);
});

test("only one active user with that email signs in", () => {
  const user = { unique_id: "u1", email: "One@example.org", status: "ACTIVE" };
  assert.equal(match([user, { unique_id: "u2", email: "", status: "ACTIVE" }], "one@example.org"), "u1");
  assert.throws(() => match([], "one@example.org"));
  assert.throws(() => match([user, { ...user, unique_id: "u2" }], "one@example.org"));
  assert.throws(() => match([{ ...user, status: "DEACTIVATED" }], "one@example.org"));
});

test("a ticket works once and briefly", () => {
  const tickets = new Tickets(1000);
  const one = tickets.issue("u1", 0);
  assert.equal(tickets.redeem(one, 10), "u1");
  assert.equal(tickets.redeem(one, 11), null);
  assert.equal(tickets.redeem(tickets.issue("u1", 0), 1000), null);
  assert.equal(tickets.redeem("uos-access.guess", 0), null);
});

test("the cookie ends with the Access session", () => {
  const cookie = shorten("TOKEN=x; path=/; expires=Fri, 01 Jan 2100 00:00:00 GMT; samesite=none; secure; httponly", 86400);
  assert.equal(cookie, "TOKEN=x; path=/; samesite=none; secure; httponly; expires=Fri, 02 Jan 1970 00:00:00 GMT");
});

test("unknown keys cannot make Core fetch more than once a minute", async () => {
  let calls = 0;
  const get = async () => (calls++, { ok: true, json: async () => ({ keys }) });
  const ring = keyring("https://example.org", get);
  await ring(); await ring(true); await ring(true);
  assert.equal(calls, 1);
});

/** Run the sign-in page's own script with a stand-in browser. */
async function page(search, { status = 204, last = null } = {}) {
  const html = fs.readFileSync(new URL("../lab/access/access.html", import.meta.url), "utf8");
  const seen = { to: null, text: "", other: { hidden: true } };
  const said = { set textContent(value) { seen.text = value; } };
  const context = vm.createContext({
    URL, Date, Number,
    location: { origin: "https://unifi.example.org", search, replace: (to) => { seen.to = to; } },
    document: { getElementById: (id) => (id === "say" ? said : seen.other) },
    sessionStorage: { getItem: () => last, setItem() {}, removeItem() {} },
    fetch: async () => ({ status }),
  });
  vm.runInContext(html.match(/<script>([\s\S]*)<\/script>/)[1], context);
  await new Promise((done) => setTimeout(done, 5));
  return seen;
}

test("the page returns to where the person was, on this console only", async () => {
  for (const [search, to] of [
    ["", "/"], ["?to=/", "/"], ["?to=/network/default/dashboard?a=1&b=2", "/network/default/dashboard?a=1&b=2"],
    ["?to=/login", "/"], ["?to=/login?redirect=%2Fnetwork%2Fdefault", "/network/default"],
    ["?to=/login?redirect=https://evil.example/", "/"], ["?to=/login?redirect=//evil.example", "/"], ["?to=/login?redirect=/login", "/"],
    ["?to=//evil.example/x", "/"], ["?to=/\\evil.example", "/"], ["?to=https://evil.example/", "/"],
    ["?to=javascript:alert(1)", "/"], ["?to=/access-login?to=/", "/"], ["?to=http://[", "/"],
  ]) assert.equal((await page(search)).to, to, search);
});

test("the page tells a refusal from an outage and never loops", async () => {
  const refused = await page("", { status: 401 }), down = await page("", { status: 503 });
  assert.match(refused.text, /No active UniFi user/);
  assert.match(down.text, /Try again/);
  const again = await page("", { last: Date.now() });
  assert.match(again.text, /did not keep/);
  for (const r of [refused, down, again]) assert.deepEqual([r.to, r.other.hidden], [null, false]);
});
