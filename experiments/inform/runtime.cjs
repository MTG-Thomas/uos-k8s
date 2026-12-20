// Optional local integration test. Requires Miniflare 4 and uses no real device.
const assert = require("node:assert/strict");
const test = require("node:test");
const path = require("node:path");
const { Miniflare } = require("miniflare");

test("workerd preserves a binary POST on :8080 through a mock private binding", async t => {
  const source = "192.0.2.5";
  const payload = Uint8Array.of(0, 255, 128, 13, 10, 0);
  const app = new Miniflare({
    host: "127.0.0.1",
    cf: false,
    workers: [
      {
        name: "intake",
        compatibilityDate: "2026-07-01",
        modules: true,
        scriptPath: path.join(__dirname, "worker.mjs"),
        bindings: { PILOT_IPV4: source },
        serviceBindings: { INFORM: "echo" },
      },
      {
        name: "echo",
        compatibilityDate: "2026-07-01",
        modules: true,
        script: `
          export default {
            async fetch(request) {
              if (request.url !== "http://uos-inform.uos-lab.svc.cluster.local:8080/inform" ||
                  request.method !== "POST" || request.headers.get("Content-Length") !== "6" ||
                  request.headers.has("Authorization") || request.headers.has("Cookie")) {
                return new Response(null, {status: 400});
              }
              return new Response(await request.arrayBuffer(), {
                headers: {"Content-Type": "application/octet-stream", "Set-Cookie": "fixture"}
              });
            }
          }
        `,
      },
    ],
  });
  t.after(() => app.dispose());
  const post = port => app.dispatchFetch("http://inform-pilot.example.org:" + port + "/inform", {
    method: "POST",
    body: payload,
    headers: {
      "CF-Connecting-IP": source,
      "Content-Type": "application/octet-stream",
      "Cookie": "fixture",
      "Authorization": "fixture",
    },
  });
  const res = await post(8080);
  assert.equal(res.status, 200);
  assert.deepEqual(new Uint8Array(await res.arrayBuffer()), payload);
  assert.equal(res.headers.get("Set-Cookie"), null);
  assert.equal((await post(80)).status, 404);
});
