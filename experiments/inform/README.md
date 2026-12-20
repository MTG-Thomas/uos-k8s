# Device inform pilot

The code here is an offline fixture. The deployed Worker source
and Talos release procedure
live in Bifrost Infra. The [operator console](../../docs/access.md) and
[Site Manager relay](../../docs/site-manager.md) use separate paths.

## Backup Circuit and MTG Office pilot

**Live from MTG Office WAN1 only.** The DNS-only A record for
`inform.example.org` points to Backup Circuit WAN1 with a 300-second TTL.
The MX, both LoadBalancer Services and the pilot ingress policies restrict
the source to the Office public IPv4 /32. The direct HTTP hop is cleartext.
The separate Worker at `inform-pilot.example.org` still handles HTTP only.

| Traffic | Backup Circuit VLAN 1 | Talos destination |
| --- | --- | --- |
| `http://inform.example.org:8080/inform` | 10.20.30.240 TCP 8080 | Two HTTP filter replicas, then the internal inform Service |
| STUN to the same hostname | 10.20.30.241 UDP 3478 | The ready UniFi Network pod |

The MetalLB runbook
and Office overlay
cover the release. The MX excludes the two addresses from DHCP so that
MetalLB can move them between eligible workers. Neither address is tied
to a fixed DHCP client. Check the Office source and DNS after a WAN change.

### Acceptance on 2026-12-20 UTC

- On the LAN, the HTTP filter rejected a text POST with 415. The UDP
  response matched the transaction and the test host's mapped address.
  After withdrawal of the announcing HTTP replica, a different worker
  announced the address within 3.5 seconds of the start of the check.
  Both probes passed again after recovery. STUN ownership stayed put.
  Application downtime was not measured.
- After switching to the Office /32, the former LAN test host timed out on
  both listeners. Only then did the Provider workflow install the forwards.
- From MTG Office, DNS matched Backup WAN1, a text POST returned 415
  without redirect and the STUN binding mapped to Office WAN1. At 02:11:00
  UTC one deliberately invalid binary POST returned 400 without redirect.
  The Network log gained one matching invalid-magic event, proving delivery
  through the proxy. No device was adopted or moved. Adoption, provisioning
  and reconnection remain unverified.
- On 2026-12-20 an [emulated AP and switch](../emulator/README.md) adopted,
  provisioned, went ONLINE, took a restart and were removed over this path.
  An emulated gateway went ONLINE once Network could reach `ips.svc.ui.com`
  and `config.ubnt.com`. Real firmware and recovery after a Network move
  to another worker remain unverified.

To withdraw, remove and verify the two exact MX forwards first, then remove
the direct A record. Follow the overlay's withdrawal procedure to remove
the Services, confirm their announcements are gone and remove only the
pilot resources. Verify the addresses have left the LAN before releasing
the DHCP exclusion. Keep the shared Worker, ClusterIP and MetalLB release.

### Before enabling the MX forwards

The Provider workflow in meraki-uos-edge
checks for conflicting allocations. Its initial inspection stopped before
writing because 1,000 DHCP events covered less than 31 days. Version 0.1.1
checks older pages during inspection, confirmation and readback. If that
history cannot be checked, stop before claiming either address. Even a
clean history needs a LAN conflict check for silent static hosts.

**2026-12-19 preflight.** After the pagination fix
was deployed, the Provider inspection returned `DHCP event history` and
withheld confirmation. A separate read-only search of the Backup Circuit
appliance log matched these lease events. Times are UTC.

| Proposed IP | 2026-12-01 | 2026-12-02 |
| --- | --- | --- |
| 10.20.30.240 | 05:29:58.261193 | 06:03:07.536377 |
| 10.20.30.241 | 05:30:09.287782 | 06:03:18.570601 |

Neither address had a matching client record in the 31-day inventory
or answered ARP from the test host. The MX reported a one-day lease term
at inspection time. These observations cannot determine the terms of a
past lease. The diagnostic returned partial history, so use its positive
matches to investigate conflicts and the full workflow to check clearance.
Do not infer that a silent address is free. At this checkpoint the pools,
forwards and direct DNS record had not been applied.

