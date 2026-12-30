# UniFi OS Server without a systemd daemon

**uos-direct 0.10.1 · UniFi OS Server 6.0.24 · Linux amd64 · isolated experiment**

The [multi-node lab](../docs/multi.md) runs seven pods on three workers. Optional `preferredNodes` entries influence initial placement. A local persistent volume can tie its pod to a worker even after the placement preference changes.

For one pod per service, follow the [seven-pod guide](../docs/split.md). Set `layout=split` on a fresh release with the split credentials. The default `grouped` layout and the Compose control are described below. Changing the layout of an existing console is unsupported.

The vendor programs reached the unconfigured console state and served Network through Core's HTTPS proxy. The same image runs in each container, by digest. We override the entrypoint and keep the vendor binaries and libraries in the source image. This splits execution and state. Image size stays the same.

## Where to draw the pod boundary

| Pod | Containers | State and connections |
| --- | --- | --- |
| app | Core with nginx, D-Bus and the adapter, plus separate identity, Network, RabbitMQ and TLS relay containers | Each application has a separate directory on one claim. Private runtime directories carry ULP's JSON-RPC socket and Core's public signing keys. |
| db | PostgreSQL 14.25 | A UTF-8 cluster on a dedicated claim with separate SCRAM roles for Core and identity. Identity owns two databases. This lab does not encrypt PostgreSQL traffic. |
| mongo | MongoDB 3.6.23 | A separate claim and a TLS-only listener. The application pod's relay holds the client certificate. No MongoDB password in Network's URI. |

```mermaid
flowchart LR
  subgraph app[Application pod]
    web[nginx] -->|Unix socket| core[Core]
    core -->|D-Bus| manager[Read-only adapter]
    core <-->|9080 and JSON-RPC| ulp[Identity]
    core <-->|8081 and 11081| net[Network]
    net -->|5672| rabbit[RabbitMQ]
    net -->|27117| relay[socat]
  end
  core -->|5432| pg[(PostgreSQL pod)]
  ulp -->|5432| pg
  relay -->|mutual TLS| mongo[(MongoDB pod)]
```

Java exits if it cannot read Core's internal system API. Identity calls back to that same API. The grouped layout preserves loopback calls by sharing a pod. The split layout carries these calls over [authenticated bridges](split/bridge.py). The chart provides no public entry point, host networking, runtime class, cgroup mount, privileged container or Kubernetes API token. The vendor bootstraps still require root and writable container filesystems. Keep one writer per claim.

## Repeat the Docker test

Follow the [verified export and image load](../README.md) first. From the repository root run

```sh
python tools/direct.py
```

Use a recent Docker engine with Compose, the isolated bridge gateway mode, and enough memory for all services. The run creates a unique project and named volumes. It mounts launch scripts read-only and publishes no ports. A sleep container holds the network namespace that Kubernetes normally provides. A one-shot offline job generates a dedicated certificate pair. The tool samples the APIs three times, replaces every container on the same volumes, repeats the checks and removes its own project. Treat local container logs and claims as sensitive. If the process is interrupted, use the printed project name to identify its resources before cleanup.

| Observation on 6.0.24 | What the check establishes |
| --- | --- |
| nginx `/api/ping` returned 204, Core's `:11081/api/system` returned 200 | The application responds beyond the static web page. The hardware UUID matched the retained v5 UUID. |
| HTTPS `/api/system` reached `notSetup` with no device error | A fresh console reached its setup state. No account was created. |
| ULP 1.14.10+28 returned 200 on port 9080 | The identity manifest and JSON-RPC socket were present. PostgreSQL had 25 Core, 49 identity and 6 syslog tables. |
| Network 10.6.109 reported a running server and connected database on 8081 | The HTTPS proxy returned JSON with a Network identity. MongoDB contained 91 collections in `ace`, and RabbitMQ had a running connection. |
| MongoDB rejected cleartext and TLS without a client certificate | Only the lab pair is provisioned. A valid client has full database access. |
| Replacement retained both application UUIDs, PostgreSQL cluster ID and RabbitMQ CA | Same-version continuity on retained storage. This does not test disaster recovery. |

## How startup works

