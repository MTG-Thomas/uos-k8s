# Site Manager and iOS troubleshooting

Use this when the iOS app lists **MTG UnifiOS** but the dashboard stays gray,
a console drops offline, or remote access breaks after an upgrade. The scope
is the enrolled UniFi OS Server 6.0.24 split lab on shared Talos.

## Check before asking for a retry

Run in the `uos-k8s` checkout with Python 3.13, PyYAML, kubectl and the
operator's existing kubeconfig. The [check](../tools/site_manager_check.py)
verifies the cluster UID, namespace, Core labels and vendor image. It needs
read access to the pods and policies and permission to execute the
[bounded diagnostic](../tools/site_manager_core.py) in Core.

```powershell
python -B tools/site_manager_check.py --minutes 60
python -B tools/site_manager_check.py --probe
python -B tools/site_manager_check.py --prometheus
```

The first command summarizes recent logs, current DNS coverage, local HTTPS
and broker state. The default window is 15 minutes, configurable from 1 to
120. The second also sends a single STUN binding request and opens one TCP
connection to TURN. These run only when the seven lab pods are ready, the
Core-only relay policy has the expected shape and both exact IPv4 addresses
match Core DNS. It sends no login, creates no TURN allocation and makes no
Kubernetes changes. The last command prints Prometheus text without active
probes. Combine flags for an active sample.

- **Exit 0** means the observed checks passed. DNS gaps and historical
  timeouts remain visible even after the connection has recovered.
- **Exit 1** identifies a failed check or a requested probe that could not
  run. Read `pods` and `checks` first. A null or omitted check has no result.
- **Exit 2** means the sample was incomplete. Check the context, permissions,
  Core image and whether Core was replaced while the command ran.

Wait for a stable release and seven ready pods. Confirm local HTTPS, an
established broker connection, matching relay policy and DNS, and both
active probes. Then open the console in iOS, wait for real dashboard data,
and refresh it once. Run the check again with `--minutes 2`. A successful
socket check cannot establish that UniFi authorized a TURN allocation or
that a particular phone finished connecting.

## Find the failing step

