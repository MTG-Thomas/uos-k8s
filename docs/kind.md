# Run the grouped chart on kind

The original `study` release uses 0.1.1. These reproduction steps use the compatible grouped default of 0.4.4. For seven individual pods, use the [split guide](split.md) after importing the image. To use three workers, start with the [multi-node guide](multi.md).

This is a single-node, first-boot lab. It uses Linux containers in Docker Desktop, kind v0.33.0, Kubernetes v1.37.0, the standard local-path storage class and the vendor's locked amd64 image. The Kubernetes node itself runs its usual init system. None of the seven application containers needs a systemd daemon.

## Access an existing lab

From PowerShell 7 in the repository root, select the dedicated kubeconfig explicitly. Keep it private. There is no need to switch your default context.

```powershell
$cfg = Join-Path $HOME '.kube/uos-kind.yaml'
kubectl --kubeconfig $cfg --context kind-uos -n uos get pods,pvc
helm --kubeconfig $cfg --kube-context kind-uos -n uos list
python tools/kind_check.py
```

The check expects a fresh console in the `notSetup` state. It checks the runtime image configuration, service processes, HTTPS proxy, app and database APIs, a live broker connection and MongoDB certificate enforcement. It prints no credentials or console identifiers. Once you set up an owner, use the application's normal health checks instead.

Open [the local console](https://127.0.0.1:11443/). The console uses a self-signed certificate. If the forwarder has stopped, run the following in a terminal and leave it open.

```powershell
kubectl --kubeconfig $cfg --context kind-uos -n uos port-forward pod/study-app-0 --address 127.0.0.1 11443:443
```

This listener is loopback-only. Reopen it after replacing the app pod. The deployment does not expose a LAN service. Pod traffic is isolated by NetworkPolicies. The chart trusts all containers within the application pod and uses SCRAM without transport encryption for PostgreSQL. Do not use this setup for production.

## Build a new lab

Only use this section for a fresh cluster. Use [the repository guide](../README.md) to verify the installer, export `build/image.tar` and load it into Docker first. Leave any pre-existing cluster or kubeconfig alone. These instructions assume Go, Helm, kubectl and Docker are available in PowerShell 7.

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$cfg = Join-Path $HOME '.kube/uos-kind.yaml'
if (Test-Path $cfg) { throw 'A lab kubeconfig already exists' }
$env:KIND_EXPERIMENTAL_PROVIDER = 'docker'
$env:GOBIN = Join-Path $PWD 'build/bin'
go install sigs.k8s.io/kind@v0.33.0
$kind = Join-Path $env:GOBIN 'kind.exe'
if ((& $kind get clusters) -contains 'uos') { throw 'The uos cluster already exists' }
$node = 'kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5'
& $kind create cluster --name uos --image $node --kubeconfig $cfg --wait 120s
kubectl --kubeconfig $cfg --context kind-uos get nodes
kubectl --kubeconfig $cfg --context kind-uos create namespace uos
```

The node image is pinned to the [kind release](https://github.com/kubernetes-sigs/kind/releases/tag/v0.33.0). The observed cluster enforced both ingress and egress policies. We checked a temporary HTTP route between two disposable pods, then denied incoming and outgoing connections separately. Each denial timed out and removing each test policy restored HTTP 200. Verify this on a different host before deploying the console.

### Import the verified image without a registry

Use the verified tar directly. The local name `uos.invalid/lab/server` is a containerd alias on this node. Nothing is pushed to a registry. The chart uses `IfNotPresent`. New nodes would need the image loaded separately.

```powershell
$pin = Get-Content -Raw charts/uos/release.json | ConvertFrom-Json
if ((Get-FileHash build/image.tar).Hash -ne $pin.archiveSha256) { throw 'Unexpected archive' }
& $kind load image-archive --name uos build/image.tar
$repo = 'uos.invalid/lab/server'
$ref = "$repo@$($pin.manifest)"
$source = 'docker.io/library/uosserver:afd1c817e292'
$entry = docker exec uos-control-plane ctr -n k8s.io images ls | Where-Object { $_.StartsWith("$source ") }
if (($entry -split '\s+')[2] -ne $pin.manifest) { throw 'Unexpected vendor image' }
docker exec uos-control-plane ctr -n k8s.io images tag $source $ref
$id = docker exec uos-control-plane crictl inspecti -o go-template --template '{{.status.id}}' $ref
if ($id -ne $pin.config) { throw 'Unexpected image configuration' }
```

After a vendor update, review the embedded tag before using this example. containerd can report an imported index digest as the pod's image ID. The index in this run had one member matching the locked manifest. The check also matches each running container ID to the locked image config through the node's runtime.

### Create credentials and install

Generate one private CA and two short-lived certificates in an offline container. The PostgreSQL credentials and certificates go straight into a Kubernetes Secret. Run this as a block with shell tracing disabled. Do not print the intermediate data. Retain this Secret across restarts and follow the [renewal notes](../lab/README.md) before the 90-day certificates expire.

```powershell
$generate = @'
set -euo pipefail
bash /lab/certificates.sh
openssl rand -hex 32 > /tls/core
openssl rand -hex 32 > /tls/ulp
jq -n --rawfile core /tls/core --rawfile ulp /tls/ulp --rawfile ca /tls/server/ca.crt --rawfile server /tls/server/identity.pem --rawfile client /tls/client/identity.pem \
'{apiVersion:"v1",kind:"Secret",metadata:{name:"uos-auth"},type:"Opaque",stringData:{core:$core,ulp:$ulp,"ca.crt":$ca,"server.pem":$server,"client.pem":$client}}'
'@
try {
    $data = docker run --rm --network none --read-only --tmpfs /tls --tmpfs /tmp --pull never `
        --mount "type=bind,source=$PWD/lab,target=/lab,readonly" --entrypoint /bin/bash `
        "uosserver@$($pin.manifest)" -ec ($generate -replace "\r","")
    $data | kubectl --kubeconfig $cfg --context kind-uos -n uos create -f - -o name 2>$null
} finally {
    Remove-Variable data -ErrorAction SilentlyContinue
}
helm package lab --destination build
helm --kubeconfig $cfg --kube-context kind-uos -n uos install study build/uos-direct-0.4.4.tgz `
    --set-string "repository=$repo,credentials=uos-auth" --wait --timeout 10m
python tools/kind_check.py
```

## Exercise recovery

On the fresh disposable console only, `python tools/kind_check.py --replace` restarts MongoDB, PostgreSQL and the application StatefulSets one at a time. Expect downtime. Each step checks for a new pod UID and compares private fingerprints of the Core and Network identities, PostgreSQL cluster and broker CA. It also checks for a clean PostgreSQL startup.

During the first run PostgreSQL waited for application sessions through the 90-second termination grace period. Its next start required automatic recovery. Version 0.1.1 requests [PostgreSQL fast shutdown](https://www.postgresql.org/docs/14/server-shutdown.html) in the database pod's pre-stop hook. That disconnects clients and rolls back in-flight transactions while allowing the server to shut down cleanly. The previous version has no hook, so plan a database drain when upgrading it.

All three claims use storage inside the kind node. Pod replacement does not prove backup recovery or multi-node failover. Deleting this cluster destroys the local volumes. Keep the cluster running to preserve the lab. No sign-in, adoption or cloud configuration was performed.
