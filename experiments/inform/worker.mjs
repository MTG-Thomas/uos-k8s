// Unpublished pilot. Bind INFORM to the fixed private HTTP service only.
// A zone rule must independently enforce the pilot source, hostname and
// cf.edge.server_port. No default origin, dynamic destination or fallthrough.
const maxBytes = 1024 * 1024;
const binaryTypes = new Set(["application/x-binary", "application/octet-stream"]);
const origin = "http://uos-inform.uos-lab.svc.cluster.local:8080/inform";
const responseHeaders = {
  "Cache-Control": "no-store, no-transform",
  "X-Content-Type-Options": "nosniff",
};

function reject(status) {
  return new Response(null, { status, headers: responseHeaders });
}

// Deliberately limited to a pilot with one known public IPv4 egress.
function matchesSource(request, source) {
  if (typeof source !== "string" || source !== request.headers.get("CF-Connecting-IP")) return false;
  const parts = source.split(".");
  return parts.length === 4 && parts.every(p => /^(0|[1-9]\d{0,2})$/.test(p) && Number(p) <= 255);
}

export default {
  async fetch(request, env) {
    if (!env.INFORM || !matchesSource(request, env.PILOT_IPV4)) return reject(403);
    if (request.method !== "POST" ||
        request.url !== "http://inform-pilot.example.org:8080/inform") return reject(404);
    const type = request.headers.get("Content-Type")?.toLowerCase();
    if (request.headers.has("Content-Encoding") || !binaryTypes.has(type)) return reject(415);
    const length = request.headers.get("Content-Length");
    if (!request.body || (length !== null && !/^[1-9]\d*$/.test(length))) return reject(400);
    if (Number(length) > maxBytes) return reject(413);

    // The edge can deliver a stream without a Content-Length. Always count
    // actual bytes and bound the allocation even when a length is absent.
    // A byte array lets the runtime set a fixed outgoing Content-Length.
    try {
      const bytes = new Uint8Array(length === null ? maxBytes : Number(length));
      let offset = 0;
      for await (const chunk of request.body) {
        if (offset + chunk.byteLength > bytes.length) return reject(413);
        bytes.set(chunk, offset);
        offset += chunk.byteLength;
      }
      if (!offset || (length !== null && offset !== bytes.length)) return reject(400);
      const reply = await env.INFORM.fetch(origin, {
        method: "POST",
        body: bytes.subarray(0, offset),
        headers: {
          "Content-Type": type,
          "Accept-Encoding": "identity",
        },
        redirect: "manual",
        signal: AbortSignal.timeout(10000),
      });
      const replyType = reply.headers.get("Content-Type")?.toLowerCase();
      if (reply.status !== 200 || !reply.body || reply.headers.has("Content-Encoding") ||
          (replyType !== undefined && !binaryTypes.has(replyType))) {
        await reply.body?.cancel();
        return reject(502);
      }
      return new Response(reply.body, {
        status: 200,
        headers: {
          ...responseHeaders,
          "Content-Type": "application/octet-stream",
        },
      });
    } catch {
      return reject(502);
    }
  },
};
