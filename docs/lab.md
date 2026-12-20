# Lab install and acceptance

Use a **new, isolated** test console with an empty claim and no production devices. This chart omits Ubiquiti's host services. A normal Linux installation remains the reference when those functions matter.

## Prerequisites

- An approved Linux amd64 lab. Use a supported combination from the [Sysbox Kubernetes guide](https://github.com/nestybox/sysbox/blob/master/docs/user-guide/install-k8s.md), for example Kubernetes 1.35 with native pod user namespaces and a compatible containerd and Sysbox release. The chart requires `hostUsers: false` and an existing `sysbox-runc` RuntimeClass or equivalent with writable, delegated cgroup v2. The pod runs root inside that namespace. Standard runc with read-only cgroups failed the preflight here. Do not expose host cgroups or turn on privileged mode to fix it.
- A CSI storage class supporting [ReadWriteOncePod](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes) and [idmapped mounts](https://kubernetes.io/docs/concepts/workloads/pods/user-namespaces/), snapshots and enough free space. Defaults are 50 GiB, 2 requested CPU cores, 4 GiB requested RAM and an 8 GiB limit. These are lab starting values. Size the workload against [Ubiquiti's guidance](https://help.ui.com/hc/en-us/articles/34210126298775-Self-Hosting-UniFi).
- A dedicated namespace and network policy enforcement. The ingress policy admits same-namespace pods to only the three Service ports. Kubernetes policies are additive. This chart sets no egress restrictions. Use a lab network with controlled outbound access, no routes to managed devices and no automatic cloud enrollment.
- Helm, kubectl and an authorized private mirror. The image and any resulting snapshots contain vendor software or private state. Keep them out of source control and public registries.

## Prepare the image

Run the [offline verification](../README.md) first. These examples use a POSIX shell, Docker with a local image store that preserves digests, and the verified 6.0.24 export. Review the loaded tag if the input version changes. Do not overwrite an unrelated local tag. Set `REPO` to the approved registry path, for example `registry.example.org/lab/uosserver`.

```sh
set -eu
: "${REPO:?set your private mirror repository without tag}"
docker image load -i build/image.tar
python tools/smoke.py
digest=$(python -c "import json; print(json.load(open('charts/uos/release.json'))['manifest'])")
docker image tag "uosserver@$digest" "$REPO:6.0.24"
docker image push "$REPO:6.0.24"
docker image pull "$REPO@$digest"
```

The pull by digest must succeed from a clean node or mirror client. If the mirror repacks the manifest, preserve the original digest using a compatible transport and verify it independently. A working mutable tag alone is insufficient. The chart always appends the locked digest to `image.repository`.

## Deploy to the selected lab

Set `LAB` to the explicit kubeconfig context and `CSI` to the reviewed storage class. Use an existing dedicated namespace named `uos-lab`. Verify both the target and that no retained claim named `state-uos-lab-0` belongs to an earlier experiment.

```sh
: "${LAB:?set lab context}" "${CSI:?set CSI class}" "${REPO:?set mirror}"
kubectl --context "$LAB" get runtimeclass sysbox-runc
kubectl --context "$LAB" get storageclass "$CSI"
kubectl --context "$LAB" -n uos-lab get pvc
helm template lab charts/uos --namespace uos-lab --kube-version 1.35.0 \
  --set-string image.repository="$REPO" --set-string storage.className="$CSI" \
  > build/lab.yaml
kubectl --context "$LAB" -n uos-lab apply --dry-run=server -f build/lab.yaml
helm install lab charts/uos --kube-context "$LAB" --namespace uos-lab \
  --set-string image.repository="$REPO" --set-string storage.className="$CSI" \
  --wait --timeout 20m
```

For registry authentication, reference a pre-provisioned pull secret in both render and install with `--set-string 'image.pullSecrets[0]=mirror'`. Never put credentials in values. The init container seeds data once and checks identity and partial PostgreSQL directories on later starts. The two Services are cluster-internal. The headless `uos-lab-peer` gives the StatefulSet stable DNS.

## Verify in layers

```sh
labctl() { kubectl --context "$LAB" -n uos-lab "$@"; }
labctl get pods,pvc,services,networkpolicy
labctl get pod uos-lab-0 -o jsonpath='{.status.containerStatuses[0].imageID}'
labctl exec uos-lab-0 -c console -- systemctl --failed --no-pager
labctl exec uos-lab-0 -c console -- systemctl is-active \
  nginx postgresql@14-main postgresql@14-apps rabbitmq-server ulp-go \
  unifi-core unifi-mongodb unifi
labctl exec uos-lab-0 -c console -- pg_lsclusters
labctl exec uos-lab-0 -c console -- ss -lntu
labctl port-forward --address 127.0.0.1 service/uos-lab 11143:443
```

1. Record the node, image ID, PVC UID, unit states and listening ports. Resolve the node's image ID against the pinned manifest. Compare setup versus post-setup state. Investigate any failed service, including discovery or supervisor errors caused by absent host programs.
2. Visit `https://127.0.0.1:11143` and verify the expected lab certificate. The forwarded port is local. The startup probe requires HTTPS `/api/ping` to return 200. Readiness also requires active Core and Network and a listener on 8080. Port 80 can redirect after setup. Loopback probes accept the internal self-signed certificate. They cannot demonstrate login or adoption.
3. Complete only the permitted local lab setup. Verify login, the Network dashboard, the running Network version, a disposable setting and an application backup. If setup is reachable but Network is waiting, port-forward the pod directly for diagnosis. Inspect `labctl logs uos-lab-0 -c seed` and `labctl describe pod uos-lab-0` first. Keep journals and identifiers private.
4. Record a private fingerprint of `/data/uos_uuid`, test a graceful pod replacement and confirm the same claim, identity, setting, certificate and working login. Confirm the previous writer has exited. Repeat on a different compatible node before claiming failover. Never force-delete a possibly running writer.
5. Check restore into an isolated, disconnected lab with the original fenced. A valid UUID and a few PostgreSQL markers cannot prove a complete restore. Rehearse the [upgrade procedure](updates.md) on that copy.

### Device traffic

| Port | Scope |
| --- | --- |
| TCP 443 | Console, API and setup through nginx. The native installer advertises 11143 on the host. |
| TCP 8080, UDP 3478 | Inform and STUN inside the lab. A port-forward cannot validate UDP. |
| UDP 10003, 5514, TCP 5671, 6789, 8444, 8880–8882, 9543, 28082 | Present in vendor metadata, intentionally excluded from Services. Discovery broadcasts do not traverse an ordinary ClusterIP. |
| TCP 11084 | Host map binds to loopback. Keep private, along with database and broker administration ports. |

A real device trial needs separate approval for a routed lab endpoint, matching ingress rules, a stable inform address reachable by that device and ownership of a disposable device. Check an actual inform, STUN and reconnect after restart. A successful UI visit leaves those questions open.

### Stop and retain

Scale the lab StatefulSet to zero and confirm the pod has exited before snapshotting or uninstalling. The StatefulSet uses the default retain behavior for its claim. Verify retention independently. Reinstalling under the same release and namespace can reuse that identity.

## Local evidence boundary

The 6.0.24 installer matched the release feed. The exported archive loaded with the expected manifest digest. Network-isolated Docker tests passed first-use seeding, retained state, refusal of missing identity and incomplete restores, vendor certificate generation/reuse and separate database write/restart/read cycles. Those database tests launch packaged binaries with test settings outside systemd. The local Docker runtime failed the expected writable-cgroup check. There was no configured Kubernetes context. No live pod, whole-console login, cluster storage, device, migration, restore or failover result has been claimed.
