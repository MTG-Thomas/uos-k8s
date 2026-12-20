# Seven services across three kind workers

UniFi OS Server 6.0.24 runs in the [split layout](split.md) on a separate [multi-node kind cluster](https://kind.sigs.k8s.io/docs/user/configuration/#nodes). All nodes are Linux containers on the same Docker Desktop host. Each pod has its own network namespace. The experiment exercises scheduling and communication across worker nodes. The nodes share a physical failure domain.

## Inspect the running lab

Open [the multi-node console](https://127.0.0.1:13443/) on the Windows host. Expect a self-signed certificate. The setup wizard is untouched. The [grouped](kind.md) and [single-node split](split.md) controls on ports 11443 and 12443 have separate credentials and storage.

Run from the repository root in PowerShell 7. The release and namespace names are deliberately identical to the single-node split lab. Always select the dedicated kubeconfig and context.

```powershell
$cfg = Join-Path $HOME '.kube/uos-multi.yaml'
$k = @('--kubeconfig', $cfg, '--context', 'kind-uos-multi', '-n', 'uos-split')
kubectl @k get nodes
kubectl @k get pods,pvc -o wide
kubectl @k get pv -o 'custom-columns=CLAIM:.spec.claimRef.name,WORKER:.spec.nodeAffinity.required.nodeSelectorTerms[0].matchExpressions[0].values[0]'
helm --kubeconfig $cfg --kube-context kind-uos-multi -n uos-split list
python tools/kind_check.py --multi
```

If the local forward has stopped, run `kubectl @k port-forward pod/split-core-0 --address 127.0.0.1 13443:443` and keep that terminal open. Replacing Core ends the forward. There is no LAN Service or Ingress.

| Worker | Roles on first boot | Persistent claims |
| --- | --- | --- |
| uos-multi-worker | Core, RabbitMQ, MongoDB tunnel | Core 4 GiB, RabbitMQ 2 GiB |
| uos-multi-worker2 | Identity, MongoDB | Identity 2 GiB, MongoDB 12 GiB |
| uos-multi-worker3 | Network, PostgreSQL | Network 8 GiB, PostgreSQL 8 GiB |

The fourth node runs the control plane. This placement puts opposite ends of all 17 configured source, destination and port combinations on different workers. That count describes the [connection list](../lab/split/links.json). The live tests exercise the web bundle, APIs, broker, ULP socket transport, public files, TLS and database contents. They do not test every vendor operation.

## Results on 2026-12-17

Helm release `split`, revision 1, used `uos-direct` 0.3.0 on Kubernetes v1.37.0. The first ready snapshot had seven pod IPs and six bound claims. The workers ran the locked amd64 image. No systemd daemon ran in the seven workload containers.

| Exercise | Observed behavior |
| --- | --- |
| Cross-worker policies | An HTTP request from worker 3 to worker 2 succeeded. Ingress and egress denial each produced a timeout. Removing each rule restored HTTP 200. |
| Cordon worker 1 | The tunnel moved to worker 2. Core, Network, AMQP, database contents and the RPC transport passed there. The scheduler refused to move RabbitMQ because both other workers conflicted with its volume affinity. |
| Restore placement | RabbitMQ recovered on worker 1 with the same broker CA and claim. A second tunnel replacement restored the original placement. The other containers kept their IDs. |
| Freeze worker 2 | Kubernetes reported Ready as Unknown 45 seconds after the pause began. Core lost the Identity connection. The node was Ready again 71 seconds after the start of the exercise. Those timings include command overhead. |
| Resume worker 2 | The console returned to its healthy setup state. All seven pod and container IDs, the six claim and volume bindings, application identities, broker root and PostgreSQL cluster identity matched the pre-pause snapshot. |

The Windows HTTPS check during the short interruption returned 200 for the root page, 204 for `/api/ping` and 200 for both `/api/system` and `/proxy/network/status`. The body of `/api/system` reported `deviceState=error` and the Network pod lost readiness. HTTP success alone missed the outage. Check the body and pod readiness together. A fresh healthy lab returns `deviceState=notSetup`, a null device error and Network status `rc=ok` with an identity.

### Sustained worker loss on 2026-12-17

We suspended the entire `uos-multi-worker2` container through the 300-second unreachable toleration. The table uses elapsed time from the pause request, including polling and command overhead. A separate loopback probe sampled the two APIs and ping every two seconds with a three-second request timeout.

| Elapsed | Observation |
| --- | --- |
| 3 s | The first Core system request timed out. Ping continued to answer 204. |
| 49 s | Kubernetes reported Ready as Unknown and applied the unreachable taints. |
| 56 s | Identity, MongoDB and Network lacked a true Ready condition. Core could no longer reach Identity. |
| 141 s | The tunnel also lost readiness. Only Core, PostgreSQL and RabbitMQ remained Ready. |
| 350 s | Both original writers had deletion timestamps. No replacement writer had taken over. The test resumed the worker. |
| 368 s | The worker was Ready again. The console still reported an error despite HTTP 200. |
| 395 s | The console returned to `notSetup` without an error. Both replacement pods used the original worker and local volumes. |

The measured interruption includes the deliberately extended pause. The node took 18 seconds to report Ready after we observed both pending deletions. The application needed another 27 seconds. Scheduler events ruled out two other nodes because of volume affinity and two because of taints. Only Identity and MongoDB received new pod IDs. All six claims, the application identities, PostgreSQL cluster identifier and broker root matched. A frozen node keeps its local storage and process memory. This exercise does not measure permanent disk loss, a power cut or the [separate Longhorn relocation](talos.md#live-relocation-on-2026-12-17).

## Recovery exercises

Only use the following commands on this fresh, unconfigured lab. Expect downtime. Run one command at a time. Each validates the target cluster, image on each worker, seven pod IPs, public files, TLS roles, console state and six bound claims. They compare identities privately across the exercise.

```powershell
python tools/kind_recovery.py --evacuate
python tools/kind_recovery.py --pause
python tools/kind_recovery.py --sustained
```

- **Placement.** The [values file](../kind/multi-values.yaml) supplies soft hostname preferences. The first exercise cordons worker 1 and replaces the stateless tunnel, then replaces RabbitMQ. It checks for a scheduler volume affinity conflict, reopens the worker and checks the broker and tunnel after returning them to the original worker. The [PV node affinity](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#node-affinity) is what constrains the broker. Changing a scheduling preference cannot relocate the data.
- **Interruption.** The second exercise freezes the Docker container for worker 2 until Kubernetes reports its Ready condition as Unknown. It checks that Core loses the Identity route, resumes the node and checks client reconnection, the original pod and container IDs, application identities, broker root and claims. This is a short loss of the same worker. It does not simulate permanent disk loss or establish a recovery time objective.
- **Sustained interruption.** The third exercise waits for both original pods to enter termination, with a 410-second observation deadline from the start of the pause. It resumes the worker in cleanup even if observation fails. Only Identity and MongoDB may be replaced. Leave the Kubernetes eviction timers and storage bindings alone.

The commands use cleanup handlers. After a host or shell interruption, check `kubectl @k get nodes` and `docker inspect -f '{{.State.Paused}}' uos-multi-worker2`. If the exercise left worker 2 frozen, run `docker unpause uos-multi-worker2`. If it left worker 1 cordoned, run `kubectl @k uncordon uos-multi-worker`. If the tunnel remains on another node, a normal `kubectl @k rollout restart statefulset/split-tunnel` lets the scheduler apply the preference again. Confirm the pod locations and rerun the read-only check. Keep the original disks and credentials together.

## Reproduce from scratch

Use a new cluster and fresh credentials only. Leave an existing lab alone. Install the tools and verify the installer, Docker image and exported `build/image.tar` using the [grouped guide](kind.md). This example uses the same kind v0.33.0 executable in `build/bin` and Kubernetes v1.37.0.

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$env:KIND_EXPERIMENTAL_PROVIDER = 'docker'
$kind = Join-Path $PWD 'build/bin/kind.exe'
$cfg = Join-Path $HOME '.kube/uos-multi.yaml'
$k = @('--kubeconfig', $cfg, '--context', 'kind-uos-multi', '-n', 'uos-split')
if ((Test-Path $cfg) -or ((& $kind get clusters) -contains 'uos-multi')) { throw 'Lab already exists' }
$node = 'kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5'
& $kind create cluster --name uos-multi --config kind/multi.yaml --image $node --kubeconfig $cfg --wait 180s
kubectl @k wait --for=condition=Ready node --all --timeout=150s
kubectl @k create namespace uos-split
$workers = @('uos-multi-worker','uos-multi-worker2','uos-multi-worker3')
$pin = Get-Content -Raw charts/uos/release.json | ConvertFrom-Json
if ((Get-FileHash build/image.tar).Hash -ne $pin.archiveSha256) { throw 'Unexpected image archive' }
& $kind load image-archive --name uos-multi --nodes ($workers -join ',') build/image.tar
$source = 'docker.io/library/uosserver:afd1c817e292'
$ref = "uos.invalid/lab/server@$($pin.manifest)"
foreach ($worker in $workers) {
    $entry = docker exec $worker ctr -n k8s.io images ls | Where-Object { $_.StartsWith("$source ") }
    if (($entry -split '\s+')[2] -ne $pin.manifest) { throw "Unexpected manifest on $worker" }
    docker exec $worker ctr -n k8s.io images tag $source $ref
    $config = docker exec $worker crictl inspecti -o go-template --template '{{.status.id}}' $ref
    if ($config -ne $pin.config) { throw "Unexpected config on $worker" }
}
& ./kind/check-network.ps1
```

The [network test](../kind/check-network.ps1) creates two disposable pods on different workers. It expects HTTP 200, a timeout for each separate ingress and egress denial, and HTTP 200 again after each policy removal. A blocked request logs curl exit 28. Both checks must pass. This matters because PostgreSQL uses SCRAM without transport encryption and the lab relies on isolation.

```powershell
try {
    $data = docker run --rm --network none --read-only --tmpfs /tls --tmpfs /tmp --pull never `
        --mount "type=bind,source=$PWD/lab,target=/lab,readonly" --entrypoint /bin/bash `
        "uosserver@$($pin.manifest)" /lab/split/credentials.sh
    $data | kubectl @k create -f - -o name 2>$null
} finally {
    Remove-Variable data -ErrorAction SilentlyContinue
}
helm package lab --destination build
helm --kubeconfig $cfg --kube-context kind-uos-multi -n uos-split install split build/uos-direct-0.4.4.tgz `
    -f kind/multi-values.yaml --wait --timeout 10m
python tools/kind_check.py --multi
```

The image alias exists only on these workers. Review the imported tag for each vendor release. Keep the kubeconfig and Secret private, plan coordinated certificate renewal before 90 days, and never apply the lab values to another cluster. The [single-node split guide](split.md) details the trust boundaries and limitations. Six singleton workloads require retained data. A permanent worker failure needs recoverable storage, controlled reattachment and a tested restore. A second replica of a singleton is not a safe substitute.