1. [db.sh](db.sh) initializes on loopback and a local socket before opening the database listener. The [identity launcher](identity/README.md) bypasses its local database provisioning hook. Mounted credentials go to memory-backed override directories in the application containers.
2. [Core's launcher](core/start.sh) seeds metadata, configures the remote database and runs the vendor pre-start hook. The hook still tries local PostgreSQL. Its exit code alone cannot establish readiness. nginx and Core stay together because the hook reloads nginx, writes its configuration and uses a local socket.
3. [manager.py](core/manager.py) owns `org.freedesktop.systemd1` on the container's private D-Bus. It exposes a narrow read-only interface for [unit discovery and properties](https://www.freedesktop.org/software/systemd/man/latest/org.freedesktop.systemd1.html). A TCP listener drives each active state and property change. A unit turns active at once, and inactive only after its listener has been missing for 2 minutes: in the split layout the bridged health probe for ULP (10 s timeout) can time out for tens of seconds while Network is busy, and each flip made Core reload nginx and drop browser connections. Missing agents stay inactive. Separate HTTP probes check actual readiness. [launch.py](core/launch.py) hands Node 24 a real Unix listener on file descriptor 3. Audit delivery has not been tested.
4. [Network and the broker](network/README.md) start under container supervision. Network's single supported service command only checks a running database. Core's request to enable Network through systemctl can still fail. The deployment already starts Network independently. This adapter cannot install, restart, repair or upgrade applications through the console.

## Health checks and restarts

The chart is deliberately slow to react, since it runs the console in a way the vendor never tested.

- There are no liveness or startup probes. Kubernetes restarts a container only when its process exits or passes its memory limit. Readiness probes only report state, and the headless Services publish unready peers, so a failed probe never cuts traffic.
- A role reports unready only after 2 minutes of failures: a probe every 15 s and 8 failures in a row (`probes` in [values.yaml](values.yaml)). Probe commands allow 10 s per HTTP call. RabbitMQ's probe starts an Erlang VM, so it runs every 30 s.
- Inside Core, a unit reads inactive only after its bridged health check has failed for 2 minutes (see step 3 above).
- Pods get 180 s to stop before Kubernetes kills them. Each PostgreSQL pod runs a fast shutdown first.
- No role has a CPU limit. Core and Identity request 250m CPU, so a busy shared worker still gives them a fair share. Memory limits stay well above observed use (Core about 200 MiB of 2 GiB; Network about 1 GiB of 3 GiB).

## Render and try the Helm chart

The [local kind run](../docs/kind.md) used Kubernetes 1.37.0 with a preloaded image. For other clusters, use an isolated, nonproduction Kubernetes 1.33+ namespace with enforced ingress and egress NetworkPolicies, standard kube-dns labels, a default writable storage class, an `eth0` pod interface and access to a [digest-preserving private mirror](../docs/lab.md). The policies permit only DNS and the application pod's database connections. Review cluster-wide policies too. Never point this at existing console data.

For rendering only, use

```sh
helm lint lab --kube-version 1.35.0 --set repository=registry.example.org/lab/uos,credentials=uos-auth
helm template study lab --kube-version 1.35.0 --set repository=registry.example.org/lab/uos,credentials=uos-auth
helm package lab --destination build
```

For a fresh lab, supply a Secret with five keys. The following Bash example uses the verified local Docker image to create credentials. Set `CTX`, `NS` and `REPO` to your isolated context, existing namespace and private mirror repository. Keep the Secret out of Helm values, source control and logs.

```bash
set -euo pipefail
: "${CTX:?}" "${NS:?}" "${REPO:?}"
image=uosserver@$(python -c 'import json; print(json.load(open("charts/uos/release.json"))["manifest"])')
(
  umask 077
  dir=$(mktemp -d)
  trap 'rm -f "$dir"/{core,ulp} "$dir"/{server,client}/{ca.crt,identity.pem}; rmdir "$dir"/{client,server} "$dir"' EXIT
  openssl rand -hex 32 > "$dir/core"
  openssl rand -hex 32 > "$dir/ulp"
  docker run --rm --network none --pull never --user "$(id -u):$(id -g)" \
    -v "$PWD/lab:/lab:ro" -v "$dir:/tls" --entrypoint /bin/bash "$image" /lab/certificates.sh
  kubectl --context "$CTX" -n "$NS" create secret generic uos-auth \
    --from-file=core="$dir/core" --from-file=ulp="$dir/ulp" \
    --from-file=ca.crt="$dir/server/ca.crt" \
    --from-file=server.pem="$dir/server/identity.pem" \
    --from-file=client.pem="$dir/client/identity.pem"
)
helm --kube-context "$CTX" -n "$NS" install study lab --wait --timeout 10m \
  --set-string repository="$REPO",credentials=uos-auth
kubectl --context "$CTX" -n "$NS" get pods,pvc,networkpolicy
kubectl --context "$CTX" -n "$NS" port-forward pod/study-app-0 8443:443
```

In another terminal, inspect `https://127.0.0.1:8443/api/system` and `/proxy/network/status` using the lab certificate. The generated MongoDB pair lasts 90 days. Renew both peers together during a planned stop and restart with the new pair. Retain the original PostgreSQL passwords. Replacing the Secret alone does not change database roles. Uninstall retains the claims and the separately created Secret.

## Upstream PostgreSQL for Core and Identity

With `layout=split`, `database.image` runs the db pod on an upstream
`postgres` image pinned by digest. Identity then starts through
[`postgres/identity.sh`](postgres/identity.sh). It changes one 23-byte
string in the container's copy of `/usr/sbin/ulp-go-app`: the xorm
column lookup that PostgreSQL 15 and later reject. Both hashes are checked
before and after the patch. Any other binary stops the pod.

[`postgres/db.sh`](postgres/db.sh) keeps the new cluster in `/pg/<major>`
and never opens the vendor's `/pg/main`. Move an existing console with
[`tools/postgres_upgrade.py`](../tools/postgres_upgrade.py), not by
setting the value. The tool dumps the 14 databases with every table's row
count, and the new cluster serves clients only after every count matches.
Its `--rollback` returns to `/pg/main`. Each script refuses to start the
cluster the other one superseded, so changing the value by hand cannot
serve stale data. See [the upgrade record](../docs/recovery.md#postgresql-19-for-core-and-identity).

## Network 11

With `layout=split`, `network11.enabled` installs Ubiquiti's hash-pinned
Network 11.1.65 and Matter controller packages from the Network claim at
every start, as the console's own app updater would, and adds a `netdb`
pod on the same reviewed upstream `postgres` digest. Only Network reaches
it, with a password from the credentials Secret's `network` key. Network
11 copies MongoDB into PostgreSQL once and then stops reading it.

Network runs `pg_dump` before each migration and for its own backups. The
vendor image has versions 14 and 16, and `pg_dump` refuses a server newer than
itself. An init container therefore copies `pg_dump`, `pg_restore` and `psql`
from the database's own image, and the launcher stops if they do not match it.
To move to another Network 11 build, see [the record](../docs/recovery.md#later-network-11-builds).

Core's nginx serves each app's UI from its own disk, and Core's image holds
Network 10's. With Network 11 on, [`network11/ui.conf`](network11/ui.conf)
fetches `/app-assets/network/` from the running Network over the existing
bridge instead, behind the same session check. Without it the console signs
in, but Network's main script is a 404. Every layout also marks Core's own
error replies `no-store`: a browser that cached that 404 kept failing after
the script was back.

The move is one-way. Use [`tools/network11.py`](../tools/network11.py)
after a checkpoint: `rollback` writes that checkpoint back over every
claim. Once Network 11 has migrated, Network 10's launcher refuses to
start on the stale MongoDB copy, and Network 11's refuses an image that
already bundles a newer Network. See [the experiment](../experiments/network11/README.md).

## Directory

The appliance also enables `unifi-directory` 2.7.7 at boot. The split layout
did not run it, so **Admins & Users > Directory** had nothing behind it:
ULP and Core's `/api/idp/sso/` and `/api/idp/scim/v2/` routes all point at
`127.0.0.1:13080`. With `layout=split` and `database.image`, `directory.enabled`
adds it as a second container in the identity pod, sharing ULP's loopback and
JSON-RPC socket. Its data is the `directory` folder on the identity claim,
so checkpoints already carry it. Core reaches it over one more bridge,
identity port 19083. The db pod gives it its own `unifi-directory` role and
database, with a password from the credentials Secret's `directory` key.

Use [`tools/directory.py`](../tools/directory.py): `prepare` adds the key,
then upgrade with `directory.enabled=true`. Only db, Core and Identity
restart. `check` proves both paths and the database. Turning it off leaves
the role, database and folder unused. Syncing a directory also needs egress
from the identity pod to that provider, which neither the chart nor the
Talos policy allows. See [the analysis](../experiments/directory/README.md).

## Under Flux and a secret store

A console can take this chart from a Flux `HelmRelease` that pins a commit
of this repository, with its values in another repository. Then change the
values or the pinned commit there, not with `helm upgrade`:
`postgres_upgrade.py` and `network11.py` refuse until that HelmRelease is
suspended. A checkpoint doesn't suspend Flux. It checks that nothing edited
or restarted a role while the claims were copied, and otherwise fails: an
upgrade in the middle of an offline one would start a database under the
copy. Don't merge a change to the console while a checkpoint is due.

External Secrets can own the credentials Secret. Give it one Azure Key
Vault document for the passwords and one for the certificates, each a JSON
object of keys, and read both with `dataFrom.extract`: together they are
close to the vault's 25 KB limit for one value. Every key must be in the
vault before External Secrets takes the Secret over, because it removes any
other. [`tools/renew_certs.py`](../tools/renew_certs.py) then writes new
certificates to the vault through [`tools/vault.py`](../tools/vault.py).
`directory.py prepare` and `network11.py prepare` don't add a password to
such a Secret. Add the key to the vault first.

## What remains

This is a first-boot lab. Discovery and the host updater are absent. Expect warnings for missing LAN metadata, external downloads and the alarm service on port 11010. Do not rely on cloud access, application management, credential helpers, backup, restore, adoption or failover. Before advancing a [vendor update](../docs/updates.md), recheck the D-Bus calls, socket activation, Node flags, Java options, migration commands, certificate tools, port bindings, pod identity after rescheduling and both setup states.

## Sign in with Cloudflare Access

`accessLogin` signs a browser into UniFi with the identity Cloudflare Access
already proved. It is off by default and needs the split layout.

```yaml
accessLogin:
  enabled: true
  team: example            # example.cloudflareaccess.com
  audience: <64 hex>       # the console application's audience tag
```

Core signs its sessions with a key that exists only in its memory, so nothing
else can issue one. Its own `POST /api/oauth/token` asks Identity which user a
token belongs to, then starts a session. [`access.cjs`](access/access.cjs) is
preloaded into Core's Node process and uses that:

1. Any page of the UI sends a browser with an Access assertion and no valid
   session to `/access-login`, which posts to `/access-login/session` and then
   returns to that page.
2. The hook checks the assertion's RS256 signature against the team's public
   keys, and its issuer, audience, type and dates. It finds the one active
   user with that email in Identity's list.
3. It gives Core a random ticket that works once within 10 seconds. When Core
   asks Identity about it, the hook answers. Any other token still goes to
   Identity.
4. Core issues its ordinary `TOKEN` cookie. The hook shortens the cookie to
   the end of the Access session.

No vendor file changes, and no password or signing key is stored. Service
tokens, unknown emails, duplicate emails and inactive users are refused with
a link to the ordinary sign-in at `/login?local`, which always works. It also
follows a sign-out, for one minute, and serves access without Cloudflare.

Core needs HTTPS to `<team>.cloudflareaccess.com` to read the public keys. If
that fails, only this sign-in fails, and the page says to try again instead of
refusing the person. Each attempt leaves an `Access sign-in` line, without
an email or token, in `/tmp/core.log` in the Core container. The hook depends on Core's
`/api/oauth/token`, its call to `login_by_oauth_token` on port 9080 and
Identity's `/api/ucore/users`, so test it again on every release.

Tested on 2026-12-23 on a restored copy of the Talos console with a test
signing key: 35 checks passed, covering a session for the right person in Core
and Network, links straight to a page, CSRF, sign-out, an outage of the public
keys, and refusal of missing, forged, expired, wrong-audience, unknown-person
and service-token assertions. That test did not cover a real Access assertion
or a real browser.
