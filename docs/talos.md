# UniFi OS Server on shared Talos

This lab targets `shared-services` on the `talos-lab` context, namespace `uos-lab`, Helm release `split`. The base release has no public Service, DNS record or ingress. The [optional operator access overlay](access.md) covers owner enrollment, Cloudflare Access and Site Manager. Keep devices and existing consoles out of the lab. The shared cluster also runs CI.

## Access the existing release

Open [the first-run console](https://127.0.0.1:14443/) on the operator machine. The console uses a self-signed certificate. If the forward ends after a Core replacement or a workstation restart, reopen it in a terminal. Keep it on loopback.

```powershell
$k = @('--kubeconfig', (Join-Path $HOME '.kube/config'), '--context', 'talos-lab', '-n', 'uos-lab')
if ((kubectl @k get ns kube-system -o 'jsonpath={.metadata.uid}') -ne '00000000-0000-0000-0000-000000000000') { throw 'Cluster mismatch' }
kubectl @k get pods,pvc -o wide
kubectl @k port-forward pod/split-core-0 --address 127.0.0.1 14443:443
```

## First rollout on 2026-12-17

Helm reported release `split` revision 1 deployed with `uos-direct` 0.4.0 and UniFi OS Server 6.0.24. The local chart came from `998d1d3`. Infra PR 2772 added the site profile and private publisher. Azure tried to write two federated credentials concurrently even though its preview showed only one create. PR 2776 ordered the writes. The deployment used Infra main `cf343500`. The following preview showed four unchanged resources.

| Worker | Application pods | Worker zone |
| --- | --- | --- |
| `worker-a` | Core, MongoDB | zone-a |
| `worker-c` | PostgreSQL, Identity, RabbitMQ | zone-b |
| `worker-b` | Network, MongoDB tunnel | zone-a |

All seven pods reported Ready with zero restarts and the same locked manifest. No systemd daemon ran. All six volumes had two healthy replicas each across distinct zones. Before installation, a test marker on each new claim survived a move to a second worker. The probes removed their markers. The [live relocation exercise](#live-relocation-on-2026-12-17) followed deployment. Abrupt loss of a shared worker and restoration from backup remain untested.

The [runtime check](../tools/talos_check.py) confirmed the Core to Identity RPC stream, application keys, broker trust, database state, MongoDB mutual TLS and rejection of anonymous or wrong-role peers. Over the loopback forward the HTML and script returned HTTP 200, ping returned 204, Core 6.0.132 reported `notSetup` without an error and the Network proxy returned `ok`. After the owner claims the console, use [authenticated checks](access.md) and preserve the configured state.

**Renew the lab certificates before 2027-03-17 21:53 UTC** if this release remains in use. That is the observed expiry minute of both the Core bridge and MongoDB server leaf certificates. Coordinate all peers and preserve the database passwords. The first-install generator creates new passwords too. Do not overwrite the application Secret with a fresh first-install bundle.

## Live relocation on 2026-12-17

The owner limited interruption to UniFi. All three workers also hosted unrelated services. We kept the shared nodes online and schedulable throughout. We did not change Longhorn settings or force a detach. The [sustained kind outage](multi.md#sustained-worker-loss-on-2026-12-17) separately tested a worker that stopped responding.

The starting worker `worker-b` hosted Network and the MongoDB tunnel. Revision 2 used the existing hostname preferences to request `worker-c` for both. The tunnel moved, but the scheduler chose the original node again for Network. The proxy returned HTTP 502, then HTTP 200 with no Network UUID. The first valid status with the original UUID came about 71 seconds after the first observed 502. Check the body before declaring the service healthy.

For revision 3 we used a temporary copy of the verified 0.4.0 chart, versioned `0.4.0-drill.1`. Starting from revision 1's values, we appended one requirement to the existing node selector term of just the Network and tunnel pod templates. The other worker restrictions stayed in the same term so they still applied. A server dry run and comparison of all 22 objects against revision 1 confirmed the only differences were these two affinity rules.

```yaml
- key: kubernetes.io/hostname
  operator: NotIn
  values: ["worker-b"]
```

| UTC | Elapsed | Observed on Talos |
| --- | --- | --- |
| 22:25:32 | 0 s | Kubernetes began stopping Network and the tunnel. |
| 22:25:35 | 3 s | The tunnel was Ready on `worker-c`. |
| 22:25:39 and 22:26:02 | 7 and 30 s | Attachment waited for exclusive access to the Network volume. |
| 22:26:10 | 38 s | The same Longhorn volume attached successfully to `worker-c`. |
| 22:26:13 | 41 s | The Network container started. |
| 22:27:37 | 125 s | Network reported Ready. All seven roles now ran on two workers. |

The five other pods kept their UIDs and container IDs. The six original claims remained bound to the same volumes. Core and Network identities, broker root and PostgreSQL cluster identity matched. The database checks found 25, 49 and 6 public tables and 91 MongoDB collections. This was a fresh lab without adopted devices or live user writes.

The operator's port forward also reported stream timeouts. In-cluster checks passed while the original forward remained unresponsive. Reopening just the loopback forward restored local access. The 125 seconds measure pod readiness. They cannot establish continuous browser availability.

**Restoration.** Helm revision 4 restored revision 1's values and all 22 manifests, including the original placement rules in `uos-direct` 0.4.0. During the rollback a probe inside Core sampled the response bodies every three seconds. Core stayed healthy in those samples. Network failed the check at 22:29:59 UTC and passed at 22:31:40 UTC, a 101-second interval. The scheduler kept both roles on `worker-c`. That worker now hosts five roles, while `worker-a` hosts Core and MongoDB. The normal spread rule is a preference. Restoring the chart does not guarantee the starting distribution.

**Intermittent timeouts.** A subsequent in-cluster verification hit a three-second curl timeout in the Core checks. Kubernetes also logged Core readiness timeouts both before the first move (22:13 UTC) and after restoration (22:34 UTC). During follow-up from 22:36:56 to 22:37:29 UTC, 15 samples of each of five endpoints inside Core all returned HTTP 200 in under 275 ms. These covered Identity info, direct Network status, proxied Network status, HTTPS system state and the local Core API. The original failure did not identify which request timed out. See [Core readiness stalls](#core-readiness-stalls-on-2026-12-19-utc) for the cause found on December 19. Keep the three-second limit.

### Interpreting a real outage

The live Longhorn 1.12.2 cluster had `node-down-pod-deletion-policy=do-nothing`, a 600-second replica replenishment wait and 300-second unreachable tolerations on the seven pods. A missing worker may leave the old writer terminating and its volume attached. Do not promise automatic failover from this planned move. Confirm the state of the original writer and involve the cluster operator before recovery. Never force a second writer based solely on lost heartbeats. See [Longhorn node failure handling](https://longhorn.io/docs/1.12.2/high-availability/node-failure/) and [Kubernetes non-graceful shutdown](https://kubernetes.io/docs/concepts/cluster-administration/node-shutdown/#non-graceful-node-shutdown).

## Owner access rollout on 2026-12-17

Infra PR 2783
merged at `bffbd483`. The separate `uos-lab-access` namespace has two
connectors on different workers. The tunnel reported eight connections.
With valid public TLS, anonymous requests for the root, system API, Network
proxy and `/inform` redirected to the company's Access. The login page offered
the company's Entra ID. The operator policy was owner-only. No Service exposed
device TCP 8080 or UDP 3478.

Revision 5 deployed `uos-direct` 0.4.1 from local commit `7cfce75`. The
22 rendered resources differed from revision 4 only in the
[broker mappings](access.md#keeping-the-site-manager-connection-within-the-lab-policy)
on Core. All six claim UIDs and the other six pod UIDs stayed the same.
Core moved to `worker-b`. Network temporarily lost readiness during
the move and recovered. The old port forward still listened but failed its
TLS handshake. Reopening it restored the verified operator path.

The seven-pod runtime check passed with two healthy replicas per claim.
Using the connector trust bundle and the public Host header against the
Core service returned HTTP 200 and `notSetup`. The vendor configuration
listed `nca-iot-us-west-2.svc.ui.com` as its priority-one MQTT host. Both
allowed addresses passed TLS hostname verification on 8883. A separate
probe of the underlying AWS hostname requested a client certificate on
TLS 1.2 and reset without one. The test used no device credentials.

These checks preceded owner enrollment. The authenticated browser session,
WebSocket updates and Site Manager registration remain owner acceptance
checks. Verify these in the lab before expanding team access.

## Setup connectivity on 2026-12-18 UTC

PR 2789 moved the
owner-only console to `unifi.example.org`. Two outbound dependencies then
surfaced during first setup on UniFi OS Server 6.0.24.

- PR 2790 restored
  the HTTPS check at `ui.com`. Core logged a successful HTTP fallback after
  ping failed, and the HTTPS system API changed to `hasInternet=true`.
- PR 2792 restored
  the public device catalog on `static.ui.com`. The last pre-fix setup
  sample took 7.33 seconds. Core saved the catalog and the first three
  HTTPS system samples took 30, 22 and 26 ms. Network passed its original
  readiness script. The same seven pods stayed in place.

Each change added four DNS-derived IPv4 destinations to Core on TCP 443.
The addresses may change and can serve other HTTPS traffic on the same CDN.
Both fixes left Identity, MQTT and inbound device isolation unchanged.

### Identity and owner sign-in

At 04:51 UTC, Core reported online while two owner sign-in attempts
returned HTTP 403. Identity returned `680005` after about one second in
both cases. Its own test includes a TCP connection to `sso.ui.com:80`.
TLS on 443 succeeded on all four addresses even as TCP 80 timed out.

PR 2798 added
the [temporary Identity setup rule](access.md#when-core-is-online-but-the-owner-sees-the-same-error).
With that rule applied, the Identity pod connected to each address in
8–10 ms without sending application data. Three connections by hostname
took 12–14 ms in the first test. A server dry-run confirmed the normal
Identity policy would remove just that rule. It has no automatic expiry.

During the rollout one of three `setup.svc.ui.com` addresses changed.
Core timed out on the new address even though a request by hostname
succeeded. Replacing the stale HTTPS destination with the current one
restored verified TLS to all three in 125–140 ms. This illustrates why
the operator should check every returned address. All seven pods remained
Ready across the policy changes and no device ports were published.

These results cover setup connectivity only. They do not establish an
authenticated owner session or Site Manager registration.

## What changes from kind

The [seven services](split.md) still run one per pod without systemd. The [Talos profile](../talos/values.yaml) excludes CI and control-plane nodes, requires storage workers and favors separate hosts. It uses six single-writer Longhorn volumes. Five request 1 GiB each. MongoDB requests 2 GiB. The fresh kind lab used 304 MiB for Mongo and 72 MiB for PostgreSQL. This profile budgets 7 GiB logical and 14 GiB of scheduled replicas before overhead. Leave headroom for growth, snapshots and rebuilds. The ordinary 36 GiB profile would require 72 GiB of scheduled replicas. At qualification only about 42 GiB was available for scheduling, much less than the raw free space.

The root launchers need baseline Pod Security. Restricted mode is enabled for audit and warnings. No privileged mode, host mounts, host networking, default API token or new cluster-wide exceptions are needed. Protect the namespace, including exec rights. PostgreSQL uses SCRAM without transport encryption. The [role policies](../lab/templates/peers.yaml), namespace default deny, enforced networking and validated peer certificates are required. Do not substitute a namespace label for tested isolation.

### When setup outlives the browser request

The 6.0.24 enrollment on December 18 continued after the UI reported
failure. Core recorded the following events in UTC.

| Time | Evidence |
| --- | --- |
| 14:45:35 | The owner login returned 200. |
| 14:45:36 | Core entered `settingUp`. |
| 14:45:55 | Core synced the owner to the cloud and subscribed to the broker. |
| 14:47:41 | Nginx logged 499 for `POST /api/setup` after 125 seconds. |
| 14:48:01 | Support file generation ended. |
| 14:48:02 | The optional firmware lookup timed out. Core entered `setup`. |
| 14:48:03 | Core logged completion after 147 seconds. |

The client connection closed before completion. The logs alone cannot
identify which intermediary ended it. Firmware and telemetry egress remain
outside the lab policy. The appliance timezone command also failed, so verify
the displayed timezone and backup schedule. Functions that require Server
Manager, including legacy backup detection, remain unavailable in this lab.

If the UI reports failure, preserve the claims and open the console root
in a fresh tab. Compare the support file cutoff with the live state log.
Never retry setup on a claimed console. For the claimed lab use
`python -B tools/talos_check.py --configured` and verify the signed-in
Network view separately. The default command still requires fresh state.
The [Network readiness check](../lab/network/README.md) verifies the direct
server and database plus the protected proxy. A 401 alone cannot pass it.

### Updating the script mounts

Revision 6 used chart 0.4.2 to change Network readiness. Updating the shared
ConfigMap emptied directory `subPath` mounts in running pods, even where
the pod template had not changed. Core lost its console endpoint. The
normal replacement of Core, Identity, MongoDB and Network restored their
scripts and retained their claims. After enrollment the temporary SSO TCP
80 rule was removed. TLS and the cloud connection stayed up.

Chart 0.4.3 mounts the root of a separate projection for each application
role using just the files in its script checksum. PostgreSQL already used
a root mount. Upgrading from 0.4.2 replaces six singleton pods, which
interrupts the lab. Check that only these mounts change, keep the existing
Helm values and identities, and verify all seven roles after the update.
Run the cross-worker policy check before rolling out any change.

On December 18, a temporary kind pod loaded the six role projections
without credentials. After rotating the Network readiness file, all 13
files remained readable and only that checksum changed. The test namespace
was removed. The Talos preflight verified allowed traffic on two workers,
three ingress denials, three egress denials and recovery after each policy.

Helm revision 7 deployed package 0.4.3 from local commit `ab35b2c` at
15:14 UTC. The six expected pods were replaced, PostgreSQL kept its pod
and every original PVC retained its UID and volume. All 13 mounted files
matched their ConfigMap entries. Core reconnected to the cloud. Network
became Ready at 15:17:21 UTC. The internal status reported a running
server and connected database. The anonymous proxy returned the expected
401. The browser and the owner's view in Site Manager still require
separate confirmation.

## Core readiness stalls on 2026-12-19 UTC

From at least 18:42 on December 18, `split-core-0` lost readiness about
every 15 minutes 45 seconds. Each loss dropped it from the console Service.
Core's own log showed the cause. Every period, the internal
`:11081/api/system` queued its requests for 40 seconds, then released them
all within a few milliseconds. The HTTPS `/api/system` that the same Core
process serves through nginx answered in 4 to 14 ms throughout. `/api/ping`
stayed fast too. Node CPU and IO pressure stayed at their usual levels.

That internal handler includes the feature list it fetches from Network
through the 8081 bridge. During a stall, every bridged connection was
established with empty queues. A Java thread dump of Network taken 22
seconds into the 06:47 stall showed one `webapi` request thread inside a
Guava `ExpiringMemoizingSupplier`. It held the supplier's lock while waiting
for the response to an outbound HTTP call. No other Network request thread
was busy. Network keeps connections to Core's internal API through the 21081
bridge. A 15-minute expiry plus that 40-second wait matches the period.
Two runs that polled Network's feature list every second saw no stall. The
three runs that left Network alone each caught one.

### Revisions 8 and 9 on 2026-12-19

Chart 0.4.4 keeps the three-second limit. Core readiness now checks HTTPS
`/api/ping` and the HTTPS `/api/system` body instead of the internal port.
Only Core's script checksum changes. The vendor stall itself remains.
Clients of Core's internal API, including Identity and Network, still
wait for it.

Helm revision 8 deployed package 0.4.4 from local commit `2dcdede` with
`--reuse-values` at 07:26 UTC, after the cross-worker policy check passed.
Only Core was replaced. The scheduler moved it to another worker. The
image pull took 3 minutes 43 seconds there, and the vendor `pre-start`
hook's recursive `chown` spent more than 4 minutes in IO wait. Core became
Ready at 07:42:41, after Helm's 15-minute wait had marked the revision
failed. Network was unready only while Core was unavailable. Revision 9
reapplied the identical manifests to record a deployed release without
replacing any pod. All six claims kept their UIDs and volumes, the configured
runtime check passed, the console endpoint was ready and the public hostname
returned the Access challenge. The console was unavailable for about 16
minutes. Allow for a cold node when moving Core.

The first stall after the change, from 07:57:55 to 07:58:35, again held the
internal requests for 40 seconds. Core stayed Ready throughout and logged
no readiness failure.

Later on December 19 the bundled Network classes and both access logs closed
the loop. The lock cycle is in the vendor code. Each wait ends at a fixed
40-second timeout rather than after a variable delay. Whether a stock install
reaches the cycle is untested. That depends on which caller arrives first
after the caches expire. Our 10-second probe of Core's internal API was a
caller no stock install has:

1. A request for Network's
   `/v2/api/site/default/features?includeSystemFeatures=true` evaluates
   each feature. One predicate needs the console timezone.
2. Network memoizes that value with Guava's `memoizeWithExpiration` for 15
   minutes. On expiry the requesting thread holds the supplier lock and calls
   Core's `GET http://127.0.0.1:11081/api/system` (enum `SYSTEM` of
   Network's UniFi-Core client).
3. Core's internal `/api/system` returns the system's features. When Core's
   own five-minute feature cache has also expired, it requests the same
   Network feature list.
4. That second Network request reaches the same predicate and waits on the
   lock held by the first.
5. The first thread's call times out after 40 seconds, the socket timeout of
   Network's UniFi-Core `RestTemplate`. Network catches the error and caches
   an empty result for another 15 minutes. Then all three requests finish
   together.

The stall ending at 20:32:14 shows the order. Network began the first
feature request at 20:31:34.246. Core logged an internal `/api/system` that
started at 20:31:34.272. Network began the second feature request at
20:31:34.282. They finished at 20:32:14.300, 20:32:14.301 and 20:32:14.300,
after 40,054, 40,029 and 40,018 ms. Core's readiness no longer called that
port, and Core's log does not record a caller. The thread dump at 06:47 holds the lock in
the same supplier, which calls `/api/system`. A request inside its 15-minute
window or Core's five-minute window breaks the cycle. That explains the
quiet polling runs. With a 10-second readiness probe as the trigger, the
period was 15 minutes plus the 40-second stall. Without it, each stall ended
exactly 18 minutes after the last one.

### What starts each stall

On December 20 the remaining trigger was Core's own application-status
loop. Our tooling was not involved. Core asks Network for
`/api/ucore/status` every two minutes. Within 20 to 90 ms of each answer,
Core checks Network's features. Core's system-information builder requests the
feature list. Network's HTTP status also omits
`info.teleportSupported`, so Core's teleport check falls back to the same
fetch. With the five-minute cache, a real fetch happens on every third poll.
The first such fetch after Network's 15-minute timezone cache expires enters
the cycle. After the checkpoint restart, Network filled that cache at 04:43:07
and Core polled at :07. That predicted stalls starting at 05:01:07 and
05:19:07. The second began at 05:19:07.80 and ended at 05:19:47.87. Socket
samples in the Network, Identity and Core pods showed one request. The Network
pod sent it to Core's internal API through the 21081 bridge at
05:19:07.8. It received nothing for 39 seconds. Identity had no pending
request.

The 05:00:37 stall started 30 seconds before its predicted poll. Core logged
an internal `/api/system` request at 05:00:37.524. It came 67 ms before
Network's first feature request, while Core's cache was empty. Identity's
ten-minute `uumgo` response-cache refresh failed in the same second. Its
sockets were not sampled then, so that caller remains unconfirmed.

The split layout changed this timing. Stock Network reports
status to systemd with sd_notify as events occur, at most twice a second.
Core polls over HTTP only when it has heard nothing for 60 seconds.
Before revision 11, `lab/core/manager.py` returned an empty `StatusText`, so
Core polled every two minutes and the stall recurred every 18 minutes.
Whether a stock console avoids the cycle depends on whether something else
refreshes Network's timezone while Core's copy is still cached. That remains untested.

Before revision 11, Identity also had no route to Network. `links.json` gave
only Core a bridge to port 8081. Identity's `CheckFeature`, Wi-Fi and VPN
lookups failed on `localhost:8081` every two seconds. Those lookups run when the
bridge health monitor polls Identity's `/api/v2/info`.

### Revision 11 on 2026-12-20

Chart 0.4.6, from local commit `c28a6ea`, made three changes:

- **Status relay.** Peer bridges relay Network's and ULP's sd_notify status
  to Core.
- **Feature-cache refresh.** Network's bridge refreshes Core's internal
  `/api/system`, then Network's feature list, every second.
- **Identity route.** Identity can now reach Network on 8081 through TLS
  18081.

The cross-worker policy check passed first. Helm upgraded the release with
`--reuse-values` from a clean export of that commit, from 06:35 to
06:48 UTC. Core, Identity, Network, RabbitMQ and Tunnel were replaced.
PostgreSQL and MongoDB kept their pods. All six claims kept their UIDs and
volumes.

Afterwards Core's `unifi.service` carried Network's abridged JSON status.
`ulp-go.service` carried ULP's full status. Identity logged no refused
connection to 8081.

At 06:49:57 one worker's kubelet stopped heartbeating. A separate load
test against the restored copy in `uos-restore` had exhausted the node's
memory. The kubelet was restarted around 07:01. Network, PostgreSQL and
RabbitMQ were replaced on the same node. The PostgreSQL and Network volumes
rebuilt a replica and were healthy by 08:20.

From 07:05 to 08:20 the old timing predicted four stalls. None occurred:

- No feature request took 40 seconds.
- Core logged no slow internal `/api/system`.
- Core reported no readiness failure.

The only slow feature requests were three of 6 to 9 seconds at 07:05:15,
just after Network restarted. One Network readiness check timed out after
two seconds at 08:04:42. Neither application logged a slow request near it.

Core still fetched Network's status every two minutes, at 30 seconds past
the minute. In this quiet lab Network's status did not change. Core ignores
identical values, so it fell back to polling. The feature-cache refresh
removed the stalls. The relay matches stock behaviour but did not change this
cadence. The refresh cannot prevent a stall when both caches expire within the
same pass. That should be rare.

Revision 12, chart 0.4.7, kept all three changes. After Network restarted at
17:20:29 UTC, its bridge reported the refresh running. Core again carried both
status values, and Identity logged no refused connection to 8081. From 17:21
to 18:10 none of Network's 2,908 feature requests took five seconds or more.
Core logged no slow internal `/api/system` and reported no readiness failure.

## First install

Run these commands from this project in PowerShell 7 with Python, PyYAML and Helm. Use the reviewed Bifrost Infra main checkout at `$infra`. Its `k8s/poc/talos-uos` runbook owns publication, the pull identity and registry projection. The lab uses a separate randomly generated application Secret. Never reuse another console's credentials.

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$cfg = Join-Path $HOME '.kube/config'
$k = @('--kubeconfig',$cfg,'--context','talos-lab','-n','uos-lab')
$h = @('--kubeconfig',$cfg,'--kube-context','talos-lab','-n','uos-lab')
$site = Join-Path $infra 'k8s/poc/talos-uos'
$pin = Get-Content -Raw charts/uos/release.json | ConvertFrom-Json
$lock = Get-Content -Raw "$site/lock.json" | ConvertFrom-Json
if ($pin.manifest -ne $lock.manifest -or $pin.config -ne $lock.config -or $pin.archiveSha256 -ne $lock.archiveSha256) { throw 'Lock mismatch' }
python tools/talos.py network
```

The probe requires healthy client and server pods on two untainted workers in distinct zones. Each deny test must time out three times. The same connection must succeed before and after denial. The probe removes only its two new namespaces. On 2026-12-17 the live Flannel daemon set also ran kube-network-policies v1.1.0. Both controls and both denials worked across workers. Repeat on every rollout.

For a completely new, absent namespace only, run `python tools/talos.py first-volume`. This creates the namespace with the default deny, then tests the Identity claim. Run `python tools/talos.py remaining-volumes` before any application pods. It checks previous receipts and creates only missing claims. For each new volume a read-only consumer triggers provisioning, then separate pods write, flush, read and remove a random marker on two workers. Every consumer must use the exact new retained Longhorn PV. Two healthy replicas must run in distinct zones. An interrupted test leaves storage intact. Reconcile the exact PVC UID, PV, test pod, marker and volume before any manual recovery. Never clear a receipt, unbind a volume or delete a writer to force progress. Skip these provisioning commands on an already prepared lab.

Follow the Infra runbook to verify the approved private image and `uos-pull` first. Check the local image against the lock as in the [kind guide](kind.md). On initial launch only, with transcription and tracing off, create the 90-day application identities without writing them to disk.

```powershell
if ((kubectl @k get ns kube-system -o 'jsonpath={.metadata.uid}') -ne '00000000-0000-0000-0000-000000000000') { throw 'Cluster mismatch' }
if ((kubectl @k get secret uos-pull -o 'jsonpath={.type}') -ne 'kubernetes.io/dockerconfigjson') { throw 'Pull projection unavailable' }
try {
  $data = docker run --rm --network none --pull never --read-only --tmpfs /tls --tmpfs /tmp `
    --mount "type=bind,source=$PWD/lab,target=/lab,readonly" --entrypoint /bin/bash `
    "uosserver@$($pin.manifest)" /lab/split/credentials.sh
  if (($data | ConvertFrom-Json).stringData.PSObject.Properties.Name.Count -ne 11) { throw 'Incomplete credentials' }
  $data | kubectl @k create -f - -o name 2>$null
} finally {
  Remove-Variable data -ErrorAction SilentlyContinue
}
```

Keep the original application identity and arrange coordinated renewal before expiry. Use only the reviewed chart and its matching site values.

```powershell
helm package lab --destination build
$chart = 'build/uos-direct-0.4.4.tgz'
$values = @('-f','talos/values.yaml','-f',"$site/values.yaml")
helm template split $chart @values --kube-version 1.36.8 --namespace uos-lab | kubectl @k create --dry-run=server -f - -o name
helm @h install split $chart @values --wait --timeout 15m
python tools/talos_check.py
kubectl @k port-forward pod/split-core-0 --address 127.0.0.1 14443:443
```

The runtime check requires all seven roles, distinct pod IPs, eligible workers (one may hold every role), running image IDs matching the locked manifest or configuration, six correctly bound volumes with two running replicas in separate zones (`--one-copy` accepts one, after a move off a dead worker), and stable container IDs throughout the application checks. It verifies Mongo TLS, the role bridges, RPC and public key distribution, console first-run state and the Network API. The self-signed console is at [localhost](https://127.0.0.1:14443/) only while the forward is alive.

Longhorn replicates blocks. Each database and application still has one writer. A move can interrupt the whole console. On timeout inspect the StatefulSet, pod events, attachment state and running replicas. Let a clean detach finish. Use the [update and rollback procedure](updates.md) before any new vendor build. Stop and preserve the six claims and credentials on a failed deployment. A detached replica or a working HTTP endpoint alone does not prove recovery.