### Reading the DHCP conflict report

Version 0.1.2
recognized all four approved lease records above and still withheld
confirmation. The 0.1.3 inspection
completed on 2026-12-20 at 00:51 UTC. It reported nine more matches per
address. The first eight per address were distinct VLAN 1 leases, one per
day from November 23 through 30 UTC. The last match for each address was
outside the sample. Neither address was reserved or forwarded.

Run the registered Provider workflow with `action=inspect`. Keep the full
result private because it contains WAN addresses and action confirmations.

- `reviewed_lease_count` tracks the original four records for audit only.
  Use `aged_lease_count` and `latest_aged_lease_utc` to check lease age.
- For each IP in `blocking_dhcp_events`, compare `count` with the length of
  `sample`. A missing sample does not clear a conflict. Check event type,
  VLAN, exact UTC timestamp and `repeated_key` before attributing a match.
- The empty `unobserved_pair` meant the scan found no adjacent alternative
  after filtering history and configuration. It could not establish whether
  individual addresses were available.

Version 0.1.4
checked all 22 records, including the two outside the earlier sample.
Each was a distinct VLAN 1 lease older than both the current one-day
term and any duration included in the event. The newest was December 2
at 06:03:18.570601 UTC, older than even a one-week lease. The workflow
still checks 31 days of client and DHCP history. Require a fresh clean
inspection, reservation confirmation, LAN check and static inventory
review before excluding addresses.

Two inspections reported a client-history conflict after the announcements
went live. Each time, the LAN neighbor entries for both addresses matched
their respective announcing workers. A separate MX lookup then showed the
workers at their node IPs and no matching pilot client. The original client
identities were unavailable, so the cause remains uncertain. Stop writes
on a conflict, compare the current L2 owners, LAN neighbors and MX records,
and require a new clean inspection. Never discard a match solely because
the address is already reserved.

### Checking the staged Services

After verifying the DHCP exclusion and applying the staged Services, run
the [read-only Talos check](../../tools/office_edge_check.py) from this repo.
Use the first command during the LAN test and the second after replacing
that source with the Office WAN. Only one should match the current stage.

```powershell
python -B tools/office_edge_check.py --lan-test
python -B tools/office_edge_check.py --office-wan $OfficeWan
```

The check verifies the cluster UID, each assigned IP, port and source
range, and the ingress rules in the two pilot policies. It prints the
ready nodes and the MetalLB owner without printing the WAN address.
Exit 1 means a check failed. Exit 2 means the read was incomplete.
Other policies are additive, so always test the old LAN source again
after the switch. It must lose access to both listeners.

| Check | Expected state | What to inspect on failure |
| --- | --- | --- |
| `assignment` and `service` | TCP 8080 on 10.20.30.240 and UDP 3478 on 10.20.30.241, each using local endpoints | Pool selection, assigned address, port and external traffic policy |
| `source` and `ingress` | The Service and pilot policy each admit the expected single IP | Rendered source, additional ingress peers and pod selectors |
| `backends` | Two HTTP pods on separate nodes and one ready Network pod for STUN | EndpointSlices, readiness and pod placement |
| `local_owner` | One speaker advertises each Service from a node with a ready endpoint | MetalLB ServiceL2Status and local endpoint on the same node |

HTTP ownership can move between the two proxies. STUN still depends on
the single Network writer. A proxy move does not test Network recovery.

### From the Office after forwarding

From an MTG Office machine using its normal WAN egress, supply both
verified public IPv4 addresses to the [pilot check](../../tools/office_pilot_check.py).

```powershell
python -B tools/office_pilot_check.py --backup-wan $BackupWan --office-wan $OfficeWan
```

The check prints only three results. A null result means the network
check was skipped. No credentials or device frames are sent.

