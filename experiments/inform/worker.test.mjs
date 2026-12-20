import test from "node:test";
import assert from "node:assert/strict";
import worker from "./worker.mjs";

const url = "http://inform-pilot.example.org:8080/inform";
const ip = "192.0.2.5";
const payload = Uint8Array.of(0, 255, 195, 40, 13, 10);
const response = Uint8Array.of(0, 254, 128, 252);

function request(target = url, options = {}) {
  const headers = new Headers({
    "CF-Connecting-IP": ip,
    "Content-Type": "application/x-binary",
    "Content-Length": String(payload.byteLength),
    Cookie: "fixture",
    Authorization: "fixture",
    "X-Forwarded-For": "192.0.2.1",
    "Cf-Access-Jwt-Assertion": "fixture",
  });
  for (const [key, value] of Object.entries(options)) {
    if (value === null) headers.delete(key);
    else headers.set(key, value);
  }
  return new Request(target, { method: "POST", headers, body: payload });
}

function harness(fetch) {
  const calls = [];
  const env = {
    PILOT_IPV4: ip,
    INFORM: { fetch(target, init) { calls.push({target, init}); return fetch(target, init); } },
  };
  return { calls, env };
}

test("one opaque exchange with a single bound service and no browser identity", async () => {
  const { calls, env } = harness(() => new Response(response, {
    headers: { "Set-Cookie": "fixture", "X-Internal": "fixture" },
  }));
  const result = await worker.fetch(request(), env);
  assert.equal(calls.length, 1);
  const [{target, init}] = calls;
  assert.equal(target, "http://uos-inform.uos-lab.svc.cluster.local:8080/inform");
  assert.equal(init.method, "POST");
  assert.equal(init.redirect, "manual");
  assert.deepEqual(init.headers, {"Content-Type": "application/x-binary", "Accept-Encoding": "identity"});
  assert.deepEqual(init.body, payload);
  assert.equal(result.status, 200);
  assert.deepEqual(new Uint8Array(await result.arrayBuffer()), response);
  assert.equal(result.headers.get("set-cookie"), null);
  assert.equal(result.headers.get("x-internal"), null);
  assert.match(result.headers.get("cache-control"), /no-store/);
});

test("reject any other endpoint, route, method, source or invalid frame before dispatch", async () => {
  const { calls, env } = harness(() => new Response(response));
  for (const [req, expected] of [
    [new Request(url, {headers: {"CF-Connecting-IP": ip}}), 404],
    [request(url.replace("8080", "8880")), 404],
    [request(url.replace(":8080", "")), 404],
    [request(url.replace("http:", "https:")), 404],
    [request(url.replace("inform-pilot.", "unifi.")), 404],
    [request(url + "?debug=true"), 404],
    [request(url + "/"), 404],
    [request(new URL("/other", url)), 404],
    [request(url, {"CF-Connecting-IP": null}), 403],
    [request(url, {"CF-Connecting-IP": "192.0.2.6"}), 403],
    [request(url, {"Content-Length": "abc"}), 400],
    [request(url, {"Content-Length": "0"}), 400],
    [request(url, {"Content-Length": "1048577"}), 413],
    [request(url, {"Content-Length": "1"}), 413],
    [request(url, {"Content-Length": "99"}), 400],
    [request(url, {"Content-Encoding": "gzip"}), 415],
    [request(url, {"Content-Type": null}), 415],
    [request(url, {"Content-Type": "application/json"}), 415],
  ]) assert.equal((await worker.fetch(req, env)).status, expected);
  assert.equal((await worker.fetch(request(), {})).status, 403);
  assert.equal((await worker.fetch(request(), {INFORM: env.INFORM})).status, 403);
  assert.equal(calls.length, 0);
});

test("streaming ingress has the same byte limit without Content-Length", async () => {
  const { calls, env } = harness(() => new Response(response));
  const req = request(url, {"Content-Length": null});
  const streamed = body => new Request(url, {method: "POST", headers: req.headers, body});
  assert.equal((await worker.fetch(req, env)).status, 200);
  assert.deepEqual(calls[0].init.body, payload);
  assert.equal((await worker.fetch(streamed(new Uint8Array(0)), env)).status, 400);
  assert.equal((await worker.fetch(streamed(new Uint8Array(1048577)), env)).status, 413);
  assert.equal(calls.length, 1);
});

test("no redirect, cache, login page, origin error body or retry", async () => {
  for (const reply of [
    () => Response.redirect("https://example.org/"),
    () => new Response("login", {headers: {"Content-Type": "text/html"}}),
    () => new Response(null),
    () => new Response("{}", {headers: {"Content-Type": "application/json"}}),
    () => new Response("internal", {status: 500}),
    () => new Response(response, {headers: {"Content-Encoding": "gzip"}}),
    () => {throw new Error("connection failed");},
  ]) {
    const { calls, env } = harness(reply);
    const result = await worker.fetch(request(), env);
    assert.equal(result.status, 502);
    assert.equal(await result.text(), "");
    assert.equal(calls.length, 1);
  }
});
