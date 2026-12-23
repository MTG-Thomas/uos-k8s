# Operator access and device traffic

Use `unifi.example.org` for the browser console and Bifrost API. Keep the device inform
hostname separate. The browser speaks HTTPS to Core. A device speaks to the
Network application. The MongoDB tunnel in this chart
connects Network to its database and has no role in Cloudflare access.

## Console

The Bifrost Infra overlay
owns the operator hostname `unifi.example.org`, the tunnel and
the two namespaced policy boundaries. No changes to the vendor image are
required. The connector checks the Cloudflare Access audience and verifies
Core's certificate for `unifi.local` while sending the public Host header.
An owner-only Access application must cover all paths before publishing DNS.
The operator can still use [local access](talos.md#access-the-existing-release)
if the edge or the connector fails.

1. The owner signs into the company's Entra ID at Access, then uses their own UI
   account inside UniFi. Avoid a shared credential. A new console can be
   claimed by its first administrator. Never grant team access before the
   owner confirms setup and recovery access.
2. Grant the approved Entra AdminAgents group browser access only after
   claiming the console. Give each person a separate UniFi role with the
   permissions needed for their work. Test member and non-member behavior
   through Access, then verify a person with no UniFi role cannot administer
   the console. Remove access at both layers during offboarding.
3. [Site Manager](https://help.ui.com/hc/en-us/articles/115012240067-Enabling-UniFi-Remote-Management)
   establishes a separate cloud management path. The optional lab egress
   policy normally permits TCP 443 and 8883 to specific DNS answers for the release's
   account and remote management services. Refresh after addresses change.
   It does not enable discovery or grant arbitrary inbound connections.
   The iOS app also needs a working WebRTC path. See the
   [Site Manager checks](site-manager.md) for the optional Core-only relay
   rule, DNS drift detection and how to verify an actual mobile session.

### When setup reports no internet connection

The owner can reach the Cloudflare sign-in page while Core still reports
`hasInternet=false`. In 6.0.24, Core tries ping first and falls back to an
HTTPS HEAD request to `https://ui.com`. A timeout on that request prevented
UI account setup even when the account service and MQTT broker were reachable.

Check `/data/unifi-core/logs/system.log` in Core for the failed destination.
Use the Infra connectivity procedure
to compare the current DNS answers with the Core TCP 443 policy. Confirm
`hasInternet=true` through the HTTPS system API before retrying. The internal
HTTP API omits that field. That result describes Core only. Check Identity
separately before asking the owner to retry.

### When Core is online but the owner sees the same error

Core turns Identity error `680005` into the same no-internet message.
On 6.0.24 two failed `/api/auth/login` requests lined up with one-second
timeouts in Identity's `/api/v2/login_by_setup` handler. Compare timestamps,
status codes and latency only. Login logs can contain sensitive input.

Identity runs a separate TCP connectivity test. Its targets include
`sso.ui.com:80`. From the Identity pod, TLS worked on all four SSO addresses
while TCP 80 timed out on each. Use the
Identity setup procedure
to temporarily allow that destination during owner enrollment. Check the TCP
connection without sending data and verify TLS separately. Keep the other
probe destinations blocked. This rule permits traffic to shared IP addresses
and has no automatic expiry.

Confirm ownership and Site Manager registration with the owner, then remove
the temporary rule and verify sign-in again. Remove the rule if enrollment
is abandoned. Keep Access restricted to the owner until setup is confirmed.

### When the console is online but setup stalls

In 6.0.24 the HTTPS system handler waits for device metadata. Once Core
goes online it tries to refresh the bundled catalog from
`https://static.ui.com/fingerprint/ui/public.json`. A failed refresh can
delay the response for several seconds. The Network readiness script checks
that same HTTPS response with a two-second deadline.

Compare `/api/system` over HTTPS with `/api/ping` and `/proxy/network/status`.
If only the system response is slow, look for catalog timeouts in
`/data/unifi-core/logs/fingerprint.log` and compare the current DNS answers
with the Core HTTPS policy. Verify that Core saves the catalog and repeat
the timing checks after a refresh. Keep the readiness deadlines intact.
The [Talos rollout](talos.md#setup-connectivity-on-2026-12-18-utc) records
the observed symptoms and recovery.

### Keeping the Site Manager connection within the lab policy

During setup on Talos, the MQTT broker returned different addresses across
30-second DNS cache windows. TLS worked on an allowed address while a fresh
lookup timed out. Expanding the firewall to a cloud provider's whole network
would also let Core reach unrelated systems.

For this lab, `uos-direct` 0.4.1 can set `siteManagerMqttIPv4` to one or two
addresses. The default empty list follows DNS. The override adds
[host aliases](https://kubernetes.io/docs/tasks/network/customize-hosts-file-for-pods/)
only to split Core for the broker and its AWS IoT target in 6.0.24. The
application still uses its original hostnames and validates TLS. The chart
creates no egress permission. A client using its own DNS resolver can ignore
these aliases. Test a real Site Manager session after onboarding.

1. With the approved Infra overlay, check DNS from Core with
   `dig +noall +answer nca-iot-us-west-2.svc.ui.com` and for its CNAME target.
   Use `dig` again after the TTL. The Infra renderer uses the system resolver,
   so it sees existing aliases while they are set. Check the release's
   production endpoint names again on every upgrade.
2. Select only public addresses returned for this broker. Validate the
   exact Core egress snapshot with the Infra runbook. Allow only the chosen
   /32s for TCP 8883. For each candidate use
   `openssl s_client -connect <address>:8883 -servername nca-iot-us-west-2.svc.ui.com -verify_hostname nca-iot-us-west-2.svc.ui.com -verify_return_error -brief </dev/null`
   from Core. Stop on any verification error.
3. Supply the addresses in a local Helm values override as
   `siteManagerMqttIPv4: ["<first-ip>", "<second-ip>"]`. Keep the existing
   site profile and credential references. Compare all rendered resources
   with the installed release and run a server dry run. Only Core's pod
   template should change. A rollout briefly interrupts the UI. Verify the
   Core certificate, ownership state, Network proxy and broker by hostname
   afterward. Reopen the loopback forward if needed.
4. These are temporary addresses. Check them before enrollment, on any
   reconnect failure and before an upgrade. Once an address retires, it can
   be reassigned. Remove stale entries from both the override and policy.
   To return to DNS, explicitly set `siteManagerMqttIPv4: []` and refresh
   the policy. For continuous use prefer a DNS-aware egress gateway that
   follows the broker hostname. Do not rely on static IPs indefinitely.

### Personal identities

[UniFi Fabrics](https://help.ui.com/hc/en-us/articles/28692158912279-Adding-Admins-in-UniFi)
can map identity provider groups to administrator roles. Start with a separate
pilot group and just this site. First check the owner and existing Fabric
membership in Site Manager. Review the required Entra consent and licensing.
[Ubiquiti's Entra guide](https://help.ui.com/hc/en-us/articles/30968066908439-Integrating-Microsoft-Entra-with-UniFi-Fabrics)
requires P1 or P2 for group synchronization. Leave **Enforce IdP Authentication**
off. It can affect other UI services across the entire email domain. Cloudflare
Access does not provision UniFi accounts.

The first-install runtime check expects `notSetup` and should end at owner
claim. Keep the checks for the pinned image, per-role connectivity, volume
bindings and replicas. Validate a configured console using its authenticated
UI, including Network, role restrictions and live updates. Do not reset it
to make a fresh-install test pass.

## Per-person login

Cloudflare forwards the signed-in person in `Cf-Access-Jwt-Assertion`. UOS
Server 6.0.24 has no documented login for that. The chart's opt-in
[`accessLogin`](../lab/README.md#sign-in-with-cloudflare-access) adds one: it
[validates the assertion](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)
and has Core start an ordinary session for the one active UniFi user with the
same email. Without it, each person signs in twice.

Keep individual UI accounts and least-privilege UniFi roles. The option
creates no user and grants no role, but a person with a matching UniFi
account no longer enters UniFi's own password or MFA. Access then carries
that whole decision, so require MFA there. Never trust the email header, or
the assertion without checking its signature, issuer, audience and expiry.
Site Manager remains a separate sign-in path. Check offboarding on both paths
using a test operator. Do not share an owner session.

For this deployment, first evaluate a company-owned
[UniFi MSP Account](https://help.ui.com/hc/en-us/articles/44228713049879-Multi-Tenant-Customer-Management-With-an-MSP-Account).
It supports centralized IdP integration and delegated customer access.
Confirm eligibility for this server-only lab in Site Manager, then test
one technician with a read-only role and remove them. The MSP guide does
not guarantee that the local console UI will accept the Entra login.

For direct [Fabric IdP binding](https://help.ui.com/hc/en-us/articles/30967924245527-Binding-an-Identity-Provider-IdP-To-A-UniFi-Fabric),
the published requirements include a qualifying console within the Fabric.
UOS Server alone is absent from that list. That console hosts the Fabric's
Identity Sync Service, which Core sets up only with a handoff token from
the cloud ([analysis](../experiments/directory/README.md)). Check for an
existing eligible console in the same trust boundary before considering
additional hardware. The console's own **Admins & Users > Directory** sync
is separate and needs the chart's `directory` mode.
Keep [Entra enforcement](https://help.ui.com/hc/en-us/articles/30968066908439-Integrating-Microsoft-Entra-with-UniFi-Fabrics)
off. Its domain-wide effect extends beyond this lab to other ui.com logins.

## Bifrost machine access

The approved Infra change
places a separate Access app on `/proxy/network/integration` and its
descendants. It allows all methods subject to the UniFi key's own grants.
The connector checks the machine audience for that path and the browser
audience elsewhere. Keep the operator policy and the final 404 intact.
Use the Infra runbook
for rotation, readback and rollback.

Bifrost must send the dedicated Access client ID and secret plus the local
UniFi API key on each request to this exact HTTPS endpoint. Keep redirects
disabled, verify TLS, and keep all three values out of logs. Test anonymous
denial, rejection of the service token alone by UniFi, and an authenticated
GET of `/proxy/network/integration/v1/sites`. Check the same service token
cannot open the browser UI. A read cannot prove support for a write.

Apply operator permissions and record the human initiator in Bifrost.
UniFi sees the integration principal for these requests. Device traffic
and Site Manager use separate paths.

## Device inform pilot

See the [public HTTP check and incident record](../experiments/inform/README.md)
before sending device traffic. Only a POST to
`http://inform-pilot.example.org:8080/inform` with no query is exempt
from the zone's HTTP redirects. The pilot accepts any source, with
per-IP and shared budgets at each Cloudflare location. The offline
fixture still models a single source. Neither path provides device STUN.

The 6.0.24 Network pod listened on TCP 8080 and UDP 3478. The headless
`split-network` Service has only the internal TLS peer ports 18080 and 18081.
The pilot uses a separate ClusterIP, `uos-inform`, with one TCP port.
The inform overlay permits the dedicated connectors in `uos-lab-inform`
to reach Network on TCP 8080. It publishes no UDP listener, console,
database or peer port. Site Manager's outbound relay permission for Core
does not satisfy device STUN.

**Preferred pilot.** Route a test site's management subnet to a stable private
address using an existing site VPN. Give a dedicated internal Service a stable
address reachable across that route. Select the `split` Network pod only,
forward TCP 8080 and UDP 3478, and limit the firewall and NetworkPolicy to
the approved source ranges. Confirm the source address the pod actually sees
after any NAT. Use a dedicated DNS name and configure the controller's
advertised inform host consistently. A public LoadBalancer, a pod IP and a
new route to the whole cluster would all exceed this scope.

[Ubiquiti's Layer 3 procedure](https://help.ui.com/hc/en-us/articles/204909754-Remote-Adoption-Layer-3)
uses `http://<device-host>:8080/inform`. Its
[port reference](https://help.ui.com/hc/en-us/articles/218506997-Required-Ports-Reference)
also lists UDP 3478 for STUN. A successful HTTP request alone cannot prove
adoption and ongoing connectivity.

**If sites have no private route.** A site-local relay could receive device HTTP
locally and authenticate to an HTTPS origin over a separate tunnel. This
keeps the device's HTTP leg on the management subnet and the service credential
off the device. Resolve UDP separately. The public pilot instead uses
a [Workers VPC service](https://developers.cloudflare.com/workers-vpc/)
for the private HTTP hop. The Worker rejects unexpected origin replies,
does not replay requests, and keeps device bodies out of Worker logs.
The device-to-edge leg is still HTTP. Confirm a real device's exact
request reaches the intended route before relying on it.

No device endpoint is part of the UI rollout. Before an authorized device
pilot, identify a disposable device, rollback owner and lab subnet. Test the
initial inform, subsequent provisioning, STUN, continued heartbeats, a Network
pod move, reconnect, and return to the prior controller. Verify access to
the UI, databases and peer ports stays denied from the device subnet.