| Observation | What to check next |
| --- | --- |
| A pod is missing, initializing or terminating | Check the [Talos release](talos.md), pod events, volume attachment and image pulls. Check the database init container before diagnosing Site Manager. |
| Core is running but `launcher_started` is false | The vendor pre-start hook may still be processing the retained data directory. Compare progress and storage health. Avoid force-detaching a volume or repeatedly restarting the pod. |
| `https_system` is false | Check Core startup and local nginx. Network readiness depends on this path too. The public browser redirect alone says nothing about the origin. |
| `core_online` is false or setup is slow | Check Core's HTTPS probe, the device catalog, and the [separate Identity setup test](access.md#when-core-is-online-but-the-owner-sees-the-same-error). A missing flag is unknown. |
| Console offline or `broker_connected` is false | Compare broker DNS and alias coverage with the reviewed TCP 8883 policy. Check the [broker procedure](access.md#keeping-the-site-manager-connection-within-the-lab-policy) before changing pins. The check observes established TCP sockets to 8883. It cannot confirm subscription state. |
| Offers arrive and answers leave, then binding timeouts rise | Check the relay policy, relay DNS and `--probe`. Offers and answers describe signaling. WebRTC still needs a viable route for the session. |
| `dns_gaps` contains entries | Compare `permitted` with `resolved` for that dependency. Zero resolved means lookup failure. Partial coverage can break a later reconnect even when the broker socket is healthy. Review changed destinations in Infra before applying a new snapshot. |
| Relay checks pass but the app remains stuck | Record the UTC attempt time and app version. Compare Wi-Fi and cellular, the same account in [Site Manager](https://unifi.ui.com/) and the [Access-protected console](https://unifi.example.org/). Correlate fresh offers, answers, timeouts and connection state transitions. |

The [UniFi mobile app](https://help.ui.com/hc/en-us/articles/11444786290071-UniFi-Remote-Management-via-Site-Manager)
uses Site Manager for remote sessions. The browser tunnel, Bifrost API and
Network device inform path are separate. Leave inbound device UDP, operator
Access and the inform Worker unchanged when repairing this path.

## Policy ownership and monitoring

Bifrost Infra
owns the live policies. The standalone relay change
targets only split Core. The [Cloudflare relay transports](https://developers.cloudflare.com/realtime/turn/)
observed in the deployed ICE configuration were UDP 3478 to
`stun.cloudflare.com` and UDP and TCP 3478 to `turn.cloudflare.com`.
These use shared service addresses. Review the exact DNS pins before
deployment, on drift and at each vendor upgrade. The check compares named
policy snapshots with current answers. It does not compute the union of
all cluster rules or authorize new destinations.

Use `--prometheus` for an operator-side collector. It writes to stdout only.
Preserve a complete sample on exit 0 or 1 and reject incomplete samples.
Treat the output as gauges. Keep the same time window between samples.

- Alert on stale `uos_site_manager_sample_seconds` or a persistent zero in
  `uos_site_manager_pod_ready` or `uos_site_manager_check_ok`. Skipped checks
  are absent. Review `uos_site_manager_dns_gaps` when it becomes nonzero.
- Compare `uos_site_manager_recent_events` with `uos_site_manager_window_seconds`.
  Event counts are matching lines across clients, not unique sessions.
  Check `uos_site_manager_log_readable` and `uos_site_manager_log_truncated`
  before treating zero events as evidence. Only the last 2 MiB of each
  current log is inspected. Rotation can remove earlier evidence.
- The helper reduces Core cloud and WebRTC logs to counts inside the pod.
  Never attach unfiltered logs, ICE candidates, offers, cookies, identities
  or relay credentials. Keep these checks independent of pod readiness so
  an external service outage cannot remove a healthy local console.

## Incident record

**2026-12-19, 07:06–07:13 UTC.** All seven pods were ready at the time of
the screenshot. Core received and answered five iOS offers. The broker had
an established TCP 8883 connection. The WebRTC log showed paired STUN
binding timeouts, including at 07:11:36 UTC. Core's external egress policy
covered TCP 443 and 8883 and omitted the relay transports. A later hour-long
sample counted six offers, six answers and twelve binding timeouts. Three of
six observed cloud credential addresses matched the TCP 443 snapshot.
Treat that drift as a separate reconnect risk.

**2026-12-19, from 07:26 UTC.** A separate Helm revision 8 rollout replaced
Core. Volume attachment and image pulling preceded the database init check.
During pre-start, Core's local HTTPS listener was unavailable, Network also
failed readiness and Longhorn reported a healthy attached volume. This
outage happened after the original mobile failures.

Helm marked `uos-direct` 0.4.4 failed when its readiness deadline expired.
At 07:42 UTC Core was online and the broker was connected again. By 07:44
all seven pods were ready and Core and Network each had matching current
and target StatefulSet revisions. Helm still showed revision 7 deployed
and revision 8 failed. Record both `helm history` and actual workload state
before deciding whether an upgrade needs recovery. This check leaves Helm
history and the running release untouched. The relay rule was still absent.
The [revision 9 recovery](talos.md#core-readiness-stalls-on-2026-12-19-utc)
recorded the same manifests as deployed without a second restart.

**2026-12-19, 08:27 UTC.** Infra PR #2833
merged as `0e40dd27`. Both relay addresses matched on the operator host
and in Core. At 08:27:38 the standalone `uos-site-manager-relay` policy
was applied to `uos-lab`. Readback matched the server dry run. Only
`split-core-0` matched the selector and all seven pod UIDs stayed unchanged.
No inbound rule or device path changed.

At 08:27:45 `python -B tools/site_manager_check.py --probe --minutes 5`
returned exit 0. Local HTTPS, the broker connection, relay DNS, a STUN
binding response and a TCP connection to TURN all passed. The cloud
credential DNS snapshot still covered three of six answers. No mobile
offer was present in that five-minute window. A fresh session is needed
to verify relay allocation and dashboard loading.

For each new incident record UTC start and recovery times, chart and vendor
versions, the first failed check, a sanitized observation, the linked change
and the result of a fresh session. Keep unverified causes and user acceptance
explicit.
