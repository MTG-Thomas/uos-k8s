# Seven pods on kind

This guide covers the single-node control. See [three workers on kind](multi.md) for the separate multi-node cluster, worker placement and interruption tests.

The `split` release in namespace `uos-split` runs the locked UniFi OS Server 6.0.24 image in seven separate Linux network namespaces. Each StatefulSet has one replica and one long-running container. Core and Identity also have a short-lived PostgreSQL wait step. The tunnel is stateless. Each of the other six roles has its own ReadWriteOnce claim. No shared filesystem, host networking, privileged pod, Kubernetes API token or systemd daemon is required by the workload.

This is a fresh, separate console. The original [three-pod lab](kind.md) remains accessible on port 11443. The split console uses [https://127.0.0.1:12443/](https://127.0.0.1:12443/) with a self-signed certificate. If that forward stops, use PowerShell 7 from the repository root.

```powershell
$cfg = Join-Path $HOME '.kube/uos-kind.yaml'
kubectl --kubeconfig $cfg --context kind-uos -n uos-split get pods,pvc -o wide
helm --kubeconfig $cfg --kube-context kind-uos -n uos-split list
kubectl --kubeconfig $cfg --context kind-uos -n uos-split port-forward pod/split-core-0 --address 127.0.0.1 12443:443
```

The forward terminates when Core is replaced. Leave the forwarding terminal open. Both consoles are local labs. Keep them away from production networks, devices, accounts and backups.

## What crosses the pod boundary

| Origin | Destination | What the original program sees | Transport between pods |
| --- | --- | --- | --- |
| Core | Identity | HTTP 9080 and `/run/ulp-go/jsonrpc.sock` | TLS 19080 and 19081 |
| Core | Network | TCP 8080 and status/API 8081 | TLS 18080 and 18081 |
| Identity | Core | Internal API 11081, public JWKS and its sd_notify status | TLS 21081, 21082 and 21090 |
| Identity | Network | Status/API 8081 for feature, Wi-Fi and VPN lookups | TLS 18081 |
| Network | Core | 11081, 11051, public JWKS, HTTPS 443 for readiness and its sd_notify status | TLS 21081, 21051, 21082, 20443 and 21090 |
| Network | Identity | HTTP 9080 | TLS 19080 |
| Network | RabbitMQ | AMQP 5672 and public root certificate | TLS 15672 and 15673 |
| Network | Tunnel | MongoDB 27117 on loopback | TLS 37117 |
| Tunnel | MongoDB | socat connects to the database Service | MongoDB mutual TLS 27117 |
| Core and Identity | PostgreSQL | Separate roles and databases | Native SCRAM on 5432, unencrypted |

The [connection list](../lab/split/links.json) drives the bridges, [headless Services](https://kubernetes.io/docs/concepts/services-networking/service/#headless-services) and the inbound and outbound [NetworkPolicies](https://kubernetes.io/docs/concepts/services-networking/network-policies/). Application peers can discover one another before readiness to avoid a startup cycle. Each new connection resolves the destination by Service DNS. An existing connection can break during replacement. Clients must reconnect. The bridge never replays requests.

The [bridge](../lab/split/bridge.py) runs as PID 1 in each of the five separated containers. It runs the existing launcher, forwards termination, reaps orphaned helpers and exits on service failure. It binds the addresses the vendor expects on loopback. The remote end authenticates the sending role before dialing a fixed endpoint. A local Unix listener in Core maps to the real socket in Identity. Socket peer credentials cannot be carried across the network. The test verifies a stream reaches ULP, without issuing a login or modifying an account.

Each application role receives its own certificate and the public bridge CA. MongoDB uses a separate CA and client certificate. The public file endpoints only serve Core's RSA verification keys and RabbitMQ's root certificate. They take no pathname input. Consumers wait for the first validated copy, then refresh atomically every five seconds. Missing peers can delay startup. Private signing keys and broker state stay with their owners.

Under systemd, Network and ULP report their JSON status with sd_notify, and Core reads it as each unit's `StatusText`. The bridge in each of those pods gives its application an abstract `NOTIFY_SOCKET` and forwards only the newest `STATUS=` value over TLS 21090. Core's bridge keeps the newest value per authenticated role. The D-Bus adapter maps the role to its unit and publishes changes. A sender cannot name a unit. Core still fetches Network's full status over HTTP when the notification is abridged. If no status has arrived for 60 seconds, it also polls every two minutes.

Network's bridge also refreshes two vendor caches every second: Core's internal `/api/system`, then Network's feature list. Together they avoid a lock cycle that stalled both for 40 seconds. [Core readiness stalls](talos.md#core-readiness-stalls-on-2026-12-19-utc) records the cause.

The D-Bus adapter in Core now checks actual HTTP responses behind the loopback listeners before reporting Identity or Network active. Network readiness checks Identity directly because Java calls ULP independently. The initial split returned healthy Core and Network responses while Java logged ULP connection failures. A dedicated route and probe cover this dependency.

Each new bridge connection looks up its peer by name. Opening one may take up to 8 seconds in total:

- The resolver retries a lost DNS packet after 1 second. Its default is 5 seconds.
- If DNS fails or stays silent for 1.5 seconds, the bridge reuses the last address that worked. TLS still requires the peer's own certificate, so a pod that has since taken that address never receives a request.
- A connection that does not open is tried up to three times. Nothing has been sent yet, so no request repeats. A connection that breaks later still ends in EOF, and its caller decides.

When every try fails, the pod logs `Bridge cannot reach <role> <error>`, at most once a minute per peer.

## Placement

Each role is a singleton and the console needs nearly all of them. Spreading them over workers therefore adds ways to fail and no redundancy. Set `preferredNodes` to the same worker for every role, with room for all of their requests. The preference is soft, so the roles still start elsewhere when that worker is gone. `priorityClassName` names an existing PriorityClass so that a worker short of memory evicts other pods first.

## Reproduce in a new namespace

Use the [kind guide](kind.md) through the verified image import. Skip its grouped credentials and install section. The following expects the existing dedicated node and its preloaded image, the matching Docker image and an unused namespace. It creates independent lab credentials entirely offline and sends them to the Kubernetes API. Keep tracing disabled. Do not print or save the generated JSON.

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$cfg = Join-Path $HOME '.kube/uos-kind.yaml'
$pin = Get-Content -Raw charts/uos/release.json | ConvertFrom-Json
$repo = 'uos.invalid/lab/server'
if ((kubectl --kubeconfig $cfg --context kind-uos get nodes -o name) -ne 'node/uos-control-plane') { throw 'Wrong node' }
kubectl --kubeconfig $cfg --context kind-uos create namespace uos-split
try {
    $data = docker run --rm --network none --read-only --tmpfs /tls --tmpfs /tmp --pull never `
        --mount "type=bind,source=$PWD/lab,target=/lab,readonly" --entrypoint /bin/bash `
        "uosserver@$($pin.manifest)" /lab/split/credentials.sh
    $data | kubectl --kubeconfig $cfg --context kind-uos -n uos-split create -f - -o name 2>$null
} finally {
    Remove-Variable data -ErrorAction SilentlyContinue
}
helm package lab --destination build
helm --kubeconfig $cfg --kube-context kind-uos -n uos-split install split build/uos-direct-0.4.4.tgz `
    --set-string "layout=split,repository=$repo,credentials=uos-auth" --wait --timeout 10m
python tools/kind_check.py --split
```

Use a new release, secret and storage for each layout. The chart checks for the other layout's StatefulSet or retained application claim when Helm can query the cluster. Offline rendering cannot perform that check. There is no conversion of the combined application volume. Uninstalling a release leaves its claims and credentials behind. Deleting the kind node destroys the local data for both releases.

## Recovery exercise

Run `python tools/kind_check.py --split` on the fresh, unconfigured console. It expects seven distinct pod IPs and verifies the running image configuration on the kind node. It checks public files, TLS role enforcement, MongoDB client authentication, Core, Identity, Network, the broker connection, database content and the Unix stream.

Run `python tools/kind_check.py --split --replace` only while this console is disposable and still unconfigured. It restarts each StatefulSet separately with downtime. It compares the other six pod and container IDs, checks for a clean PostgreSQL restart and verifies retained console, Network, broker and PostgreSQL identities. Reopen the port forward afterward.

A change to a single launcher rolls its own workload. Changes to shared bridge code or routes roll all five peers. Schedule downtime. The [credentials generator](../lab/split/credentials.sh) is for initial installation only. Both sets of leaf certificates last 90 days. For renewal, stop the lab, replace the two CA bundles and all matching leaf certificates together, preserve the existing PostgreSQL passwords and roll the pods. Do not overwrite database credentials or run the generator directly against an existing Secret.

## Limits

Each role remains a singleton. Core still needs nginx, D-Bus and its narrow compatibility adapter. The lab requires root for the launchers and an enforcing CNI. Direct vendor service management, owner setup, login, discovery, adoption, alarms on port 11010, upgrades with existing data, backup restore and failover remain outside this exercise.