| Result | What a pass shows | If it fails |
| --- | --- | --- |
| `dns_matches_backup` | The only resolved address for `inform.example.org` is Backup WAN1. | Check the DNS-only record, local DNS and both WAN identities. A failure stops traffic before either probe. |
| `inform_filter` | A synthetic text POST on TCP 8080 gets 415 without redirection. | Check the MX source filter, the HTTP service's L2 announcement, ready endpoints and request filter. |
| `stun_office_mapping` | A single UDP 3478 binding reply matches the fresh transaction and reports Office WAN1 as the mapped IPv4 address. | Check the Office egress path, UDP forward, service's local Network endpoint, policy and return path. A timeout alone cannot locate the fault. |

HTTP 415 exercises only the request filter. Verify forwarding separately
by correlating a controlled invalid binary frame with one Network event.
For UDP the test checks a [STUN binding](https://www.rfc-editor.org/rfc/rfc8489.html)
and accepts either IPv4 mapped address format. Site Manager's outbound
relay check measures a different connection. Adoption and continued
provisioning still need a real, approved test device.

### A STUN timeout with a healthy UDP listener

The Network server logged `Message attribute change request is not set`
for a 20-byte binding request, even on loopback. The same server answered
a 28-byte request carrying [CHANGE-REQUEST](https://datatracker.ietf.org/doc/html/rfc3489#section-11.2.4)
with both flags clear. This asks the server to keep its reply address and
port. The Office probe includes that attribute and still verifies the
transaction and mapped address. Check the Network server log at the probe
time before changing ingress policy in response to a timeout.

## Live pilot on 2026-12-19

Worker 0.1.0 from Bifrost Infra `4bf4078e`
is forwarding. Production reported version `<worker-version>`
at 100% on the custom domain only. The public device hop is cleartext HTTP.
Any source can POST to the exact URL. At each Cloudflare location the
limits are 120 requests per minute per IP and 600 per minute shared.
Devices behind the same NAT share a budget. Each binary frame is limited
to 1 MiB. A device is still responsible for authenticating to Network.

1. `bifrost-talos-uos-inform` uses the `INFORM` Workers VPC service
   `<vpc-service-id>`. It is pinned to HTTP 8080 on
   `uos-inform.uos-lab.svc.cluster.local` through dedicated tunnel
   `<tunnel-id>`.
2. Two ready connectors on separate Talos nodes in `uos-lab-inform`
   registered four QUIC connections each. The tunnel has no public origin.
3. The `uos-lab/uos-inform` ClusterIP selected only `split-network-0`.
   The overlay permits only connector-to-Network TCP 8080 for this path.

After deployment all 18 release checks passed. One intentionally invalid
12-byte binary POST produced one new tunnel request, one TCP session,
a connector peer on Network port 8080, and one invalid-inform event in
Network's server log. The Worker returned an empty, non-cacheable 502 as
expected. All 15 repeatable checks below passed afterward. No real frame
was used. Adoption, provisioning, STUN and continued device connectivity
still need a separately approved device test.

## Check the public HTTP path

Run `python -B tools/inform_check.py` from the repository root. The
[check](../../tools/inform_check.py) sends a small text POST with no
credentials to `http://inform-pilot.example.org:8080/inform`. It never
follows redirects or sends a binary device frame. Exit 0 requires a
non-cacheable 415 from the exact route, a non-cacheable 404 over HTTPS
and a 301 to the matching HTTPS URL for a GET, other paths, queries
(even an empty `?`), an encoded path, a trailing slash, port 80 and port
8880. Add `--zone` to check the two helpdesk destinations and HTTP upgrades
for the console, API and Bifrost. These extra checks only send GET requests.
Exit 1 means to hold device testing. These checks also work when the
Worker has no origin. They cannot establish that forwarding or adoption
works.

## Initial redirect failure

**2026-12-19, 08:48 UTC.** Infra PR #2825
merged as `4bf4078e`. Cloudflare served Worker version
`<worker-version>` on the pilot hostname with previews
and workers.dev disabled. The Worker was configured to allow any source
with limits of 120 requests per IP and 600 shared per minute at each
Cloudflare location.
The staged release had only these rate limit bindings and no VPC service.

Both the text POST and a short synthetic binary POST returned HTTP 301
to HTTPS, dropping the port. HTTPS reached the Worker and returned 404.
The text check reported `device_post_redirected`. Zone-wide Always Use
HTTPS was on. No request reached UniFi and the Talos connector was left
uninstalled. Verify the HTTP path before attaching a private origin.

## Zone HTTPS policy

**2026-12-19.** The owner approved one exception to the HTTPS upgrade.
The two existing helpdesk rules still take priority, sending the root to
Halo's portal and retaining the path elsewhere. The last rule in the
zone's Single Redirects ruleset is `mtg_https_except_uos_inform_8080`
(`ef192b105750468198908ca329785ffa`). It sends an HTTP 301 to
`concat("https://", http.host, raw.http.request.uri.path)` with query
preservation enabled. The filter checks both the raw and normalized URI.

```text
(not ssl and not (http.host eq "inform-pilot.example.org" and cf.edge.server_port eq 8080 and http.request.method eq "POST" and raw.http.request.uri eq "/inform" and http.request.uri eq "/inform"))
```

Matching only a normalized path could allow other
spellings or requests with queries. The [edge port](https://developers.cloudflare.com/ruleset-engine/rules-language/fields/reference/cf.edge.server_port/)
is independent of the origin port. Cloudflare can normalize a dot segment
in the redirect destination. The test POST to `/x/../inform` got a 301 to
HTTPS `/inform`, and never reached the device handler over HTTP.

The replacement was validated, appended and read back while Always Use
HTTPS was still on. After switching it off, two passes of 18 checks
confirmed the exception, redirects and HTTPS refusal. The isolated Worker
returned an empty 503 for a synthetic binary POST before any origin existed.
The dashboard switch now reports **off**. Check the active rule and traffic
before treating that setting alone as drift.

**Restore zone-wide enforcement first** if the rule is missing, disabled,
misordered or too broad. Turn Always Use HTTPS on, confirm the setting and
verify the exact HTTP POST now returns 301 to HTTPS. The check should report
`device_post_redirected` in this state. Only then remove the pilot redirect
rule if retiring it. Never replace the whole ruleset or remove either
helpdesk rule. Recheck the zone redirects before detaching the Worker
domain. To stop forwarding alone, redeploy the reviewed Worker in
`edge` mode without the service binding and verify an empty 503 for an
invalid synthetic binary POST.

## Trace a failed inform

Use the HTTP check first. Look at which case failed before restarting
anything. Never log a device payload or replay a captured inform.

| Observation | Next check |
| --- | --- |
| The exact text POST redirects | Check Always Use HTTPS, the raw URI and edge port in the redirect filter. Stop before connecting an origin. |
| A negative case reaches the Worker over HTTP | Restore zone enforcement and check rule order, enabled state and expression. |
| The exact POST returns 429 | Check shared NAT and location budgets. Let the window expire before testing again. |
| Text returns 503 | Check the two rate limit bindings. Rate limiter failures close the endpoint. |
| Text returns 415 and synthetic binary returns 503 | Check whether the production version has the `INFORM` binding. This is expected in edge mode. |
| Binary returns 502 | Verify the active VPC service, two ready connectors, QUIC sessions, DNS, Service endpoints and controller logs. A transport error and a rejected frame look alike externally. |

Check the tunnel configuration for one catch-all `http_status:404` and no
published hostname. [Cloudflare's configuration API](https://developers.cloudflare.com/api/tunnels/config/methods/get/)
reports `warp-routing.enabled` according to assigned routes. This tunnel
returned false before binding despite the flag in the submitted JSON.
Do not add a private prefix to resolve that difference. Verify the
[Workers VPC service](https://developers.cloudflare.com/workers-vpc/configuration/vpc-services/)
by tunnel ID, hostname and the sole HTTP port. For evidence, correlate one
synthetic request with connector counters and a new connection from one
of the connector pods to Network on 8080. Keep metrics private.

## Device deployment options

Use a routed management network for the first device. Point private DNS at
a stable internal address forwarding TCP 8080 and UDP 3478 to Network.
Restrict it to the pilot management subnet. Confirm source addresses after
NAT and advertise the same reachable hostname from Network. Do not point
devices at the console hostname, pod IP or the internal mTLS peer ports.

Cloudflare [accepts HTTP on port 8080](https://developers.cloudflare.com/fundamentals/reference/network-ports/).
That does not guarantee a device POST reaches a Worker unchanged.
An HTTP redirect or a browser challenge can break adoption. Preserve the
zone policy. To keep cleartext HTTP local at sites without private routing,
put a relay on the management VLAN to receive device HTTP locally and
originate a separate authenticated
HTTPS request to the edge. It needs its own credentials and a different
HTTPS handler. Never reuse the Bifrost token or owner session for devices.

## What the fixture proves

Run the dependency-free tests with Node 22 or later. To exercise the
Workers runtime locally, add Miniflare 4 in a disposable directory.

```powershell
node --test experiments/inform/worker.test.mjs
npm install --no-audit --no-fund --ignore-scripts --prefix ./build/inform-validation --no-save miniflare@4.20260730.0
$env:NODE_PATH="$PWD/build/inform-validation/node_modules"
node --test experiments/inform/runtime.cjs
```

[The fixture](worker.mjs) accepts only one proposed hostname, HTTP port
8080, POST, exact path `/inform`, one configured public IPv4 source and a
nonempty binary body up to 1 MiB. The allowed MIME types and size are trial
limits pending device validation. It counts bytes even if the runtime omits
Content-Length. It sends a fixed-length body once to the fixed `INFORM`
service. It does not copy inbound authentication, forward cookies, follow
redirects, retry or log the payload. It accepts a 200 response with a
body and either a binary or absent content type. Other responses fail closed.
The local workerd test uses an echo Worker in place of a private binding.
It cannot validate real DNS, public port delivery, NAT, adoption or STUN.

## Requirements for a separately approved live test

1. Start with a disposable device and a rollback owner. Record current
   management reachability and inform host. Confirm firewall and private DNS
   scope. For any edge test, independently constrain host, source, port
   (`cf.edge.server_port`), method and path. Apply rate limits at the edge.
   A Worker header check alone cannot establish device identity.
2. For the HTTP hop, bind a [Workers VPC Service](https://developers.cloudflare.com/workers-vpc/configuration/vpc-services/)
   to a dedicated connector reaching only the Network pod's proposed
   `uos-inform.uos-lab.svc.cluster.local` Service on TCP 8080. Set the
   port on the binding itself. The binding overrides the URL's port.
   Restrict both connector egress and pod ingress. Verify no fallback
   origin or alternate route exposes the UI, peer listeners or databases.
3. Solve UDP independently. The [new UDP handler](https://developers.cloudflare.com/workers/runtime-apis/handlers/connect/)
   can answer inbound flows. It has no outbound UDP socket to forward STUN.
   [Spectrum plan limits](https://developers.cloudflare.com/spectrum/protocols-per-plan/)
   exclude this Free zone. On an eligible plan a
   [virtual network origin](https://developers.cloudflare.com/spectrum/get-started/)
   can route private UDP. Test whether proxying changes the mapped endpoint
   before trusting STUN. A site VPN avoids this extra proxy.
4. Follow [Layer 3 adoption](https://help.ui.com/hc/en-us/articles/204909754-Remote-Adoption-Layer-3).
   Verify DNS, time sync, adoption, second inform, provisioning, UDP 3478
   in both directions, heartbeats, a pod move and reconnect. Check for
   additional required paths by metadata only. Keep discovery local.
   Speed tests and guest portals need separate review if requested.
   Use the [port reference](https://help.ui.com/hc/en-us/articles/218506997-Required-Ports-Reference).
5. Restore the previous device target and confirm it reconnects. Remove
   pilot DNS, routes, bindings and policies. Verify normal operator access
   still works and the device network cannot reach any management endpoints.
